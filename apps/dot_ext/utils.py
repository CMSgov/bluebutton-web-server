import binascii
import hashlib
import os
import re
import secrets
import time
from base64 import b64decode, b64encode
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpRequest
from django.http.response import JsonResponse
from oauth2_provider.models import (
    AccessToken,
    RefreshToken,
    get_application_model,
)
from oauthlib.oauth2.rfc6749.errors import (
    InvalidClientError,
    InvalidGrantError,
    InvalidRequestError,
)

import apps.logging.request_logger as logging
from apps.authorization.models import DataAccessGrant
from apps.constants import (
    APPLICATION_ONE_TIME_REFRESH_NOT_ALLOWED_MESG,
    APPLICATION_TEMPORARILY_INACTIVE,
    APPLICATION_THIRTEEN_MONTH_DATA_ACCESS_EXPIRED_MESG,
    AUDIT_EVENT_SCOPE,
    AUDIT_EVENT_SEARCH_SCOPE,
    HHS_SERVER_LOGNAME_FMT,
    REFRESH_TOKEN,
    TEST_APP_CLIENT_ID,
    TEST_APP_CLIENT_SECRET,
)
from apps.dot_ext.constants import (
    APPLICATION_THIRTEEN_MONTH_DATA_ACCESS_NOT_FOUND_MESG,
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
    RELATIONSHIP_EXPIRATION_SOON_DAYS,
)
from apps.dot_ext.models import AccessTokenExtension, Application
from apps.versions import VersionNotMatched, Versions

User = get_user_model()


CLIENT_ID_PATTERN = re.compile(r'[a-zA-Z0-9]{40}')


def validate_client_id(client_id: str) -> None:
    """Validate that a client_id matches the expected format (40 alphanumeric characters).

    Skips validation when TARGET_ENV is 'local' or unset.

    Raises:
        InvalidClientError: If the client_id does not match the expected pattern.
    """
    env = os.environ.get('TARGET_ENV', 'local')
    if env in ('local', 'codebuild'):
        return
    if not CLIENT_ID_PATTERN.fullmatch(client_id):
        raise InvalidClientError(
            description='Invalid client_id format',
            status_code=HTTPStatus.BAD_REQUEST,
        )


def validate_symmetric_client_secret(request: HttpRequest) -> tuple[bool, str]:
    """
    Validates that a client secret is not empty for symmetric authentication.
    Looks at both the header and the post body. Ensures any mismatch between
    post body and header fails validation as well.

    Args:
        - request (HttpRequest): Django HttpRequest object

    Returns:
        - tuple: True if it passes validation, False if not. Also
        returns the string of the error message if it doesn't pass validation.
    """
    # Handle the client secret in header case
    request_meta = request.META
    header_secret = None
    body_secret = None
    if request_meta:
        auth_header = request_meta.get('HTTP_AUTHORIZATION', None)
        if not auth_header:
            auth_header = request_meta.get('Authorization', None)
        if auth_header and auth_header.lower().startswith('basic'):
            try:
                encoded_credentials = auth_header.partition(' ')[2]  # Removes 'Basic ' to isolate credentials
                decoded_credentials = b64decode(encoded_credentials).decode('utf-8').partition(':')
                header_secret = decoded_credentials[2]
            except (binascii.Error, UnicodeDecodeError):
                return False, 'Invalid Basic authorization header.'

            if not header_secret.strip():
                return False, 'The client secret is empty or missing.'

    # Handle just the client secret in post body case
    if hasattr(request, 'POST') and 'client_secret' in request.POST:
        body_secret = request.POST.get('client_secret', '')
        if not body_secret.strip():
            return False, 'The client secret is empty or missing.'

    # Handle the case of no secret getting sent
    if not header_secret and not body_secret:
        return False, 'The client secret is empty or missing.'

    # Handle the case where both header and body client secret are sent but they don't match
    if header_secret and body_secret and header_secret != body_secret:
        return False, 'The client secret in Authorization header and POST body do not match.'

    return True, ''


def get_oauth_param(request: HttpRequest, parameter: str, fallback_session_parameter: str = None) -> str | None:
    """Resolve an OAuth parameter from GET, then session, then session['oauth_params']. If those are not available,
    use request.POST.

    Args:
        request: Django HttpRequest object
        parameter: The parameter name to look up
        fallback_session_parameter: Optional alternate session key to try (e.g. 'auth_client_id' for 'client_id')

    Returns:
        The first truthy value found, or None
    """
    result = request.GET.get(parameter) or request.session.get(parameter)
    if not result and fallback_session_parameter:
        result = request.session.get(fallback_session_parameter)
    if not result and request.POST.get(parameter):
        result = request.POST.get(parameter)

    return result or request.session.get('oauth_params', {}).get(parameter)


def remove_application_user_pair_tokens_data_access(
    application, user, delete_data_access_grant: bool, delete_access_tokens: bool
):
    """
    Utility function to revoke and delete current application/user pair
    access_token, refresh_token and DataAccessGrant records.

    This is to be used related to changes in a choice for a beneficiary
    to not share or an application to not require demographic scopes.

    This ensures that previously created tokens, with full scopes, can not
    be used when there is a change.

    RETURN:
        access_token_delete_cnt = Access tokens deleted.
        refresh_token_delete_cnt = Refresh tokens deleted.
        data_access_grant_delete_cnt = DataAccessGrant records deleted (0 or 1).

    CALLED FROM:
        apps.dot_ext.views.authorization.authorization.AuthorizationView.form_valid()
    """
    data_access_grant_delete_cnt = 0
    with transaction.atomic():
        if delete_access_tokens:
            # Get count of access tokens to be deleted and actually delete them
            access_token_delete_cnt = AccessToken.objects.filter(application=application, user=user).delete()[0]
        else:
            # Get count of access tokens to be deleted.
            access_token_delete_cnt = AccessToken.objects.filter(application=application, user=user).count()

        # Delete DataAccessGrant record.
        # NOTE: This also revokes/deletes access and only revokes refresh tokens via signal function.
        if delete_data_access_grant:
            data_access_grant_delete_cnt = DataAccessGrant.objects.filter(
                application=application, beneficiary=user
            ).delete()[0]

        # Delete refresh token records
        refresh_token_delete_cnt = RefreshToken.objects.filter(application=application, user=user).delete()[0]

    return (
        data_access_grant_delete_cnt,
        access_token_delete_cnt,
        refresh_token_delete_cnt,
    )


def get_application_from_meta(request) -> Application | None:
    """
    Utility function to application from auth header.
    This method will pull either the access token
    or the client id from the header and use that
    value to retrieve the application.
    RETURN:
        application or None
    """
    request_meta = getattr(request, 'META', None)
    client_id, ac = None, None
    Application = get_application_model()
    app = None
    if request_meta:
        auth_header = request_meta.get('HTTP_AUTHORIZATION', None)
        if not auth_header:
            auth_header = request_meta.get('Authorization', None)
        if auth_header:
            if 'Bearer' in auth_header:
                checksum = tkn_checksum(auth_header.split(' ')[1])
                ac = AccessToken.objects.get(token_checksum=checksum)
            else:
                encoded_credentials = auth_header.split(' ')[1]  # Removes 'Basic ' to isolate credentials
                decoded_credentials = b64decode(encoded_credentials).decode('utf-8').split(':')
                client_id = decoded_credentials[0]
    try:
        if client_id is not None:
            validate_client_id(client_id)
            app = Application.objects.get(client_id=client_id)
        elif ac is not None:
            app = Application.objects.get(id=ac.application_id)
    except Application.DoesNotExist:
        raise InvalidClientError(description='Application does not exist')
    return app


def get_application_from_data(request):
    """
    Utility function to get application from POST/GET data.
    This method will pull the client_id, access token,
    or refresh token from the request data and use that
    value to retrieve the application.
    RETURN:
        application or None
    """
    client_id, token, rt, app = None, None, None, None
    Application = get_application_model()

    # Try and get the application via `client_id`
    # If the client id comes in via GET or POST, we can try and look
    # up the application via the client_id. If we find it, return it.
    # If not, we have a bad request, because a client_id was present,
    # but malformed in some way.
    if request.GET.get('client_id'):
        client_id = request.GET.get('client_id')
    elif request.POST.get('client_id'):
        client_id = request.POST.get('client_id')

    if client_id:
        validate_client_id(client_id)

    if request.POST.get('client_assertion'):
        # for client credentials or asymmetric auth flow, we need to get the client_id from the client_assertion
        try:
            client_assertion_token = request.POST.get('client_assertion')
            auth_jwt = jwt.decode(client_assertion_token, options={'verify_signature': False})
            client_assertion_client_id = auth_jwt.get('iss')

            if client_id:
                if client_id != client_assertion_client_id:
                    raise InvalidRequestError(
                        description='client_id param did not match client_id in JWT',
                        status_code=HTTPStatus.BAD_REQUEST,
                    )
            else:
                client_id = client_assertion_client_id

            if client_id:
                validate_client_id(client_id)
        except jwt.PyJWTError:
            raise InvalidRequestError(
                description='Malformed client_assertion',
                status_code=HTTPStatus.BAD_REQUEST,
            )

    # Try via token
    # If we manage to find an access token, but then not an application, we
    # have a problem, and should return an error.
    if request.POST.get('token', None):
        try:
            checksum = tkn_checksum(request.POST.get('token', None))
            token = AccessToken.objects.get(token_checksum=checksum)
        except AccessToken.DoesNotExist:
            if request.POST.get('token_type_hint', None) == REFRESH_TOKEN:
                try:
                    token = RefreshToken.objects.get(token_checksum=tkn_checksum(request.POST.get('token', None)))
                except RefreshToken.DoesNotExist:
                    raise InvalidRequestError(
                        description='Token not found.',
                        status_code=HTTPStatus.BAD_REQUEST,
                    )
            else:
                raise InvalidRequestError(
                    description='Token not found.',
                    status_code=HTTPStatus.BAD_REQUEST,
                )
    try:
        if token is not None:
            if client_id and token.application.client_id != client_id:
                raise InvalidRequestError(
                    description='Token does not match client_id',
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            app = Application.objects.get(id=token.application_id)
            return app
    except Application.DoesNotExist:
        raise InvalidClientError(
            description='Application does not exist (token)',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    # Try via refresh_token
    # Finally, if we have a refresh token, but cannot find an app, that's not good.
    if request.POST.get(REFRESH_TOKEN):
        try:
            checksum = tkn_checksum(request.POST.get(REFRESH_TOKEN, None))
            rt = RefreshToken.objects.get(token_checksum=checksum)
        except RefreshToken.DoesNotExist:
            raise InvalidRequestError(
                description='Refresh token not found.',
                status_code=HTTPStatus.BAD_REQUEST,
            )
    try:
        if rt is not None:
            if client_id and rt.application.client_id != client_id:
                raise InvalidRequestError(
                    description='Token does not match client_id',
                    status_code=HTTPStatus.BAD_REQUEST,
                )
            app = Application.objects.get(id=rt.application_id)
            return app
    except Application.DoesNotExist:
        raise InvalidClientError(
            description='Application does not exist (refresh_token)',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    try:
        if client_id:
            app = Application.objects.get(client_id=client_id)
            return app
    except Application.DoesNotExist:
        raise InvalidClientError(
            description='Application does not exist (client_id)',
            status_code=HTTPStatus.BAD_REQUEST,
        )

    # Return None if we get to this point, partially to match behavior expected in tests.
    return None


def get_application_from_request(request):
    meta_app = get_application_from_meta(request)
    data_app = get_application_from_data(request)
    if meta_app and data_app and meta_app != data_app:
        raise InvalidRequestError(
            description='different app in headers than in request data',
            status_code=HTTPStatus.BAD_REQUEST,
        )
    if meta_app is None:
        return data_app
    else:
        return meta_app


def validate_app_is_active(request: HttpRequest) -> Application:
    """
    Utility function to check that an application is an active, valid application.
    This method will pull the application from the request and then check the active flag and the
    data access grant (DA) validity.
    Args:
        request (HttpRequest): Django HttpRequest object

    Raises:
        InvalidClientError: Application can't refresh or isn't active
        InvalidGrantError: Could not find a corresponding DAG, or DAG has expired
        InvalidRequestError: Missing refresh token parameter

    Returns:
        Model: Application model
    """
    app = get_application_from_request(request)

    if not app:
        raise InvalidClientError('App id failed')

    # revoked access and expired auth period to a 401 error
    if app.active:
        # Is this for a token refresh request?
        post_grant_type = request.POST.get('grant_type', None)
        if post_grant_type == REFRESH_TOKEN:
            # A ONE_TIME token is not allowed to be refreshed.
            # In that instance, we raise an error that explicitly
            # indicates that the user must re-authenticate.
            # This is a FORBIDDEN error for the API consumer.
            if app.has_one_time_only_data_access():
                raise InvalidClientError(
                    description=APPLICATION_ONE_TIME_REFRESH_NOT_ALLOWED_MESG,
                    status_code=HTTPStatus.FORBIDDEN,
                )

            refresh_code = request.POST.get(REFRESH_TOKEN, None)
            try:
                refresh_token = RefreshToken.objects.get(token_checksum=tkn_checksum(refresh_code))
                dag = DataAccessGrant.objects.get(beneficiary=refresh_token.user, application=app)

                if dag:
                    # If we get a DAG, but it has expired, we pass back a message (again)
                    # saying the end user must re-authenticate.
                    if dag.has_expired():
                        # https://www.rfc-editor.org/rfc/rfc6750#section-3.1
                        # We will return a 401 (UNAUTHORIZED) because this is in keeping
                        # with the OAuth RFC.
                        raise InvalidGrantError(
                            description=APPLICATION_THIRTEEN_MONTH_DATA_ACCESS_EXPIRED_MESG,
                            status_code=HTTPStatus.UNAUTHORIZED,
                        )
            except DataAccessGrant.DoesNotExist:
                # In the event that we cannot find a DAG, we don't want to pass back too much information.
                # We pass back a FORBIDDEN and a message saying as much (and, again, encouraging
                # reauthentication).
                raise InvalidGrantError(
                    description=APPLICATION_THIRTEEN_MONTH_DATA_ACCESS_NOT_FOUND_MESG,
                    status_code=HTTPStatus.FORBIDDEN,
                )
            except RefreshToken.DoesNotExist:
                raise InvalidRequestError(
                    description='Missing refresh token parameter',
                    status_code=HTTPStatus.BAD_REQUEST,
                )
    else:
        raise InvalidClientError(
            description=APPLICATION_TEMPORARILY_INACTIVE.format(app.name),
            status_code=HTTPStatus.FORBIDDEN,
        )

    return app


def json_response_from_oauth2_error(error):
    """
    Given a oauthlib.oauth2.rfc6749.errors.* error this function
    returns a corresponding django.http.response.JsonResponse response
    """
    ret_data = {'status_code': error.status_code, 'error': error.error}

    # Add optional description
    if getattr(error, 'description', None):
        ret_data['error_description'] = error.description

    return JsonResponse(ret_data, status=error.status_code)


def get_api_version_number_from_url(url_path: str) -> int:
    """Utility function to extract what version of the API a URL is
    If there are multiple occurrences of 'v{{VERSION}} in a url path,
    only return the first one
    EX. /v2/o/authorize will return v2.

    Args:
        url_path (str): The url being called that we want to extract the api version

    Returns:
        Optional[str]: Returns a string of v2
    """
    match = re.search(r'/v(\d+)/', url_path, re.IGNORECASE)
    if match:
        version = int(match.group(1))
        if version in Versions.supported_versions():
            return version
        else:
            raise VersionNotMatched(f'{version} extracted from {url_path}')

    return Versions.NOT_AN_API_VERSION


def validate_latin_extended_string(text: str) -> bool:
    """Checks if a string has all values (and at least one value) that fall within ascii, latin supplement, and extended:
        https://en.wikipedia.org/wiki/Latin_Extended-A

    Args:
        text (str): the text to check

    Returns:
        bool: if all strings are encoded less than U+017F (383) and it is not empty
    """
    return all(ord(char) <= 383 for char in text) and bool(text)


def check_session_and_create_access_token_extension(
    prior_include_samhsa: bool,
    grant_type: str,
    token: AccessToken,
    prior_part_d_eob_only: bool,
    session_include_samhsa: bool,
    revocation_url: str | None = None,
    revocation_index: int | None = None,
    refresh_until: datetime | None = None,
) -> None:
    """Retrieve the include_samhsa value from the session for the authorization
    or refresh request. Requires the request object to be passed in.

    Args:
        prior_include_samhsa (bool): The value the prior access_token_extension record had for include_samhsa
        grant_type (str): Grant type of the call to TokenView.post
        token (AccessToken): The access token that was generated
        prior_part_d_eob_only (bool): The prior part_d_eob_only for the previously existing AccessTokenExtension. Used
        to make sure that if the app setting has changed, that the prior part_d_eob_only value is preserved on a token
        refresh
        revocation_url (str | None): SMART Permission Ticket status list url, stored when the ticket carried one
        revocation_index (int | None): SMART Permission Ticket status list index, stored with revocation_url
        refresh_until (datetime | None): SMART Permission Ticket continuation.refresh_until, stored when set
    """
    include_samhsa = True

    if grant_type != REFRESH_TOKEN:
        include_samhsa = session_include_samhsa
    else:
        include_samhsa = prior_include_samhsa

    extension_fields = {
        'access_token': token,
        'include_samhsa': include_samhsa,
        'part_d_eob_only': prior_part_d_eob_only,
    }
    if revocation_url is not None:
        extension_fields['revocation_url'] = revocation_url
        extension_fields['revocation_index'] = revocation_index
    if refresh_until is not None:
        extension_fields['refresh_until'] = refresh_until

    AccessTokenExtension.objects.get_or_create(**extension_fields)


def create_smart_ticket_refresh_token(body: dict, token: AccessToken) -> None:
    """Creates a refresh token for a token-exchange access token whose ticket allows continuation.

    Args:
        body (dict): The token response body, updated in place
        token (AccessToken): The access token that was issued
    """
    refresh_token = RefreshToken.objects.create(
        user=token.user,
        token=secrets.token_urlsafe(22),
        application=token.application,
        access_token=token,
    )
    body['refresh_token'] = refresh_token.token


def check_can_token_scope_for_audit_event_scopes(scope: str) -> str:
    """Check the token being created as a result of a CAN call for AuditEvent scopes.
    Currently, we only want to apply patient/AuditEvent.rs as a scope. If .r or .s are on
    the token scope, remove those. If patient/AuditEvent.rs is not on the scope, add it.

    Args:
        scope (str): The scope parameter that was passed to the CAN token call

    Returns:
        str: The scope parameter after AuditEvent checks have been performed
    """
    log = logging.getLogger(HHS_SERVER_LOGNAME_FMT.format(__name__))

    audit_event_read_pattern = r'patient/AuditEvent\.r\b'

    # We need a different strategy for replacing patient/AuditEvent.r as it is a substring
    # of the patient/AuditEvent.rs scope. That is why regex is used.
    if re.search(audit_event_read_pattern, scope):
        scope = re.sub(audit_event_read_pattern, '', scope)

    if AUDIT_EVENT_SEARCH_SCOPE in scope:
        log.info('patient/AuditEvent.s scope requested for client_credentials call, removing it')
        scope = scope.replace(AUDIT_EVENT_SEARCH_SCOPE, '')

    if AUDIT_EVENT_SCOPE not in scope:
        log.info('patient/AuditEvent.rs scope not requested for client_credentials call, adding it')
        scope += ' ' + AUDIT_EVENT_SCOPE

    # Ensure any extra spaces are filtered
    return ' '.join(scope.split())


def build_jwks_urls():
    """Map the active environment's CSP issuers to their JWKS URLs.

    The JWKS URLs themselves are configured per environment in Django settings
    (see base_ec2.py / base_local.py).
    """
    if getattr(settings, 'TARGET_ENV', '') == 'prod':
        return {
            CLEAR_HIGHER_ISS: settings.CLEAR_HIGHER_JWKS_URL,
            IDME_HIGHER_ISS: settings.IDME_HIGHER_JWKS_URL,
        }
    return {
        CLEAR_LOWER_ISS: settings.CLEAR_LOWER_JWKS_URL,
        IDME_LOWER_ISS: settings.IDME_LOWER_JWKS_URL,
    }


def log_jwt_auth(
    grant_type: str,
    auth_status: str,
    request: HttpRequest,
    status_code: int,
    app: Application,
    log_type: str = 'request_response_middleware',
    **kwargs,
) -> None:
    """Utility function to help with logging jwt authentication and validation successes and failures"""
    logger = logging.getLogger(
        HHS_SERVER_LOGNAME_FMT.format(__name__),
        request,
    )

    log_dict = {
        'type': log_type,
        'path': request.path if request else None,
        'grant_type': grant_type,
        'auth_status': auth_status,
        'status_code': status_code,
        'app_id': app.id if app else None,
        'app_name': app.name if app else None,
        'app_client_id': app.client_id if app else None,
    }
    log_dict.update(kwargs)

    if auth_status == 'OK':
        logger.info(log_dict)
    else:
        logger.warning(log_dict)


def create_authorization_header(
    client_id: str = TEST_APP_CLIENT_ID, client_secret: str = TEST_APP_CLIENT_SECRET
) -> str:
    """
    Encodes client_id and client_secret into an HTTP Basic Authorization header.

    Args:
        - client_id (str): The id of the client
        - client_secret (str): The secret of the client

    Returns:
        - str: The encoded auth header in the format of 'Basic <encoded>'
    """
    encoded = b64encode(f'{client_id}:{client_secret}'.encode('utf-8')).decode('utf-8')
    return f'Basic {encoded}'


def tkn_checksum(token: Any) -> str:
    """Helper function to convert a token value (from oauth2_provider_accesstoken or
    oauth2_provider_refreshtoken) to a token_checksum, as the token tables have an index
    on token_checksum and not on the token column

    Args:
        token (Any): The token column value from a oauth2_provider_accesstoken or oauth2_provider_refreshtoken record

    Returns:
        str: The calculated token_checksum, used to retrieve token records from the databae
    """
    if isinstance(token, str):
        token_checksum = hashlib.sha256(token.encode('utf-8')).hexdigest()
    elif hasattr(token, 'token'):
        token_checksum = hashlib.sha256(token.token.encode('utf-8')).hexdigest()
    else:
        token_checksum = None
    return token_checksum


def format_relationships_data(user_relationships: dict[str, str]) -> dict[str, str]:
    """Helper function to add information to a user object that will inform css class changes on the v3 auth page.

    Args:
    formatted_relationships: the object at request.session['user_relationships'] as returned by the slsx relationships call

    Returns:
        formatted_relationships: now with fields to control that user's selection card on v3 auth
    """

    # expiration date logic
    for index, relationship in enumerate(user_relationships):
        if relationship['expiresAt'] is not None:
            # permission is already expired
            if relationship['expiresAt'] <= time.time():
                user_relationships[index]['expires_class'] = 'expire-text--red'
                user_relationships[index]['formatted_expires_at'] = 'Authorization Expired'
                user_relationships[index]['disable_expired'] = 'disabled'
                user_relationships[index]['disable_button'] = 'ds-c-button--disabled'
            else:
                # format expiresAt month/day/year
                dt = datetime.fromtimestamp(int(relationship['expiresAt']))
                formatted_date = dt.strftime('%m-%d-%Y')
                date_text = 'Authorization ends ' + formatted_date
                user_relationships[index]['formatted_expires_at'] = date_text
                user_relationships[index]['disable_expired'] = ''
                user_relationships[index]['disable_button'] = ''

                # if expiry is less than a month away, red text
                diff = int(relationship['expiresAt']) - time.time()
                if diff <= (timedelta(days=RELATIONSHIP_EXPIRATION_SOON_DAYS).total_seconds()):
                    user_relationships[index]['expires_class'] = 'expire-text--red'
                else:
                    user_relationships[index]['expires_class'] = 'expire-text'
        else:
            # indefinite permission
            user_relationships[index]['formatted_expires_at'] = ''
    return user_relationships
