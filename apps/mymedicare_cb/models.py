from datetime import date

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.db import models, transaction
from rest_framework.exceptions import NotFound

import apps.logging.request_logger as logging
from apps.accounts.models import UserProfile
from apps.constants import USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY, USER_TYPE_BENEFICIARY
from apps.dot_ext.utils import get_api_version_number_from_url
from apps.fhir.bluebutton.exceptions import UpstreamServerException
from apps.fhir.bluebutton.models import ArchivedCrosswalk, Crosswalk
from apps.fhir.server.authentication import MatchFhirIdErrorType, match_fhir_id
from apps.mymedicare_cb.authorization import OAuth2ConfigSLSx
from apps.mymedicare_cb.constants import (
    MAX_HICN_HASH_LENGTH,
    MAX_MBI_LENGTH,
    BBMyMedicareCallbackCrosswalkCreateException,
    BBMyMedicareCallbackCrosswalkUpdateException,
    MedicareCallbackExceptionType,
)
from apps.versions import Versions


def __get_and_update_user(mbi, user_id, hicn_hash, request, auth_type, slsx_client=None):
    """
    Find or create the user associated
    with the identity information from the ID provider.
    Args:
        mbi = corresponds to user_mbi column of the bluebutton_crosswalk table, used to populate or update that column
              during auth flow if SLS has a different value than the database
        user_id = corresponds to username column of the auth_user table. Used to try and retrieve the auth_user record.
                  If the user does not exist (first auth), a new one is created.
        hicn_hash = corresponds to user_id_hash column of the bluebutton_crosswalk table. Used in v2 flows but not v3
                    though it can't be nulled out in bluebutton_crosswalk or an IntegrityError is raised.
        request = request from caller to pass along for logging info.
        auth_type = This value is either refresh or initial_auth. Used for logging
        slsx_client = OAuth2ConfigSLSx encapsulates all slsx exchanges and user info values as listed below
                      though as part of BB2-4294, we are now passing those values as parameters to account
                      for refresh token flow:
            subject = ID provider's sub or username
            mbi = MBI from SLSx
            hicn_hash = Previously hashed hicn
            first_name
            last_name
            email
    Returns:
        The user that was existing or newly created
        crosswalk_type =  Type of crosswalk activity:
            'R' = Returned existing crosswalk record
            'C' = Created new crosswalk record
    Raises:
        KeyError: If an expected key is missing from user_info.
        KeyError: If response from fhir server is malformed.
        AssertionError: If a user is matched but not all identifiers match.
    """

    try:
        version = request.session['version']
    except KeyError:
        path_info = request.__dict__.get('path_info')
        version = get_api_version_number_from_url(path_info)
    logger = logging.getLogger(logging.AUDIT_AUTHN_MED_CALLBACK_LOGGER, request)

    # Always attempt to get fresh FHIR ids from the backend for supported versions
    # so that FHIR ids are refreshed on every token/refresh operation. If the
    # backend reports a problem (UpstreamServerException) for the requested
    # version, bubble that error. If the backend simply returns no match
    # (NotFound), treat that as no FHIR id available and continue.

    versioned_match_fhir_id_results = {}
    for supported_version in Versions.latest_versions():
        match_fhir_id_result = match_fhir_id(
            mbi=mbi,
            hicn_hash=hicn_hash,
            request=request,
            version=supported_version,
        )
        versioned_match_fhir_id_results[supported_version] = match_fhir_id_result

        if _match_fhir_id_error_should_be_checked(version, supported_version):
            # If there is not a fhir_id found for the requested version, then we want to raise an exception
            if match_fhir_id_result.error_type == MatchFhirIdErrorType.UPSTREAM:
                raise UpstreamServerException(match_fhir_id_result.error)
            elif match_fhir_id_result.error_type == MatchFhirIdErrorType.NOT_FOUND:
                # Intuitively, this should be the main thing we'd care about and seems wrong
                # However, we previously were just only checking for upstream errors
                # It would be more preferable to actually raise a NotFound error here
                # but there are other unit tests that appear to fail and expect that this would fail silently
                # A future ticket should address this
                raise NotFound

    bfd_fhir_id_v2 = versioned_match_fhir_id_results[Versions.V2].fhir_id
    bfd_fhir_id_v3 = versioned_match_fhir_id_results[Versions.V3].fhir_id

    bfd_beneficiary_date_of_birth = versioned_match_fhir_id_results[Versions.V3].search_result.get(
        'beneficiary_date_of_birth'
    )
    # If there is a DOB value, convert to a date object so it can be compared to the database DOB value
    if bfd_beneficiary_date_of_birth:
        bfd_beneficiary_date_of_birth = date.fromisoformat(bfd_beneficiary_date_of_birth)

    bfd_beneficiary_first_name = versioned_match_fhir_id_results[Versions.V3].search_result.get(
        'beneficiary_first_name'
    )
    bfd_beneficiary_last_name = versioned_match_fhir_id_results[Versions.V3].search_result.get('beneficiary_last_name')

    # Because we still get v1 authorize and refresh token calls, we can't assume
    # that the version for the request will be 2 or 3. If the call is not for v2 or v3
    # we default to user_id coming from v2
    if version in Versions.latest_versions():
        version_user_id_type = versioned_match_fhir_id_results[version].lookup_type
    else:
        version_user_id_type = versioned_match_fhir_id_results[Versions.V2].lookup_type

    log_dict = {
        'type': f'mymedicare_cb:get_and_update_user_{auth_type}',
        'subject': user_id,
        'fhir_id_v2': bfd_fhir_id_v2,
        'fhir_id_v3': bfd_fhir_id_v3,
        'hicn_hash': hicn_hash,
        'hash_lookup_type': version_user_id_type,
        'crosswalk': {},
        'crosswalk_before': {},
    }

    hicn_updated = False
    try:
        # Does an existing user and crosswalk exist for this username?
        user = User.objects.get(username=user_id)

        try:
            user_profile = UserProfile.objects.get(user=user)
            if user_profile.user_type == USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY:
                bfd_fhir_id_v2 = None
                log_dict['fhir_id_v2'] = None
        except UserProfile.DoesNotExist:
            # not expected, but if it happens, we will just continue and not set bfd_fhir_id_v2 to None
            pass

        # Did the hicn change?
        if user.crosswalk.user_hicn_hash != hicn_hash:
            hicn_updated = True

        update_fhir_id = False
        if (bfd_fhir_id_v2 is not None and user.crosswalk.fhir_id(Versions.V2) != bfd_fhir_id_v2) or (
            bfd_fhir_id_v3 is not None and user.crosswalk.fhir_id(Versions.V3) != bfd_fhir_id_v3
        ):
            update_fhir_id = True

        update_beneficiary_demographic_data = False
        if (
            (
                bfd_beneficiary_date_of_birth is not None
                and user.crosswalk.date_of_birth != bfd_beneficiary_date_of_birth
            )
            or (bfd_beneficiary_first_name is not None and user.first_name != bfd_beneficiary_first_name)
            or (bfd_beneficiary_last_name is not None and user.last_name != bfd_beneficiary_last_name)
        ):
            update_beneficiary_demographic_data = True

        # Update Crosswalk if the user_mbi is null, but we have an mbi value from SLSx or
        # if the saved user_mbi value is different than what SLSx has
        if (
            (user.crosswalk.user_mbi is None and mbi is not None)
            or (user.crosswalk.user_mbi is not None and user.crosswalk.user_mbi != mbi)
            or user.crosswalk.user_id_type != version_user_id_type
            or hicn_updated
            or update_fhir_id
            or update_beneficiary_demographic_data
        ):
            # Log crosswalk before state
            log_dict.update(
                {
                    'crosswalk_before': {
                        'id': user.crosswalk.id,
                        'user_hicn_hash': user.crosswalk.user_hicn_hash,
                        'fhir_id_v2': bfd_fhir_id_v2,
                        'fhir_id_v3': bfd_fhir_id_v3,
                        'user_id_type': user.crosswalk.user_id_type,
                    },
                }
            )

            with transaction.atomic():
                # Archive to audit crosswalk changes
                ArchivedCrosswalk.create(user.crosswalk)
                if update_fhir_id:
                    user.crosswalk.fhir_id_v2 = bfd_fhir_id_v2
                    user.crosswalk.fhir_id_v3 = bfd_fhir_id_v3

                if update_beneficiary_demographic_data:
                    user.crosswalk.date_of_birth = bfd_beneficiary_date_of_birth
                    user.first_name = bfd_beneficiary_first_name
                    user.last_name = bfd_beneficiary_last_name
                    # Let the user.crosswalk.save() below execute the crosswalk change
                    user.save()

                # Update crosswalk per changes
                # Only update user_id_type if we have a valid hash_lookup_type from FHIR match
                user.crosswalk.user_id_type = version_user_id_type
                # Only update the HICN hash if we actually have a value.
                # Some flows (e.g. v3 lookups) intentionally set hicn_hash to None
                # so writing None into the non-nullable DB column would cause
                # an integrity error. Only assign when non-None.
                if hicn_hash is not None:
                    user.crosswalk.user_hicn_hash = hicn_hash
                if mbi is not None:
                    user.crosswalk.user_mbi = mbi
                user.crosswalk.save()

        # Beneficiary has been successfully matched!
        log_dict.update(
            {
                'status': 'OK',
                'user_id': user.id,
                'user_username': user.username,
                'hicn_updated': hicn_updated,
                'mesg': 'RETURN existing beneficiary record',
                'crosswalk': {
                    'id': user.crosswalk.id,
                    'user_hicn_hash': user.crosswalk.user_hicn_hash,
                    'fhir_id_v2': bfd_fhir_id_v2,
                    'fhir_id_v3': bfd_fhir_id_v3,
                    'user_id_type': user.crosswalk.user_id_type,
                },
            }
        )
        logger.info(log_dict)

        return user, 'R'
    except User.DoesNotExist:
        # If we don't have an slsx_client, this is the refresh flow.
        # Do NOT attempt to create a beneficiary record here — creation requires
        # data from an SLSx client and is only valid during initial auth.
        if slsx_client is None:
            log_dict.update(
                {
                    'status': 'FAIL',
                    'user_id': user_id,
                    'mesg': 'User not found on refresh; not creating new beneficiary record',
                }
            )
            logger.info(log_dict)
            return None, 'NF'

        # This should only happen if no user exists which would mean this is an initial auth
        # In this case, slsx_client would be provided
        # Always pass the discovered fhir_id_v3 when available so the created crosswalk
        # will populate `fhir_id_v3` even if the session/API version was v2.

        user = create_beneficiary_record_from_slsx_client(
            slsx_client,
            bfd_beneficiary_first_name,
            bfd_beneficiary_last_name,
            bfd_beneficiary_date_of_birth,
            fhir_id_v2=bfd_fhir_id_v2,
            fhir_id_v3=bfd_fhir_id_v3,
            user_id_type=version_user_id_type,
            request=request,
        )

    log_dict.update(
        {
            'status': 'OK',
            'user_id': user.id,
            'user_username': user.username,
            'hicn_updated': hicn_updated,
            'mesg': 'CREATE beneficiary record',
            'crosswalk': {
                'id': user.crosswalk.id,
                'user_hicn_hash': user.crosswalk.user_hicn_hash,
                'fhir_id_v2': bfd_fhir_id_v2,
                'fhir_id_v3': bfd_fhir_id_v3,
                'user_id_type': user.crosswalk.user_id_type,
            },
        }
    )
    logger.info(log_dict)

    return user, 'C'


def get_and_update_from_refresh(mbi, user_id, hicn_hash, request):
    return __get_and_update_user(mbi, user_id, hicn_hash, request, 'refresh')


def get_and_update_user_from_initial_auth(slsx_client: OAuth2ConfigSLSx, request):
    return __get_and_update_user(
        slsx_client.mbi, slsx_client.user_id, slsx_client.hicn_hash, request, 'initial_auth', slsx_client=slsx_client
    )


def _match_fhir_id_error_should_be_checked(
    request_version: int,
    match_fhir_id_version: int,
) -> bool:
    """Determine if we check the errors returned by match_fhir_id.
    We want to do that if the request_version/match_fhir_id version match,
    or if request_version is 1, and match_fhir_id returned a null fhir_id for v2

    Args:
        request_version (int): Version of the actual request
        match_fhir_id_version (int): Version that is passed to match_fhir_id

    Returns:
        bool
    """
    if request_version == Versions.V1 and match_fhir_id_version == Versions.V2:
        return True
    if request_version == match_fhir_id_version:
        return True
    return False


def create_beneficiary_record_from_slsx_client(
    slsx_client: OAuth2ConfigSLSx,
    beneficiary_first_name: str,
    beneficiary_last_name: str,
    bfd_beneficiary_date_of_birth: str,
    fhir_id_v2=None,
    fhir_id_v3=None,
    user_id_type='H',
    request=None,
) -> User:
    if beneficiary_first_name is None or beneficiary_first_name == '':
        beneficiary_first_name = slsx_client.firstname

    if beneficiary_last_name is None or beneficiary_last_name == '':
        beneficiary_last_name = slsx_client.lastname

    return create_beneficiary_record(
        slsx_client.user_id,
        slsx_client.mbi,
        slsx_client.hicn_hash,
        beneficiary_first_name,
        beneficiary_last_name,
        slsx_client.email,
        bfd_beneficiary_date_of_birth,
        fhir_id_v2,
        fhir_id_v3,
        user_id_type,
        request,
        USER_TYPE_BENEFICIARY,
    )


def create_beneficiary_record(
    username,
    user_mbi,
    hicn_hash=None,
    firstname='',
    lastname='',
    email='',
    date_of_birth=None,
    fhir_id_v2=None,
    fhir_id_v3=None,
    user_id_type='H',
    request=None,
    user_type=USER_TYPE_BENEFICIARY,
) -> User:
    """function that takes meta information and creates a User, Crosswalk, and UserProfile

    Args:
        slsx_client (OAuth2ConfigSLSx): slsx client
        fhir_id_v2 (str, optional): fhir id for BFD v1/v2. Defaults to None.
        fhir_id_v3 (str, optional): fhir id for BFD v3. Defaults to None.
        user_id_type (str, optional): describes the lookup method that found this user_id. Defaults to 'H'.
        request (HttpRequest, optional): request object from upstream Django. Defaults to None.

    Returns:
        User: the User object that we created
    """
    logger = logging.getLogger(logging.AUDIT_AUTHN_MED_CALLBACK_LOGGER, request)

    log_dict = {
        'type': 'mymedicare_cb:create_beneficiary_record',
        'username': username,
        'fhir_id_v2': fhir_id_v2,
        'fhir_id_v3': fhir_id_v3,
        'user_hicn_hash': hicn_hash,
        'crosswalk': {},
    }

    _validate_asserts(
        logger,
        log_dict,
        [
            (
                username is None or username == '',
                'username can not be None or empty string',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
            ),
            (
                hicn_hash is not None and len(hicn_hash) != MAX_HICN_HASH_LENGTH,
                'incorrect user HICN hash format',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
            ),
            (
                user_mbi is not None and len(user_mbi) != MAX_MBI_LENGTH,
                'incorrect user MBI format',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
            ),
            (
                User.objects.filter(username=username).exists(),
                'user already exists',
                MedicareCallbackExceptionType.VALIDATION_ERROR,
                username,
            ),
            (
                fhir_id_v2 == '',
                'fhir_id_v2 can not be an empty string',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
                fhir_id_v2,
            ),
            (
                fhir_id_v3 == '',
                'fhir_id_v3 can not be an empty string',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
                fhir_id_v3,
            ),
            (
                fhir_id_v2 is None and fhir_id_v3 is None,
                'a crosswalk must contain at least one valid fhir_id',
                MedicareCallbackExceptionType.CALLBACK_CW_CREATE,
                fhir_id_v2,
                fhir_id_v3,
            ),
        ],
    )

    with transaction.atomic():
        user = User(username=username, first_name=firstname, last_name=lastname, email=email)
        user.set_unusable_password()
        user.save()
        cw = Crosswalk.objects.create(
            user=user,
            user_hicn_hash=hicn_hash,
            user_mbi=user_mbi,
            fhir_id_v2=fhir_id_v2,
            fhir_id_v3=fhir_id_v3,
            user_id_type=user_id_type,
            date_of_birth=date_of_birth,
        )

        # Extra user information
        UserProfile.objects.create(user=user, user_type=user_type)
        # TODO: magic strings are bad
        group = Group.objects.get(name='BlueButton')  # TODO: these do not need a group
        user.groups.add(group)

        log_dict.update(
            {
                'status': 'OK',
                'mesg': 'CREATE beneficiary record',
                'crosswalk': {
                    'id': cw.id,
                    'user_hicn_hash': cw.user_hicn_hash,
                    'fhir_id_v2': cw.fhir_id(Versions.V2),
                    'fhir_id_v3': cw.fhir_id(Versions.V3),
                    'user_id_type': cw.user_id_type,
                },
            }
        )
        logger.info(log_dict)

    return user


def _validate_asserts(logger, log_dict, asserts):
    """Asserts a list of tuples, iterating through, logging error messages and raising exceptions

    Args:
        logger (_type_): the logger
        log_dict (_type_): the log dictionary to update
        asserts (list : (boolean, string, enum)): the list of tuples to evaluate, t[0] is a boolean expression, t[1] is the error
                                                  message to log, and t[2] is the enum of exception to raise

    Raises:
        err: the error based on the result of iterating over asserts
    """

    for t in asserts:
        bexp = t[0]
        mesg = t[1]
        err_enum = t[2]
        if bexp:
            log_dict.update({'status': 'FAIL', 'mesg': mesg})
            logger.info(log_dict)
            err = None
            if err_enum == MedicareCallbackExceptionType.CALLBACK_CW_CREATE:
                err = BBMyMedicareCallbackCrosswalkCreateException(mesg)
            elif err_enum == MedicareCallbackExceptionType.CALLBACK_CW_UPDATE:
                err = BBMyMedicareCallbackCrosswalkUpdateException(mesg)
            elif err_enum == MedicareCallbackExceptionType.VALIDATION_ERROR:
                err = ValidationError(mesg, t[3:])
            else:
                err = Exception('Unknown medicare callback crosswalk exception type: {}'.format(err_enum))
            raise err


class AnonUserState(models.Model):
    state = models.CharField(default='', max_length=64, db_index=True)
    next_uri = models.TextField(default='')

    def __str__(self):
        return '%s %s' % (self.state, self.next_uri)
