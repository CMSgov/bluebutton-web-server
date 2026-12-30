import html
import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from http import HTTPStatus
from urllib.parse import parse_qs, urlencode, urlparse

import waffle
from django.contrib.auth import get_user_model, logout
from django.contrib.auth.models import User
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q
from django.http import HttpRequest, JsonResponse
from django.http.response import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import (
    get_access_token_model,
    get_application_model,
    get_refresh_token_model,
)
from oauth2_provider.views.base import AuthorizationView as DotAuthorizationView
from oauth2_provider.views.base import RevokeTokenView as DotRevokeTokenView
from oauth2_provider.views.base import TokenView as DotTokenView
from oauth2_provider.views.base import app_authorized
from oauth2_provider.views.introspect import (
    IntrospectTokenView as DotIntrospectTokenView,
)
from oauthlib.oauth2 import AccessDeniedError
from oauthlib.oauth2.rfc6749.errors import AccessDeniedError as AccessDeniedTokenCustomError
from oauthlib.oauth2.rfc6749.errors import InvalidClientError, InvalidGrantError, InvalidRequestError
from rest_framework.exceptions import NotFound
from waffle import get_waffle_flag_model, switch_is_active

from apps.accounts.models import UserProfile
from apps.authorization.models import (
    DataAccessGrant,
    create_or_update_data_access_grant_client_credential_flow,
    create_or_update_data_access_grant_smart_ticket_flow,
)
from apps.capabilities.models import ProtectedCapability
from apps.constants import (
    APPLICATION_DOES_NOT_HAVE_V3_ENABLED_YET,
    AUDIT_EVENT_READ_SCOPE,
    AUDIT_EVENT_SCOPE,
    AUDIT_EVENT_SEARCH_SCOPE,
    CLIENT_CREDENTIALS,
    CODE_CHALLENGE_METHOD_S256,
    HHS_SERVER_LOGNAME_FMT,
    OPENID_SCOPE,
    REFRESH_TOKEN,
    TOKEN_EXCHANGE,
    USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY,
)
from apps.dot_ext.constants import (
    AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
    CLIENT_CREDENTIALS_TYPE,
    DATETIME_ISO_FORMAT,
    FEATURE_DISABLED,
    PATIENT_DATA_CANNOT_BE_FOUND,
    REFRESH_UNTIL_EXCEEDED_ERROR,
    TOKEN_EXCHANGE_TYPE,
    UNAUTHORIZED_AUTH_CALL_TYPE_MSG,
)
from apps.dot_ext.forms import SimpleAllowForm
from apps.dot_ext.loggers import (
    cleanup_session_auth_flow_trace,
    create_session_auth_flow_trace,
    get_session_auth_flow_trace,
    set_session_auth_flow_trace,
    set_session_auth_flow_trace_value,
    update_instance_auth_flow_trace_with_code,
)
from apps.dot_ext.models import AccessTokenExtension, Application, Approval
from apps.dot_ext.scopes import CapabilitiesScopes
from apps.dot_ext.signals import beneficiary_authorized_application
from apps.dot_ext.utils import (
    check_can_token_scope_for_audit_event_scopes,
    check_session_and_create_access_token_extension,
    create_smart_ticket_refresh_token,
    format_relationships_data,
    get_api_version_number_from_url,
    get_application_from_data,
    get_application_from_meta,
    get_oauth_param,
    json_response_from_oauth2_error,
    log_jwt_auth,
    remove_application_user_pair_tokens_data_access,
    tkn_checksum,
    validate_app_is_active,
    validate_symmetric_client_secret,
)
from apps.dot_ext.validators import (
    AsymmetricAuthJWTValidator,
    AsymmetricAuthTokenRequestValidator,
    CMSAlignedNetworksJWTValidator,
    CMSAlignedNetworksTokenRequestValidator,
    SmartPermissionTicketJWTValidator,
    SmartPermissionTicketTokenRequestValidator,
)
from apps.fhir.bluebutton.exceptions import UpstreamServerException
from apps.fhir.bluebutton.models import Crosswalk, hash_id_value
from apps.fhir.bluebutton.utils import (
    extract_fhir_id_from_patient,
    extract_mbi_from_patient,
    get_ip_from_request,
    get_matching_patients,
    get_patient_match_response_json,
)
from apps.fhir.constants import IDI_MATCH_ENDPOINT
from apps.fhir.server.settings import fhir_settings
from apps.mymedicare_cb.models import (
    create_beneficiary_record,
    get_and_update_from_refresh,
)
from apps.versions import Versions

log = logging.getLogger(HHS_SERVER_LOGNAME_FMT.format(__name__))

QP_CHECK_LIST = ['client_secret']


def get_grant_expiration(data_access_type):
    pass


def require_post_state_decorator(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        # Only enforce for the base /authorize/ (no uuid in the match)
        rm = getattr(request, 'resolver_match', None)
        if request.method == 'POST' and rm and 'uuid' not in getattr(rm, 'kwargs', {}):
            if not request.POST.get('state'):
                return JsonResponse(
                    {
                        'status_code': HTTPStatus.UNAUTHORIZED,
                        'message': 'State required in POST body.',
                    },
                    status=HTTPStatus.UNAUTHORIZED,
                )
        return view_func(request, *args, **kwargs)

    return _wrapped


@method_decorator(csrf_exempt, name='dispatch')
@method_decorator(require_post_state_decorator, name='dispatch')
class AuthorizationView(DotAuthorizationView):
    """
    Override the base authorization view from dot to
    use the custom AllowForm. Supports both GET and POST
    for OAuth params (query string OR form body).
    """

    # TODO: rename this so that it isn't the same as self.version (works but confusing)
    # this needs to be here for urls.py as_view(version) calls, but don't use it
    version = 0
    # Variable to help reduce the amount of times validate_v3_authorization_request is called
    form_class = SimpleAllowForm
    login_url = '/mymedicare/login'

    def __init__(self, version=1):
        self.version = version
        super().__init__()

    def _get_param(self, request, key, default=None):
        """Fetch a param from GET first, then POST."""
        return request.GET.get(key, request.POST.get(key, default))

    def _has_param(self, request, key):
        """True if param exists in either GET or POST."""
        return (key in request.GET) or (key in request.POST)

    def _check_for_required_params(self, request):
        missing_params = []
        v3 = True if request.path.startswith('/v3/o/authorize') else False

        if not self._get_param(request, 'code_challenge'):
            missing_params.append('code_challenge')

        code_challenge_method = self._get_param(request, 'code_challenge_method')
        if not code_challenge_method:
            missing_params.append('code_challenge_method')
        elif code_challenge_method != 'S256':
            return JsonResponse(
                {
                    'status_code': HTTPStatus.BAD_REQUEST,
                    'error': 'invalid_request',
                    'error_description': 'code_challenge_method must be S256',
                },
                status=HTTPStatus.BAD_REQUEST,
            )

        state = self._get_param(request, 'state')
        if not state:
            missing_params.append('state')
        elif len(state) < 16:
            error_message = 'State parameter should have a minimum of 16 characters'
            return JsonResponse(
                {'status_code': HTTPStatus.BAD_REQUEST, 'message': error_message},
                status=HTTPStatus.BAD_REQUEST,
            )

        # BB2-4250: This code will not execute if the application is not in the v3_early_adopter flag
        # so it will not be modified as part of BB2-4250
        if switch_is_active('v3_endpoints') and v3:
            if not self._has_param(request, 'scope'):
                missing_params.append('scope')

        if missing_params:
            return JsonResponse(
                {
                    'status_code': HTTPStatus.BAD_REQUEST,
                    'message': f'Missing Required Parameter(s): {", ".join(missing_params)}',
                },
                status=HTTPStatus.BAD_REQUEST,
            )
        else:
            return None

    def get_context_data(self, **kwargs):
        if self.version == Versions.V3:
            if 'user_relationships' in self.request.session and self.request.session['user_relationships']:
                self.request.session['user_relationships'] = format_relationships_data(
                    self.request.session['user_relationships']
                )
                kwargs['primaryUser'] = self.request.session['user_relationships'][0]
                kwargs['relationships'] = self.request.session['user_relationships']
            kwargs['beneficiary_name'] = self.request.beneficiary_name

            scopes_from_request = kwargs.get('scopes', [])
            application_scopes = list(
                ProtectedCapability.objects.filter(Q(application=self.application))
                .values_list('slug', flat=True)
                .distinct()
            )

            if not application_scopes:
                raise AccessDeniedTokenCustomError(description='No scopes provided.')

            scopes_from_request = set(scopes_from_request)
            application_scopes_set = set(application_scopes)
            matching_scopes = application_scopes_set & scopes_from_request

            # Ensure we only populate kwargs['scopes'] with scopes that are both in the request and available to the application
            # This is what controls what shows on the permissions screen
            kwargs['scopes'] = list(matching_scopes)

            # Note: scopes_from_request should always have a value if it is a v3 request, including it here is a
            # precaution. This conditional will need to be modified or expanded in case the request asks for
            # patient/Coverage.read and in the database, the application has patient/Coverage.rs for example
            if scopes_from_request and not matching_scopes:
                raise AccessDeniedTokenCustomError(description='No scopes provided.')

        context = super(AuthorizationView, self).get_context_data(**kwargs)
        context['permission_end_date_text'] = self.application.access_end_date_text()
        context['permission_end_date'] = self.application.access_end_date()

        params = [
            'client_id',
            'redirect_uri',
            'response_type',
            'scope',
            'state',
            'code_challenge',
            'code_challenge_method',
        ]
        oauth_params = {}
        for param in params:
            oauth_params[param] = self.request.GET.get(param)
        # If the oauth_params can't be extracted from the GET, use the POST
        if not oauth_params.get('client_id'):
            oauth_params = {}
            oauth_params[param] = self.request.POST.get(param)

        self.request.session['oauth_params'] = oauth_params
        if 'form' in context and self.version == Versions.V3:
            # By setting this to matching_scopes instead of application_scopes, we ensure that the scopes
            # for the access token are in the intersection of what the application is allowed to have and
            # what the request is asking for
            context['form'].initial['scope'] = ' '.join(list(matching_scopes))

        return context

    def dispatch(self, request, *args, **kwargs):
        """
        Override the base authorization view from dot to
        initially create an AuthFlowUuid object for authorization
        flow tracing in logs.
        """

        # Return early 4xx HttpResponseBadRequest if illegal query parameters detected
        sensitive_info_detected = self.sensitive_info_check(request)
        if sensitive_info_detected:
            return sensitive_info_detected

        # Ensure proper parameters and return early before starting auth flow trace
        param_check = self._check_for_required_params(request)
        if param_check:
            return param_check

        # TODO: Should the client_id match a valid application here before continuing, instead of after matching to FHIR_ID?
        if not kwargs.get('is_subclass_approvalview', False):
            # Create new authorization flow trace UUID in session and AuthFlowUuid instance, if subclass is not ApprovalView
            create_session_auth_flow_trace(request)

        try:
            self.application = validate_app_is_active(request)
            request.application_id = self.application.id
        except InvalidClientError as error:
            return TemplateResponse(
                request,
                'app_inactive_401.html',
                context={
                    'detail': error.error + ' : ' + error.description,
                },
                status=error.status_code,
            )

        path_info = self.request.__dict__.get('path_info')
        version = get_api_version_number_from_url(path_info)
        # Validate that the app is able to make v3 calls if it is a v3 call
        if version == Versions.V3:
            try:
                self.validate_v3_authorization_request()
            except AccessDeniedError:
                return JsonResponse(
                    {
                        'status_code': HTTPStatus.FORBIDDEN,
                        'message': 'Unable to verify permission',
                    },
                    status=HTTPStatus.FORBIDDEN,
                )

        # Confirm there are no AuditEvent scopes in the request. Fail the request if there are
        if (
            AUDIT_EVENT_SCOPE in request.GET.get('scope', '')
            or AUDIT_EVENT_SCOPE in request.POST.get('scope', '')
            or AUDIT_EVENT_READ_SCOPE in request.GET.get('scope', '')
            or AUDIT_EVENT_READ_SCOPE in request.POST.get('scope', '')
            or AUDIT_EVENT_SEARCH_SCOPE in request.GET.get('scope', '')
            or AUDIT_EVENT_SEARCH_SCOPE in request.POST.get('scope', '')
        ):
            message = AUDIT_EVENT_SCOPE_ERROR_MESSAGE
            if not switch_is_active('enable_auditevents'):
                message = 'Invalid scopes.'
            return JsonResponse(
                {'status_code': HTTPStatus.BAD_REQUEST, 'message': message},
                status=HTTPStatus.BAD_REQUEST,
            )

        if (
            self.application.allowed_auth_type == CLIENT_CREDENTIALS_TYPE
            or self.application.allowed_auth_type == TOKEN_EXCHANGE_TYPE
        ):
            error_message = UNAUTHORIZED_AUTH_CALL_TYPE_MSG.format(self.application.name)
            return JsonResponse(
                {'status_code': HTTPStatus.FORBIDDEN, 'message': error_message},
                status=HTTPStatus.FORBIDDEN,
            )

        request.session['version'] = self.version

        # Accept lang from GET or POST
        lang = self._get_param(request, 'lang')
        if lang in ('en', 'es'):
            request.session['auth_language'] = lang

        if request.method == 'POST' and not request.user.is_authenticated:
            post_qs = request.POST.urlencode()
            # preserve existing query too
            existing_qs = request.META.get('QUERY_STRING', '')
            merged_qs = f'{existing_qs}&{post_qs}' if existing_qs else post_qs
            next_url = f'{request.path}?{merged_qs}'
            return redirect_to_login(next_url, login_url=self.login_url)

        return super().dispatch(request, *args, **kwargs)

    def sensitive_info_check(self, request):
        for qp in QP_CHECK_LIST:
            if self._has_param(request, qp):
                return HttpResponseBadRequest(f'Illegal query parameter [{qp}] detected')
        return None

    def get_template_names(self):
        # Default template
        default_tpl = 'design_system/new_authorize_v2.html'

        if self.version == Versions.V3:
            return ['design_system/authorize_v3.html']

        return [default_tpl]

    def get_initial(self):
        initial_data = super().get_initial()
        # Prefer values parsed by DOT (self.oauth2_data); fall back to incoming request (GET/POST)
        initial_data['code_challenge'] = self.oauth2_data.get('code_challenge', None) or self._get_param(
            self.request, 'code_challenge'
        )
        initial_data['code_challenge_method'] = self.oauth2_data.get('code_challenge_method') or self._get_param(
            self.request, 'code_challenge_method'
        )
        return initial_data

    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def validate_v3_authorization_request(self):
        flag = get_waffle_flag_model().get('v3_early_adopter')
        try:
            application_user = get_user_model().objects.get(id=self.application.user_id)

            # If the v3_early_adopter does not exist in the database, a WaffleFlag object is returned,
            # but the id is None. In that case, we want to return and leave it up to the v3_endpoints switch
            # as to whether v3 calls can be made. If the flag does exist, then the id will not be None
            # and we will check to see if the flag is active for the application
            if flag.id is None or flag.is_active_for_user(application_user):
                # Update the class variable to ensure subsequent calls to dispatch don't call this function
                # more times than is needed
                return
            else:
                raise AccessDeniedError(
                    description=APPLICATION_DOES_NOT_HAVE_V3_ENABLED_YET.format(self.application.name)
                )
        except ObjectDoesNotExist:
            raise AccessDeniedError(description='Unable to verify permission.')

    def form_valid(self, form):
        client_id = form.cleaned_data['client_id']

        application = get_application_model().objects.get(client_id=client_id)
        credentials = {
            'client_id': form.cleaned_data.get('client_id'),
            'redirect_uri': form.cleaned_data.get('redirect_uri'),
            'response_type': form.cleaned_data.get('response_type', None),
            'state': form.cleaned_data.get('state', None),
            'code_challenge': form.cleaned_data.get('code_challenge', None),
            'code_challenge_method': form.cleaned_data.get('code_challenge_method', None),
        }

        scopes = form.cleaned_data.get('scope')
        allow = form.cleaned_data.get('allow')

        # Get beneficiary demographic scopes sharing choice
        share_demographic_scopes = form.cleaned_data.get('share_demographic_scopes')
        set_session_auth_flow_trace_value(self.request, 'auth_share_demographic_scopes', share_demographic_scopes)

        # Default the user sharing their SAMHSA data to True, and if it is v3, check to see what the value is
        user_approves_sharing_samhsa_data = True
        share_samhsa_log_str = ''
        if self.version == Versions.V3:
            user_approves_sharing_samhsa_data = form.cleaned_data.get('share_samhsa_data')
            # TODO: Send the data of the selected user to the form
            """
            if 'user_relationships' in self.request.session:
                # -1 because index 0 is the primary user, self.request.user
                patient_index = form.cleaned_data.get('patient_index') - 1
                if (patient_index is not None and patient_index != -1):
                    user_from_page = self.request.session['user_relationships'][form.cleaned_data.get('patient_index')]
                    #TODO: using this value, find the account of that user
            """
            if application.part_d_eob_only:
                user_approves_sharing_samhsa_data = True
            share_samhsa_log_str = 'True' if user_approves_sharing_samhsa_data else 'False'
        set_session_auth_flow_trace_value(self.request, 'auth_share_samhsa_data', share_samhsa_log_str)

        # Get scopes list available to the application
        application_available_scopes = CapabilitiesScopes().get_available_scopes(application=application)

        # Set scopes to those available to application and beneficiary demographic info choices
        scopes = ' '.join([s for s in scopes.split(' ') if s in application_available_scopes])

        # Init deleted counts
        data_access_grant_delete_cnt = 0
        access_token_delete_cnt = 0
        refresh_token_delete_cnt = 0

        try:
            if not scopes:
                # Since the create_authorization_response will re-inject scopes even when none are
                # valid, we want to pre-emptively treat this as an error case
                raise OAuthToolkitError(
                    error=AccessDeniedError(state=credentials.get('state', None)),
                    redirect_uri=credentials['redirect_uri'],
                )
            uri, headers, body, status = self.create_authorization_response(
                request=self.request,
                scopes=scopes,
                credentials=credentials,
                allow=allow,
            )
        except OAuthToolkitError as error:
            response = self.error_response(error, application)
            if not scopes:
                (
                    data_access_grant_delete_cnt,
                    access_token_delete_cnt,
                    refresh_token_delete_cnt,
                ) = remove_application_user_pair_tokens_data_access(application, self.request.user, True, False)

            beneficiary_authorized_application.send(
                sender=self,
                request=self.request,
                auth_status='FAIL',
                auth_status_code=response.status_code,
                user=self.request.user,
                application=application,
                share_demographic_scopes=share_demographic_scopes,
                share_samhsa_data=share_samhsa_log_str,
                scopes=scopes,
                allow=allow,
                access_token_delete_cnt=access_token_delete_cnt,
                refresh_token_delete_cnt=refresh_token_delete_cnt,
                data_access_grant_delete_cnt=data_access_grant_delete_cnt,
            )
            return response

        # Did the beneficiary choose not to share demographic scopes, or the application does not require them?
        if share_demographic_scopes == 'False' or (allow is True and not application.require_demographic_scopes):
            (
                data_access_grant_delete_cnt,
                access_token_delete_cnt,
                refresh_token_delete_cnt,
            ) = remove_application_user_pair_tokens_data_access(application, self.request.user, True, False)

        beneficiary_authorized_application.send(
            sender=self,
            request=self.request,
            auth_status='OK',
            auth_status_code=None,
            user=self.request.user,
            application=application,
            share_demographic_scopes=share_demographic_scopes,
            share_samhsa_data=share_samhsa_log_str,
            scopes=scopes,
            allow=allow,
            access_token_delete_cnt=access_token_delete_cnt,
            refresh_token_delete_cnt=refresh_token_delete_cnt,
            data_access_grant_delete_cnt=data_access_grant_delete_cnt,
        )

        self.success_url = uri
        log.debug('Success url for the request: {0}'.format(self.success_url))

        # Extract code from url
        url_query = parse_qs(urlparse(self.success_url).query)
        code = url_query.get('code', [None])[0]

        # Get auth flow trace session values dict.
        auth_dict = get_session_auth_flow_trace(self.request)

        # We are done using auth_uuid, clear it from the session.
        cleanup_session_auth_flow_trace(self.request)

        # Update AuthFlowUuid instance with code.
        update_instance_auth_flow_trace_with_code(auth_dict, code)

        # Check for prior tokens and remove them if they exist to ensure they can't continue to be used
        remove_application_user_pair_tokens_data_access(application, self.request.user, False, True)

        return self.redirect(self.success_url, application)


@method_decorator(csrf_exempt, name='dispatch')
@method_decorator(require_post_state_decorator, name='dispatch')
class ApprovalView(AuthorizationView):
    """
    Override the base authorization view from dot to
    use the custom AllowForm.
    """

    # TODO: rename this so that it isn't the same as self.version (works but confusing)
    # this needs to be here for urls.py as_view(version) calls, but don't use it
    version = 0
    form_class = SimpleAllowForm
    login_url = '/mymedicare/login'

    def __init__(self, version):
        self.version = version
        super().__init__(version=version)

    def is_valid_uuid(self, value: str) -> bool:
        try:
            uuid.UUID(str(value))
            return True
        except ValueError:
            return False

    def dispatch(self, request, uuid, *args, **kwargs):
        # BB2-4326: If we do not receive a valid uuid in the authorize call, throw a 404
        if not self.is_valid_uuid(uuid):
            return JsonResponse(
                {'status_code': HTTPStatus.NOT_FOUND, 'message': 'Not found.'},
                status=HTTPStatus.NOT_FOUND,
            )

        # Get auth_uuid to set again after super() return. It gets cleared out otherwise.
        auth_flow_dict = get_session_auth_flow_trace(request)
        try:
            approval = Approval.objects.get(uuid=uuid)
            if approval.expired:
                raise Approval.DoesNotExist
            if (
                approval.application
                and approval.application.client_id != request.GET.get('client_id', None)
                and approval.application.client_id != request.POST.get('client_id', None)
            ):
                raise Approval.DoesNotExist
            request.user = approval.user
        except Approval.DoesNotExist:
            pass

        # Set flag to let super method know who's calling, so auth_uuid doesn't get reset.
        kwargs['is_subclass_approvalview'] = True

        request.session['version'] = self.version

        result = super().dispatch(request, *args, **kwargs)

        if (
            hasattr(result, 'headers')
            and 'Location' in result.headers
            and 'invalid_scope' in result.headers['Location']
        ):
            return JsonResponse(
                {'status_code': HTTPStatus.BAD_REQUEST, 'message': 'Invalid scopes.'},
                status=HTTPStatus.BAD_REQUEST,
            )

        if hasattr(self, 'oauth2_data'):
            application = self.oauth2_data.get('application', None)
            if application is not None:
                approval.application = application
                approval.save()

        # Set auth_uuid after super() return
        if auth_flow_dict:
            set_session_auth_flow_trace(request, auth_flow_dict)

        return result


@method_decorator(csrf_exempt, name='dispatch')
class TokenView(DotTokenView):
    def _validate_v3_token_call(self, request: HttpRequest) -> None:
        flag = get_waffle_flag_model().get('v3_early_adopter')

        try:
            url_query = parse_qs(request._body.decode('utf-8'))
            refresh_token_from_request = url_query.get('refresh_token', [None])
            refresh_token = get_refresh_token_model().objects.get(
                token_checksum=tkn_checksum(refresh_token_from_request[0])
            )
            application = get_application_model().objects.get(id=refresh_token.application_id)
            application_user = get_user_model().objects.get(id=application.user_id)

            if flag.id is None or flag.is_active_for_user(application_user):
                return
            else:
                raise AccessDeniedError(description=APPLICATION_DOES_NOT_HAVE_V3_ENABLED_YET.format(application.name))
        except ObjectDoesNotExist:
            raise AccessDeniedError(description='Unable to verify permission.')

    def _create_or_retrieve_user(self, mbi: str, fhir_id_v3: str, request: HttpRequest = None) -> User:
        """Create or retrieve the user object associated with the mbi_hash

        Args:
            mbi (str): the patient mbi
            fhir_id_v3 (str): the v3 patient.id

        Returns:
            User: the User model of the patient from the call
        """
        # create_or_get ANB user with the given mbi TODO is MBI hash an okay user name
        mbi_hash_user_name = hash_id_value(mbi)
        # check if ANB already exists
        try:
            user = User.objects.get(
                username=mbi_hash_user_name,
            )
            # want to confirm that user is an ANB
            UserProfile.objects.get(
                user=user,
                user_type=USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY,
            )
        except (User.DoesNotExist, UserProfile.DoesNotExist):
            # If the user does not already exist, create one (and a bluebutton_crosswalk record)
            user = create_beneficiary_record(
                mbi_hash_user_name,
                mbi,
                hicn_hash=None,
                firstname='',
                lastname='',
                email='',
                date_of_birth=None,
                fhir_id_v2=None,
                fhir_id_v3=fhir_id_v3,
                user_id_type='M',
                request=request,
                user_type=USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY,
            )

        return user

    def _retrieve_prior_include_samhsa_and_part_d_eob_only_values(
        self, grant_type: str, request: HttpRequest, app_part_d_eob_only: bool
    ) -> bool:
        prior_include_samhsa = True
        prior_part_d_eob_only = app_part_d_eob_only
        refresh_token_str = None
        RefreshToken = get_refresh_token_model()

        if grant_type == REFRESH_TOKEN:
            if request:
                refresh_token_str = request.POST.get('refresh_token')

            if not refresh_token_str:
                return prior_include_samhsa, prior_part_d_eob_only

            try:
                refresh_token = RefreshToken.objects.get(token_checksum=tkn_checksum(refresh_token_str))
            except RefreshToken.DoesNotExist:
                log.info('Could not find refresh token when retrieving prior samhsa value')
                return prior_include_samhsa, prior_part_d_eob_only

            try:
                prior_access_token_extension = AccessTokenExtension.objects.get(
                    access_token_id=refresh_token.access_token_id
                )
                prior_include_samhsa = prior_access_token_extension.include_samhsa
                prior_part_d_eob_only = prior_access_token_extension.part_d_eob_only
            except AccessTokenExtension.DoesNotExist:
                # this case indicates it was an access token created before the access token extension was added
                log.info(f'No access token extension for access token id: {refresh_token.access_token_id}')
        return prior_include_samhsa, prior_part_d_eob_only

    def _retrieve_prior_ticket_continuation_values(
        self, request: HttpRequest
    ) -> tuple[str | None, int | None, datetime | None]:
        """For a refresh request, returns the SMART Permission Ticket revocation pointer and refresh_until stored on
        the prior access token's extension so they carry forward to the new token. Tokens not derived from a ticket
        (e.g. CAN or authorization_code tokens) have none of these set, so they are returned as None.

        Raises:
            InvalidGrantError: if the prior token's ticket continuation (refresh_until) has ended
        """
        refresh_token_str = request.POST.get('refresh_token')
        if not refresh_token_str:
            return None, None, None

        try:
            refresh_token = get_refresh_token_model().objects.get(token_checksum=tkn_checksum(refresh_token_str))
            prior_extension = AccessTokenExtension.objects.get(access_token_id=refresh_token.access_token_id)
        except ObjectDoesNotExist:
            # oauthlib's refresh grant performs the authoritative refresh token validation
            return None, None, None

        refresh_until = prior_extension.refresh_until
        if refresh_until is not None and refresh_until <= datetime.now(timezone.utc):
            log.info(f'Refresh rejected; ticket continuation ended at {refresh_until.isoformat()}')
            raise InvalidGrantError(description=REFRESH_UNTIL_EXCEEDED_ERROR)

        return prior_extension.revocation_url, prior_extension.revocation_index, refresh_until

    @method_decorator(sensitive_post_parameters('password'))
    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        version = get_api_version_number_from_url(self.request.path_info)
        grant_type = request.POST.get('grant_type')
        revocation_url, revocation_index, refresh_until = None, None, None
        issue_ticket_refresh_token = False

        try:
            # If it is not version 3, we don't need to check that the application is in the v3_early_adopter flag,
            # just continue with standard validation.
            # Also, we only want to execute this on refresh_token grant types, not authorization_code
            if version == Versions.V3 and grant_type == REFRESH_TOKEN:
                self._validate_v3_token_call(request)

            app = validate_app_is_active(request)

            if grant_type == REFRESH_TOKEN:
                revocation_url, revocation_index, refresh_until = self._retrieve_prior_ticket_continuation_values(
                    request
                )

            if grant_type == 'authorization_code':
                client_assertion = request.POST.get('client_assertion', '')
                client_assertion_type = request.POST.get('client_assertion_type', '')
                has_asymmetric_params = bool(client_assertion_type or client_assertion)

                if app.allowed_auth_type == CLIENT_CREDENTIALS_TYPE or app.allowed_auth_type == TOKEN_EXCHANGE_TYPE:
                    error_message = UNAUTHORIZED_AUTH_CALL_TYPE_MSG.format(app.name)
                    return JsonResponse(
                        {'status_code': HTTPStatus.FORBIDDEN, 'message': error_message},
                        status=HTTPStatus.FORBIDDEN,
                    )
                elif has_asymmetric_params:
                    # Distinguish between symmetric and asymmetric authentication by
                    # checking for the presence of a client assertion or client_assertion_type from the app above.
                    # If it is present, we will use asymmetric authentication.
                    if waffle.switch_is_active('enable_asymmetric_auth'):
                        asymmetric_auth_token_req_validator = AsymmetricAuthTokenRequestValidator(
                            request=request, app=app, grant_type=grant_type
                        )

                        # Check for required params for asymmetric authentication
                        request_validation_result = asymmetric_auth_token_req_validator.validate_request_params()
                        if request_validation_result:
                            return request_validation_result
                        # Only support v3 calls or calls having supported types
                        call_allowed_result = asymmetric_auth_token_req_validator.check_if_call_is_allowed(version)
                        if call_allowed_result:
                            return call_allowed_result

                        if not app.jwks_uri or not app.client_id:
                            return JsonResponse(
                                {
                                    'status_code': HTTPStatus.UNAUTHORIZED,
                                    'message': 'Asymmetric authentication is not properly configured for this application.',
                                },
                                status=HTTPStatus.UNAUTHORIZED,
                            )
                        try:
                            asymmetric_auth_jwt_validator = AsymmetricAuthJWTValidator(
                                request=request, app=app, grant_type=grant_type
                            )
                            asymmetric_auth_jwt_validator.authenticate_and_validate_token(client_assertion)
                            # Log successful asymmetric auth validation
                            log_jwt_auth(
                                request=request,
                                app=app,
                                auth_status='OK',
                                status_code=HTTPStatus.OK,
                                grant_type=grant_type,
                            )
                        except Exception:
                            return JsonResponse(
                                {
                                    'status_code': HTTPStatus.BAD_REQUEST,
                                    'message': 'Bad request',
                                },
                                status=HTTPStatus.BAD_REQUEST,
                            )
                    else:
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.FORBIDDEN,
                                'message': FEATURE_DISABLED.format('Asymmetric Authentication'),
                            },
                            status=HTTPStatus.FORBIDDEN,
                        )
                else:
                    is_confidential = getattr(app, 'client_type', '') == Application.CLIENT_CONFIDENTIAL
                    # Only validate client secret for confidential apps
                    if is_confidential:
                        passes_cs_validation, cs_error_message = validate_symmetric_client_secret(request)
                        if not passes_cs_validation:
                            return JsonResponse(
                                {
                                    'status_code': HTTPStatus.BAD_REQUEST,
                                    'message': cs_error_message,
                                },
                                status=HTTPStatus.BAD_REQUEST,
                            )
            elif grant_type == CLIENT_CREDENTIALS:
                # Set this so we can retrieve the app name in request_logger.py, so the app_name is available
                # in logs for client_credentials calls. This enables us to track CAN metrics app by app
                request.can_client_id = app.client_id

                can_token_req_validator = CMSAlignedNetworksTokenRequestValidator(
                    request=request, app=app, grant_type=grant_type
                )

                # Check for malformed request
                request_validation_result = can_token_req_validator.validate_request_params()
                if request_validation_result:
                    return request_validation_result

                # Only support v3 calls or calls having supported types
                call_allowed_result = can_token_req_validator.check_if_call_is_allowed(version)
                if call_allowed_result:
                    return call_allowed_result

                # since we're not getting the user info from SLS, don't return openid scope in this flow
                scopes = request.POST.get('scope', '').split()
                if OPENID_SCOPE in scopes:
                    request.POST._mutable = True
                    request.POST['scope'] = ' '.join(s for s in scopes if s != OPENID_SCOPE)
                    request.POST._mutable = False

                try:
                    can_jwt_validator = CMSAlignedNetworksJWTValidator(request=request, app=app, grant_type=grant_type)
                    id_match_payload, csp_issuer = can_jwt_validator.authenticate_and_validate_token(
                        request.POST.get('client_assertion', '')
                    )

                    headers = {
                        'X-CLIENT-ID': app.client_id,
                        'X-CLIENT-NAME': app.name,
                        'X-CLIENT-IP': get_ip_from_request(request),
                    }
                    url = f'{fhir_settings.fhir_url_v3}/v3/fhir/Patient/{IDI_MATCH_ENDPOINT}'

                    patient_bundle = get_patient_match_response_json(
                        url=url,
                        json=id_match_payload,
                        headers=headers,
                        method='POST',
                    )
                    # We do not allow multiple patient matches for client_credentials flow, so we pass False here
                    matched_patients = get_matching_patients(
                        response_json=patient_bundle, accept_multiple_patients=False
                    )
                    if matched_patients:
                        # Take the first patient from the list of matching patients. Note
                        # that there should only be one matching patient for client_credentials
                        patient = matched_patients[0]
                        mbi = extract_mbi_from_patient(patient)
                        fhir_id = extract_fhir_id_from_patient(patient)
                        user = self._create_or_retrieve_user(mbi, fhir_id, request)
                        # Log successful patient match
                        # patient, csp, and patient_match_found are added here for metrics calculations
                        log_jwt_auth(
                            request=request,
                            app=app,
                            auth_status='OK',
                            status_code=HTTPStatus.OK,
                            grant_type=grant_type,
                            csp=csp_issuer,
                            patient_match_found=True,
                            patient=fhir_id,
                        )

                        create_or_update_data_access_grant_client_credential_flow(user, app)
                    else:
                        # Log unsuccessful patient match
                        # patient, csp, and patient_match_found are added here for metrics calculations
                        log_jwt_auth(
                            request=request,
                            app=app,
                            auth_status='FAIL',
                            status_code=HTTPStatus.UNAUTHORIZED,
                            grant_type=grant_type,
                            csp=csp_issuer,
                            patient_match_found=False,
                            patient=None,
                            error_message=PATIENT_DATA_CANNOT_BE_FOUND,
                        )
                        # We return a 401 here because the token request wasn't authorized since we couldn't verify a single patient
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.UNAUTHORIZED,
                                'message': PATIENT_DATA_CANNOT_BE_FOUND,
                            },
                            status=HTTPStatus.UNAUTHORIZED,
                        )
                except Exception:
                    return JsonResponse(
                        {
                            'status_code': HTTPStatus.BAD_REQUEST,
                            'message': 'Bad request',
                        },
                        status=HTTPStatus.BAD_REQUEST,
                    )
            elif grant_type == TOKEN_EXCHANGE:
                if waffle.switch_is_active('enable_smart_permission_ticket'):
                    smart_perm_ticket_token_req_validator = SmartPermissionTicketTokenRequestValidator(
                        request=request, app=app, grant_type=grant_type
                    )

                    # Only support v3 calls or calls having supported types. Checked first so that ticket
                    # verification (JWKS and status list fetches) only runs for permitted calls.
                    call_allowed_result = smart_perm_ticket_token_req_validator.check_if_call_is_allowed(version)
                    if call_allowed_result:
                        return call_allowed_result

                    # Check for required params, then verify the ticket and its scope, patient, continuation
                    # and revocation claims
                    request_validation_result = smart_perm_ticket_token_req_validator.validate_request_params()
                    if request_validation_result:
                        return request_validation_result
                    revocation_url = smart_perm_ticket_token_req_validator.revocation_url
                    revocation_index = smart_perm_ticket_token_req_validator.revocation_index
                    refresh_until = smart_perm_ticket_token_req_validator.refresh_until
                    issue_ticket_refresh_token = smart_perm_ticket_token_req_validator.issue_refresh_token
                    try:
                        smart_perm_ticket_jwt_validator = SmartPermissionTicketJWTValidator(
                            request=request, app=app, grant_type=grant_type
                        )
                        smart_perm_ticket_jwt_validator.authenticate_and_validate_token(
                            request.POST.get('client_assertion', '')
                        )
                    except Exception:
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.BAD_REQUEST,
                                'message': 'Bad request',
                            },
                            status=HTTPStatus.BAD_REQUEST,
                        )

                    # The ticket's patient must already have a crosswalk record, matched by MBI
                    matching_crosswalks = list(
                        Crosswalk.objects.filter(_user_mbi=smart_perm_ticket_token_req_validator.patient_mbi)[:2]
                    )
                    if len(matching_crosswalks) != 1:
                        log_jwt_auth(
                            request=request,
                            app=app,
                            auth_status='FAIL',
                            status_code=HTTPStatus.UNAUTHORIZED,
                            grant_type=grant_type,
                            patient_match_found=False,
                            patient=None,
                            error_message=PATIENT_DATA_CANNOT_BE_FOUND,
                        )
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.UNAUTHORIZED,
                                'message': PATIENT_DATA_CANNOT_BE_FOUND,
                            },
                            status=HTTPStatus.UNAUTHORIZED,
                        )
                    user = matching_crosswalks[0].user
                    log_jwt_auth(
                        request=request,
                        app=app,
                        auth_status='OK',
                        status_code=HTTPStatus.OK,
                        grant_type=grant_type,
                        patient_match_found=True,
                        patient=matching_crosswalks[0].fhir_id(Versions.V3),
                    )
                    create_or_update_data_access_grant_smart_ticket_flow(user, app, refresh_until)
                else:
                    return JsonResponse(
                        {
                            'status_code': HTTPStatus.FORBIDDEN,
                            'message': FEATURE_DISABLED.format('Smart Permission Ticket'),
                        },
                        status=HTTPStatus.FORBIDDEN,
                    )
        except (InvalidClientError, InvalidGrantError, InvalidRequestError) as error:
            return json_response_from_oauth2_error(error)
        except AccessDeniedError:
            return JsonResponse(
                {'status_code': HTTPStatus.FORBIDDEN, 'message': 'Request denied'},
                status=HTTPStatus.FORBIDDEN,
            )

        prior_include_samhsa, prior_part_d_eob_only = self._retrieve_prior_include_samhsa_and_part_d_eob_only_values(
            grant_type, request, app.part_d_eob_only
        )

        url, headers, body, status = self.create_token_response(request)
        # retrieve the access token, update user_id with the user.id sourced above
        if status == HTTPStatus.OK:
            body = json.loads(body)
            access_token = body.get('access_token')
            if access_token:
                token = get_access_token_model().objects.get(token_checksum=tkn_checksum(access_token))

                check_session_and_create_access_token_extension(
                    prior_include_samhsa,
                    grant_type,
                    token,
                    prior_part_d_eob_only,
                    request.session.get('auth_share_samhsa_data', True),
                    revocation_url=revocation_url,
                    revocation_index=revocation_index,
                    refresh_until=refresh_until,
                )

                if grant_type == TOKEN_EXCHANGE:
                    # Attach the ticket's beneficiary before any refresh token is derived from this token
                    token.user_id = user.id
                    token.save()
                    if issue_ticket_refresh_token:
                        create_smart_ticket_refresh_token(body, token)

                if grant_type == CLIENT_CREDENTIALS:
                    refresh_token = get_refresh_token_model().objects.create(
                        user=user,
                        token=secrets.token_urlsafe(22),  # generate a secure random token with 22 bytes (30 chars)
                        application=app,
                        access_token=token,
                    )

                    body['refresh_token'] = refresh_token.token

                    # If the enable_auditevents switch is active, make sure the only AuditEvent scope
                    # that the token has is patient/AuditEvent.rs
                    if switch_is_active('enable_auditevents'):
                        token.scope = check_can_token_scope_for_audit_event_scopes(token.scope)
                        body['scope'] = token.scope

                    token.user_id = user.id
                    token.save()

                # Add patient id to response
                if 'patient' not in body and token.user:
                    try:
                        crosswalk = Crosswalk.objects.get(user=token.user)
                        body['patient'] = crosswalk.fhir_id(version)
                    except Crosswalk.DoesNotExist:
                        pass

                try:
                    user_profile = UserProfile.objects.get(user=token.user)
                    user_is_anb = user_profile.user_type == USER_TYPE_ALIGNED_NETWORKS_BENEFICIARY
                except UserProfile.DoesNotExist:
                    user_is_anb = False

                app_authorized.send(sender=self, request=request, token=token)

                dag_expiry = ''
                # Ticket-derived grants (token exchange, or a refresh of a token that carries refresh_until) always
                # report their grant expiry, which never extends past the ticket's continuation.refresh_until
                if user_is_anb or grant_type == TOKEN_EXCHANGE or refresh_until is not None:
                    try:
                        dag = DataAccessGrant.objects.get(beneficiary=token.user, application=app)
                        if grant_type == REFRESH_TOKEN and user_is_anb:
                            dag.update_90_day_rolling_window()
                        dag.cap_expiration_date(refresh_until)
                        if dag.expiration_date is not None:
                            dag_expiry = dag.expiration_date.strftime(DATETIME_ISO_FORMAT)
                    except DataAccessGrant.DoesNotExist:
                        dag_expiry = ''
                elif app.data_access_type == 'THIRTEEN_MONTH':
                    try:
                        dag = DataAccessGrant.objects.get(beneficiary=token.user, application=app)
                        if dag.expiration_date is not None:
                            dag_expiry = dag.expiration_date.strftime(DATETIME_ISO_FORMAT)
                    except DataAccessGrant.DoesNotExist:
                        dag_expiry = ''
                elif app.data_access_type == 'ONE_TIME':
                    expires_at = datetime.now(timezone.utc) + timedelta(seconds=body['expires_in'])
                    dag_expiry = expires_at.strftime(DATETIME_ISO_FORMAT)
                elif app.data_access_type == 'RESEARCH_STUDY':
                    dag_expiry = ''
                # set dag_expiry based on 24 hours past the id_token auth time for client_credentials

                # Get the crosswalk for the user from token.user
                # This gets us the mbi and other info we need from the crosswalk
                if grant_type == REFRESH_TOKEN:
                    try:
                        crosswalk = Crosswalk.objects.get(user=token.user)
                        get_and_update_from_refresh(
                            crosswalk.user_mbi,
                            crosswalk.user.username,
                            crosswalk.user_hicn_hash,
                            request,
                        )
                    except Crosswalk.DoesNotExist:
                        log.debug('Unable to find crosswalk record during a token refresh')
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.NOT_FOUND,
                                'message': 'Not found.',
                            },
                            status=HTTPStatus.NOT_FOUND,
                        )
                    except UpstreamServerException:
                        log.debug('Failed to retrieve data from data source.')
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.BAD_GATEWAY,
                                'message': 'Failed to retrieve data from data source.',
                            },
                            status=HTTPStatus.BAD_GATEWAY,
                        )
                    except NotFound:
                        log.debug('Unable to find patient data during a token refresh')
                        return JsonResponse(
                            {
                                'status_code': HTTPStatus.NOT_FOUND,
                                'message': 'Not found.',
                            },
                            status=HTTPStatus.NOT_FOUND,
                        )

                body['access_grant_expiration'] = dag_expiry
            body = json.dumps(body)

        response = HttpResponse(content=body, status=status)
        for k, v in headers.items():
            response[k] = v
        return response


@method_decorator(csrf_exempt, name='dispatch')
class RevokeTokenView(DotRevokeTokenView):
    @method_decorator(sensitive_post_parameters('password'))
    def post(self, request, *args, **kwargs):
        try:
            meta_app = get_application_from_meta(request)
        except InvalidClientError as e:
            return json_response_from_oauth2_error(e)

        if meta_app is not None and not meta_app.active:
            return JsonResponse(
                {'status_code': HTTPStatus.FORBIDDEN, 'description': 'Application is not active or does not exist.'},
                status=HTTPStatus.FORBIDDEN,
            )

        try:
            data_app = get_application_from_data(request)
        except (InvalidClientError, InvalidRequestError):
            # If we couldn't find client from request, that suggests that the token was invalid, return 200
            return HttpResponse(status=HTTPStatus.OK)

        if data_app is not None and not data_app.active:
            return JsonResponse(
                {'status_code': HTTPStatus.FORBIDDEN, 'description': 'Application is not active or does not exist.'},
                status=HTTPStatus.FORBIDDEN,
            )

        if meta_app and data_app and meta_app != data_app:
            return JsonResponse(
                {
                    'status_code': HTTPStatus.FORBIDDEN,
                    'description': 'Application did not have access to the provided token.',
                },
                status=HTTPStatus.FORBIDDEN,
            )

        return super().post(request, *args, **kwargs)


@method_decorator(csrf_exempt, name='dispatch')
class RevokeView(DotRevokeTokenView):
    @method_decorator(sensitive_post_parameters('password'))
    def post(self, request, *args, **kwargs):
        at_model = get_access_token_model()
        try:
            app = validate_app_is_active(request)
        except (InvalidClientError, InvalidGrantError) as error:
            return json_response_from_oauth2_error(error)

        tkn = request.POST.get('token')
        if tkn is not None:
            escaped_tkn = html.escape(tkn)
        else:
            escaped_tkn = ''

        try:
            token = at_model.objects.get(token_checksum=tkn_checksum(tkn))
        except at_model.DoesNotExist:
            log.debug(f'Token {escaped_tkn} was not found.')

        try:
            dag = DataAccessGrant.objects.get(beneficiary=token.user, application=app)
            dag.delete()
        except Exception:
            log.debug(f'DAG lookup failed for token {escaped_tkn}.')

        return super().post(request, args, kwargs)


@method_decorator(csrf_exempt, name='dispatch')
class IntrospectTokenView(DotIntrospectTokenView):
    def get(self, request, *args, **kwargs):
        try:
            validate_app_is_active(request)
        except InvalidClientError as error:
            return json_response_from_oauth2_error(error)

        return super(IntrospectTokenView, self).get(request, args, kwargs)

    def post(self, request, *args, **kwargs):
        try:
            validate_app_is_active(request)
        except InvalidClientError as error:
            return json_response_from_oauth2_error(error)

        return super(IntrospectTokenView, self).post(request, *args, **kwargs)


class PermissionScreenLogoutView(View):
    def post(self, request, *args, **kwargs):
        # Save version before logout clears the session
        version = request.session.get('version', None)
        asymmetric_auth = request.session.get('asymmetric_auth', False)

        # Save the original OAuth params before logout
        oauth_params = {
            'client_id': get_oauth_param(request, 'client_id', 'auth_client_id'),
            'redirect_uri': get_oauth_param(request, 'redirect_uri'),
            'response_type': get_oauth_param(request, 'response_type'),
            'state': get_oauth_param(request, 'state'),
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
            'code_challenge': request.session.get('oauth_params', {}).get('code_challenge'),
            'scope': request.session.get('oauth_params', {}).get('scope'),
            'code_verifier': request.session.get('code_verifier'),
        }

        # Remove None values
        oauth_params = {k: v for k, v in oauth_params.items() if v is not None}

        # Clear token and log out
        request.session.pop('token', None)
        logout(request)

        # this is to avoid a corrupted session warning - though I am still seeing that warning
        request.session.cycle_key()

        # Restore version after logout
        if version is not None:
            request.session['version'] = version

            if 'testclient' in oauth_params.get('redirect_uri', ''):
                # this is the key that the testclient looks for
                request.session['api_ver'] = version
                request.session['code_verifier'] = oauth_params.get('code_verifier')
                request.session['client_id'] = oauth_params.get('client_id')
                request.session['asymmetric_auth'] = asymmetric_auth

        oauth_params.pop('code_verifier', None)
        # Rebuild the authorize URL with original params
        base_url = request.build_absolute_uri('/').rstrip('/')
        authorize_url = f'{base_url}/v3/o/authorize?{urlencode(oauth_params)}'

        return redirect(authorize_url)
