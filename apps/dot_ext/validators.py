import base64
import binascii
import json
import os
import re
import zlib
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from os import path as ospath
from typing import Any, Union

import jwt
import requests
import urllib3
import waffle
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.urls import reverse
from django.utils.encoding import force_str
from django.utils.html import strip_tags
from django.utils.translation import gettext_lazy as _
from fhir.resources.R4B.address import Address
from fhir.resources.R4B.codeableconcept import CodeableConcept
from fhir.resources.R4B.coding import Coding
from fhir.resources.R4B.contactpoint import ContactPoint
from fhir.resources.R4B.humanname import HumanName
from fhir.resources.R4B.identifier import Identifier
from fhir.resources.R4B.meta import Meta
from fhir.resources.R4B.parameters import Parameters, ParametersParameter
from fhir.resources.R4B.patient import Patient
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.validators import URIValidator, urlsplit
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError

from apps.constants import CLIENT_CREDENTIALS_ACCEPTED_JWT_ALGORITHMS
from apps.dot_ext.constants import (
    APPLICATION_DOES_NOT_HAVE_THIS_AUTH_TYPE_ENABLED,
    ASYMMETRIC_AUTH_REQUIRED_PARAMS,
    AUTH_CODE_SUPPORTED_TYPES,
    CC_SYSTEM_CODING_SYSTEM,
    CC_SYSTEM_MEDICARE_NUMBER,
    CC_SYSTEM_SOCIAL_SECURITY_NUMBER,
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS,
    CLIENT_ASSERTION_TYPE_VALUE,
    CLIENT_CREDENTIALS_REQUIRED_CLAIM_FIELDS,
    CLIENT_CREDENTIALS_SUPPORTED_TYPES,
    CSP_IAL_ACCEPTED_JWT_ALGORITHMS,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
    JWT_REQUIRED_PARAMS,
    MBI_REGEX,
    PARAMETERS_ID_MATCH_META,
    PATIENT_ID_MATCH_META,
    SMART_PERMISSION_TICKET_REQUIRED_PARAMS,
    SUBJECT_TOKEN_TYPE_VALUE,
    TICKET_CONTINUATION_INVALID_ERROR,
    TICKET_CONTINUATION_WITHOUT_REVOCATION_ERROR,
    TICKET_PATIENT_MBI_MISSING_ERROR,
    TICKET_REQUIRED_CLAIM_FIELDS,
    TICKET_REVOCATION_CHECK_FAILED_ERROR,
    TICKET_REVOCATION_MAX_BITSTRING_BYTES,
    TICKET_REVOCATION_MAX_RESPONSE_BYTES,
    TICKET_REVOCATION_REQUEST_TIMEOUT_SECONDS,
    TICKET_REVOKED_ERROR,
    TICKET_SCOPE_NOT_PERMITTED_ERROR,
    TOKEN_EXCHANGE_SUPPORTED_TYPES,
    URL_REGEX,
    YYYY_MM_DD_REGEX,
)
from apps.dot_ext.parser import normalize_address
from apps.dot_ext.scopes import CapabilitiesScopes
from apps.dot_ext.utils import build_jwks_urls, log_jwt_auth, validate_latin_extended_string
from apps.testclient.utils import _start_url_with_http_or_https
from apps.versions import Versions


class RedirectURIValidator(URIValidator):
    def __init__(self, allowed_schemes):
        self.allowed_schemes = allowed_schemes

    def __call__(self, value):
        super(RedirectURIValidator, self).__call__(value)
        value = force_str(value)
        if len(value.split('#')) > 1:
            raise ValidationError('Redirect URIs must not contain fragments')
        scheme, netloc, path, query, fragment = urlsplit(value)

        if scheme.lower() not in self.allowed_schemes:
            raise ValidationError(
                'Invalid Redirect URI scheme: %s, Must be one of %s' % (scheme.lower(), self.allowed_schemes)
            )


def validate_uris(value):
    """
    This validator ensures that `value` contains valid blank-separated URIs"
    """
    v = RedirectURIValidator(oauth2_settings.ALLOWED_REDIRECT_URI_SCHEMES)
    for uri in value.split():
        v(uri)


def validate_url(value: str):
    """Validate that the value is a syntactically valid URL."""
    if not value:
        return
    value = value.strip()
    if not URL_REGEX.match(value):
        raise ValidationError('Enter a valid URL')


# Validate that there are no HTML tags
def validate_notags(value):
    if value != strip_tags(value):
        raise ValidationError(_('The text contains HTML tags. Please use plain-text only!'))


def validate_application_name(value):
    if '<' in value or '>' in value:
        raise ValidationError(
            _('Application names cannot contain angle brackets (< or >). Please use plain-text only!')
        )


# Validate the application logo imagefield in form clean
def validate_logo_image(value):
    file_extension = ospath.splitext(value.name)[1]
    if file_extension.lower() not in ['.jpg', '.jpeg', '.png']:
        raise ValidationError('The file type must be JPEG, JPG, or PNG with a .jpg, .jpeg, or .png file extension!')

    if value.size > int(settings.APP_LOGO_SIZE_MAX) * 1024:
        raise ValidationError(
            'Max file size is %sKB. Your file size is %0.1fKB' % (str(settings.APP_LOGO_SIZE_MAX), value.size / 1024)
        )

    if value.image.width > int(settings.APP_LOGO_WIDTH_MAX):
        raise ValidationError(
            'Max image width is %s. Your image width is %s.'
            % (str(settings.APP_LOGO_WIDTH_MAX), str(value.image.width))
        )

    if value.image.height > int(settings.APP_LOGO_HEIGHT_MAX):
        raise ValidationError(
            'Max image height is %s. Your image height is %s.'
            % (str(settings.APP_LOGO_HEIGHT_MAX), str(value.image.height))
        )


class JWTLoggingMixin:
    """Class for handling any error logging within JWT Authentication Validation"""

    def __init__(self, request, app, grant_type):
        self.request = request
        self.app = app
        self.grant_type = grant_type

    def _log_failure(self, error_message: str, status_code: str = HTTPStatus.BAD_REQUEST) -> None:
        log_jwt_auth(
            request=self.request,
            app=self.app,
            auth_status='FAIL',
            status_code=status_code,
            grant_type=self.grant_type,
            error_message=error_message,
        )


class BaseTokenRequestValidator(ABC, JWTLoggingMixin):
    """Base validation class for token request validation"""

    expected_subject_token_type: str | None = None
    client_assertion_type: str = CLIENT_ASSERTION_TYPE_VALUE

    def _get_required_params(self) -> list[str]:
        """
        Returns a list of required parameters for the token request validator to validate against the incoming request.
        """
        pass

    @abstractmethod
    def _get_supported_types(self) -> list[str]:
        """
        Returns a list of supported types for the specific token validator.
        """
        pass

    def validate_request_params(self):
        """Checks required params for a client_credential or asymmetric auth request and their values

        Raises:
            InvalidRequestError: if client_assertion_type is not correct

        Returns:
            JsonResponse or None: Returns a 400 error response if params are missing, else None
        """
        required_params = self._get_required_params()
        missing_params = [param for param in required_params if not self.request.POST.get(param)]

        if missing_params:
            self._log_failure(error_message=f'Missing Required Parameter(s): {", ".join(missing_params)}')
            return JsonResponse(
                {
                    'status_code': HTTPStatus.BAD_REQUEST,
                    'message': f'Missing Required Parameter(s): {", ".join(missing_params)}',
                },
                status=HTTPStatus.BAD_REQUEST,
            )

        client_assertion_type = self.request.POST.get('client_assertion_type')
        if client_assertion_type != self.client_assertion_type:
            self._log_failure(error_message=f'client_assertion_type was invalid: {client_assertion_type}')
            raise InvalidRequestError('client_assertion_type was wrong')

        # Right now the subject_token_type is only checked if expected_subject_token_type is set
        # which in this case is for the token exchange flow.
        if self.expected_subject_token_type:
            subject_token_type = self.request.POST.get('subject_token_type')
            if subject_token_type != self.expected_subject_token_type:
                self._log_failure(error_message=f'subject_token_type was invalid: {subject_token_type}')
                raise InvalidRequestError('subject_token_type was wrong')

        if 'client_secret' in self.request.POST:
            self._log_failure(error_message=f'client_secret should not be included in {self.call_type} call')
            raise InvalidRequestError(f'client_secret should not be included in {self.call_type} call')

        return None

    def check_if_call_is_allowed(self, version: int) -> None | JsonResponse:
        """Checks if the version for the call is v3 + the app is allowed to do this and has a jwks_uri

        Args:
            allowed_auth_type (str): model
            version (Versions): Version constant
            app_name (str): the name of the app

        Returns:
            None if it passes validation, JSONResponse if a validation step fails
        """
        if version != Versions.V3:
            self._log_failure(
                error_message=f'A {self.call_type} token call was made for version: {version} from app {self.app.name}.'
            )
            return JsonResponse(
                {
                    'error': 'invalid_request',
                    'message': f'A {self.call_type} token call was made for version: {version}. You must use version {Versions.V3} for {self.call_type} calls.',
                },
                status=HTTPStatus.BAD_REQUEST,
            )
        supported_types = self._get_supported_types()
        if self.app.allowed_auth_type not in supported_types:
            # Requires a 403 status code
            self._log_failure(
                error_message=f'A {self.call_type} token call was made from app {self.app.name} that does not have {self.call_type} enabled.',
                status_code=HTTPStatus.FORBIDDEN,
            )
            error_message = APPLICATION_DOES_NOT_HAVE_THIS_AUTH_TYPE_ENABLED.format(self.app.name)
            return JsonResponse(
                {
                    'error': 'invalid_grant',
                    'message': error_message,
                },
                status=HTTPStatus.FORBIDDEN,
            )

        return None


class CMSAlignedNetworksTokenRequestValidator(BaseTokenRequestValidator):
    """Validation class for token request validation specific to the CAN auth flow"""

    call_type: str = 'client_credentials'

    def _get_supported_types(self) -> list[str]:
        """Returns the list of supported types for the CMS Aligned Networks Validator."""
        return CLIENT_CREDENTIALS_SUPPORTED_TYPES

    def _get_required_params(self):
        """Returns the list of supported types for the CMS Aligned Networks Validator."""
        return JWT_REQUIRED_PARAMS


class AsymmetricAuthTokenRequestValidator(BaseTokenRequestValidator):
    """Validation class for token request validation specific to the asymmetric auth flow"""

    call_type: str = 'asymmetric_auth'

    def _get_supported_types(self) -> list[str]:
        """Returns the list of supported types for the Asymmetric Auth Validator."""
        return AUTH_CODE_SUPPORTED_TYPES

    def _get_required_params(self) -> list[str]:
        """
        Returns a list of required parameters for the token request validator to validate against the incoming request.
        """
        return ASYMMETRIC_AUTH_REQUIRED_PARAMS


class SmartPermissionTicketTokenRequestValidator(BaseTokenRequestValidator):
    """Validation class for token request validation specific to the IAS Smart Permission Ticket auth flow"""

    call_type: str = 'smart_permission_ticket'
    expected_subject_token_type: str = SUBJECT_TOKEN_TYPE_VALUE
    # Populated by _check_revocation when the ticket carries a status list pointer
    revocation_url: str | None = None
    revocation_index: int | None = None
    # Populated by _check_continuation; refresh_until of None with issue_refresh_token means indefinite
    issue_refresh_token: bool = False
    refresh_until: datetime | None = None
    # Populated by _check_patient; used to find the beneficiary's crosswalk
    patient_mbi: str | None = None

    def _get_supported_types(self) -> list[str]:
        """Returns the list of supported types for the Smart Permission Ticket Validator."""
        return TOKEN_EXCHANGE_SUPPORTED_TYPES

    def _get_required_params(self) -> list[str]:
        """
        Returns a list of required parameters for the token request validator to validate against the incoming request.
        """
        return SMART_PERMISSION_TICKET_REQUIRED_PARAMS

    def validate_request_params(self):
        """Runs the shared request param checks, then verifies the ticket and checks its scope, patient,
        continuation and revocation claims. The revocation status list is only fetched for a verified ticket.

        Returns:
            JsonResponse or None: the base class's 400 response if params are missing, else None
        """
        result = super().validate_request_params()
        if result is not None:
            return result

        ticket = self._decode_ticket()
        self._check_scopes(ticket)
        self._check_patient(ticket)
        self._check_continuation(ticket)
        self._check_revocation(ticket)
        return None

    def _decode_ticket(self) -> dict:
        """Decodes the ticket (subject_token). When the smart_permission_ticket_validation switch is active, the
        signature is verified against the requesting application's jwks_uri, along with exp/iat and the presence
        of the required claims. Otherwise the claims are read without verification, matching client assertions.

        Raises:
            InvalidRequestError: if the ticket cannot be decoded or fails verification
        """
        subject_token = self.request.POST.get('subject_token', '')
        if not waffle.switch_is_active('smart_permission_ticket_validation'):
            try:
                return jwt.decode(subject_token, options={'verify_signature': False})
            except jwt.PyJWTError as e:
                self._log_failure(error_message=f'subject_token could not be decoded: {e}')
                raise InvalidRequestError('subject_token is malformed')

        if not self.app.jwks_uri:
            self._log_failure(error_message='Cannot verify subject_token; application has no jwks_uri')
            raise InvalidRequestError('subject_token could not be verified')

        try:
            signing_key = SmartPermissionTicketJWTValidator(
                request=self.request, app=self.app, grant_type=self.grant_type
            )._get_signing_key(subject_token, self.app.jwks_uri)
            return jwt.decode(
                subject_token,
                signing_key,
                algorithms=CLIENT_CREDENTIALS_ACCEPTED_JWT_ALGORITHMS,
                leeway=timedelta(minutes=1),
                options={
                    'require': TICKET_REQUIRED_CLAIM_FIELDS,
                    # The ticket audience is the trust framework, not this server, so it is not compared here
                    'verify_aud': False,
                },
            )
        except InvalidRequestError:
            raise
        except (jwt.PyJWTError, AttributeError) as e:
            self._log_failure(error_message=f'subject_token verification failed: {e}')
            raise InvalidRequestError('subject_token could not be verified')

    def _check_scopes(self, ticket: dict) -> None:
        """Ensures every requested scope is permitted by the ticket's smart_scopes claim.

        Raises:
            InvalidRequestError: if smart_scopes is missing or malformed, or a requested scope exceeds it
        """
        smart_scopes = ticket.get('smart_scopes')
        if not isinstance(smart_scopes, list) or not all(isinstance(s, str) for s in smart_scopes):
            self._log_failure(error_message=f'Invalid smart_scopes claim in subject_token: {smart_scopes}')
            raise InvalidRequestError(TICKET_SCOPE_NOT_PERMITTED_ERROR)

        requested_scopes = self.request.POST.get('scope', '').split()
        denied = [scope for scope in requested_scopes if not ticket_scope_permits(scope, smart_scopes)]
        if denied:
            self._log_failure(error_message=f'Requested scopes not permitted by ticket smart_scopes: {denied}')
            raise InvalidRequestError(TICKET_SCOPE_NOT_PERMITTED_ERROR)

    def _check_patient(self, ticket: dict) -> None:
        """Extracts the beneficiary's MBI from subject.patient.identifier for the crosswalk lookup.

        Raises:
            InvalidRequestError: if no valid MBI identifier is present
        """
        mbi = extract_ticket_patient_mbi(ticket)
        if mbi is None:
            self._log_failure(error_message='subject_token subject.patient has no valid MBI identifier')
            raise InvalidRequestError(TICKET_PATIENT_MBI_MISSING_ERROR)
        self.patient_mbi = mbi

    def _check_continuation(self, ticket: dict) -> None:
        """Determines whether a refresh token may be issued, based on the ticket's continuation claim.

        "continuation": {"refresh_until": 1767225600}  (Unix timestamp, or null for indefinite)
        A refresh token is only issued when continuation.refresh_until is present and not already past,
        and derived refresh tokens SHALL NOT remain valid beyond refresh_until.

        Raises:
            InvalidRequestError: if the claim is malformed, or continuation is present without revocation
        """
        if 'continuation' not in ticket:
            return None

        continuation = ticket['continuation']
        if not isinstance(continuation, dict):
            self._log_failure(error_message=f'Invalid continuation claim in subject_token: {continuation}')
            raise InvalidRequestError(TICKET_CONTINUATION_INVALID_ERROR)

        # Any ticket carrying continuation MUST also carry revocation
        if ticket.get('revocation') is None:
            self._log_failure(error_message='subject_token carries continuation without revocation')
            raise InvalidRequestError(TICKET_CONTINUATION_WITHOUT_REVOCATION_ERROR)

        if 'refresh_until' not in continuation:
            return None

        refresh_until = continuation['refresh_until']
        if refresh_until is None:
            self.issue_refresh_token, self.refresh_until = True, None
            return None

        refresh_until_dt = parse_refresh_until(refresh_until)
        if refresh_until_dt is None:
            self._log_failure(error_message=f'Invalid continuation.refresh_until in subject_token: {refresh_until}')
            raise InvalidRequestError(TICKET_CONTINUATION_INVALID_ERROR)

        # A refresh token that could never be used is not issued
        if refresh_until_dt > datetime.now(timezone.utc):
            self.issue_refresh_token, self.refresh_until = True, refresh_until_dt
        return None

    def _check_revocation(self, ticket: dict) -> None:
        """Checks the ticket against the issuer's published bitstring status list.

        The ticket may carry a status list pointer:
            "revocation": {"url": "https://issuer.example/.well-known/status/patient-access", "index": 4722}
        The url serves a JSON document whose "bits" value is a base64url-encoded, gzip-compressed bitstring.
        A 1 at the zero-based index means the ticket is revoked; a 0 means it is not.

        TODO: when refresh token requests come in, re-check the revocation url/index stored on the
        AccessTokenExtension (revocation_url/revocation_index), which are carried forward on refresh.

        Raises:
            InvalidRequestError: if the revocation claim is invalid, revoked, or the status cannot be verified
        """
        revocation = ticket.get('revocation')
        if revocation is None:
            return None

        url, index = parse_revocation_pointer(revocation)
        if url is None:
            self._log_failure(error_message=f'Invalid revocation claim in subject_token: {revocation}')
            raise InvalidRequestError('subject_token revocation claim is invalid')

        try:
            revoked = is_revoked_in_status_list(url, index)
        except (requests.RequestException, urllib3.exceptions.HTTPError, ValueError) as e:
            self._log_failure(error_message=f'Ticket revocation check against {url} failed: {e}')
            raise InvalidRequestError(TICKET_REVOCATION_CHECK_FAILED_ERROR)

        if revoked:
            self._log_failure(error_message=f'Ticket revoked per status list {url} at index {index}')
            raise InvalidRequestError(TICKET_REVOKED_ERROR)

        self.revocation_url, self.revocation_index = url, index
        return None


def ticket_scope_permits(requested: str, smart_scopes: list[str]) -> bool:
    """Whether a requested SMART v2 scope is permitted by a ticket's smart_scopes, which may use a
    resource wildcard (e.g. patient/*.rs permits patient/ExplanationOfBenefit.rs and patient/Coverage.r)."""
    if CapabilitiesScopes().is_smart_subscope(requested, smart_scopes):
        return True
    try:
        req_resource, req_perms = requested.rsplit('.', 1)
        req_context, _req_type = req_resource.split('/', 1)
    except ValueError:
        return False
    for granted in smart_scopes:
        try:
            granted_resource, granted_perms = granted.rsplit('.', 1)
            granted_context, granted_type = granted_resource.split('/', 1)
        except ValueError:
            continue
        if granted_type == '*' and granted_context == req_context and set(req_perms) <= set(granted_perms):
            return True
    return False


def extract_ticket_patient_mbi(ticket: dict) -> str | None:
    """Returns the normalized (dash-free, upper-case) MBI from subject.patient.identifier, or None if absent/invalid."""
    subject = ticket.get('subject')
    patient = subject.get('patient') if isinstance(subject, dict) else None
    identifiers = patient.get('identifier') if isinstance(patient, dict) else None
    if not isinstance(identifiers, list):
        return None
    for identifier in identifiers:
        if not isinstance(identifier, dict) or identifier.get('system') != CC_SYSTEM_MEDICARE_NUMBER:
            continue
        value = identifier.get('value')
        if not isinstance(value, str):
            return None
        mbi = value.replace('-', '').strip().upper()
        return mbi if MBI_REGEX.match(mbi) else None
    return None


def parse_refresh_until(refresh_until: Any) -> datetime | None:
    """Returns continuation.refresh_until (a Unix timestamp) as an aware UTC datetime, or None if it is invalid."""
    # bool is a subclass of int, so exclude it explicitly
    if not isinstance(refresh_until, (int, float)) or isinstance(refresh_until, bool) or refresh_until < 0:
        return None
    try:
        return datetime.fromtimestamp(refresh_until, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def parse_revocation_pointer(revocation: Any) -> tuple[str | None, int | None]:
    """Returns (url, index) from a ticket revocation claim, or (None, None) if it is invalid."""
    if not isinstance(revocation, dict):
        return None, None
    url, index = revocation.get('url'), revocation.get('index')
    if not isinstance(url, str) or urlsplit(url).scheme.lower() != 'https':
        return None, None
    # bool is a subclass of int, so exclude it explicitly
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        return None, None
    return url, index


def decode_status_list_bits(bits: str) -> bytes:
    """Decodes a base64url (or standard base64), gzip-compressed bitstring.

    Raises:
        ValueError: if the value cannot be decoded or exceeds the allowed size
    """
    if not isinstance(bits, str) or not bits:
        raise ValueError('Status list "bits" must be a non-empty string')
    normalized = bits.strip().replace('+', '-').replace('/', '_')
    try:
        compressed = base64.urlsafe_b64decode(normalized + '=' * (-len(normalized) % 4))
        # wbits offset of 16 tells zlib to expect a gzip header
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        bitstring = decompressor.decompress(compressed, TICKET_REVOCATION_MAX_BITSTRING_BYTES)
    except (binascii.Error, zlib.error) as e:
        raise ValueError(f'Status list "bits" could not be decoded: {e}')
    if decompressor.unconsumed_tail:
        raise ValueError('Status list bitstring exceeds the maximum allowed size')
    return bitstring


def is_revoked_in_status_list(url: str, index: int) -> bool:
    """Fetches the bitstring status list at url and returns whether the bit at index is set.

    Bits are ordered most significant bit first, so index 0 is the leftmost bit of the first byte.

    Raises:
        requests.RequestException: if the status list cannot be retrieved
        urllib3.exceptions.HTTPError: if reading the streamed response body fails
        ValueError: if the status list is malformed or the index is out of range
    """
    with requests.get(
        url,
        timeout=TICKET_REVOCATION_REQUEST_TIMEOUT_SECONDS,
        allow_redirects=False,
        stream=True,
        headers={'Accept': 'application/json'},
    ) as response:
        response.raise_for_status()
        content = response.raw.read(TICKET_REVOCATION_MAX_RESPONSE_BYTES + 1, decode_content=True)

    if len(content) > TICKET_REVOCATION_MAX_RESPONSE_BYTES:
        raise ValueError('Status list response exceeds the maximum allowed size')

    try:
        status_list = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f'Status list response is not valid JSON: {e}')
    if not isinstance(status_list, dict):
        raise ValueError('Status list response must be a JSON object')

    bitstring = decode_status_list_bits(status_list.get('bits'))
    byte_index, bit_offset = divmod(index, 8)
    if byte_index >= len(bitstring):
        raise ValueError(f'Revocation index {index} is outside the status list')
    return bool((bitstring[byte_index] >> (7 - bit_offset)) & 1)


class BaseJWTValidator(ABC, JWTLoggingMixin):
    """Base validation class for JSON Web Token validation"""

    @abstractmethod
    def _get_required_fields(self) -> list[str]:
        """
        Returns a list of required claim fields for the specific token validator."""
        pass

    @abstractmethod
    def _get_waffle_switch(self) -> str:
        """
        Returns the name of the waffle switch for the specific token validator.
        """
        pass

    @abstractmethod
    def authenticate_and_validate_token(self, client_assertion: str) -> Union[None, tuple[dict, str]]:
        """
        Authenticates and validates a client assertion token. It can either return None when passing validation (for asymmetric auth flow)
        or a tuple of a dictionary and a string (for client_credentials flow where the string is the csp issuer).
        """
        pass

    def _decode_and_validate_client_assertion(self, client_assertion: str, jwks_uri: str) -> dict:
        """
        Validates and decodes a client assertion JWT token using the provided JWKS client. Used in client_credentials flow for CAN tokens
        and asymmetric auth flow.

        Args:
            client_assertion (str): The JWT token/client assertion to validate and decode.
            jwks_uri (str): The JWKS URI to fetch the signing key.

        Raises:
            InvalidRequestError: If the token is invalid or any validation checks fail.

        Returns:
            dict: The decoded JWT payload.
        """
        waffle_switch = self._get_waffle_switch()
        if waffle.switch_is_active(waffle_switch):
            required_fields = self._get_required_fields()
            # Get the signing key from the JWKS URI
            signing_key = self._get_signing_key(client_assertion, jwks_uri)
            host = _start_url_with_http_or_https(settings.HOSTNAME_URL)
            try:
                # pyjwt (decode_complete) handles:
                # header - alg in allowed alg list, kid present
                # payload - iss and sub being the client id, aud being token endpoint, exp and jti present
                data = jwt.decode_complete(
                    client_assertion,
                    signing_key,
                    issuer=self.app.client_id,
                    subject=self.app.client_id,
                    audience=host + reverse('oauth2_provider_v3:token-v3'),
                    leeway=timedelta(minutes=1),
                    options={
                        'require': required_fields,
                    },
                    algorithms=CLIENT_CREDENTIALS_ACCEPTED_JWT_ALGORITHMS,
                )
            except jwt.PyJWTError as e:
                self._log_failure(error_message=f'"Client assertion JWT decode failed: {e}')
                raise InvalidRequestError

            payload, header = data.get('payload'), data.get('header')

            if not payload or not header or header.get('typ') != 'JWT':
                self._log_failure(error_message='Malformed JWT')
                raise InvalidRequestError

            if not cache.add(f'{payload.get("iss")}-{payload.get("jti")}', 'sentinel', 300):
                self._log_failure(error_message='jti/iss combo replay')
                raise InvalidRequestError

            if payload.get('exp') - datetime.now(timezone.utc).timestamp() > 300:
                self._log_failure(error_message='JWT exp is longer than 5 minutes away')
                raise InvalidRequestError

        else:
            payload = jwt.decode(client_assertion, options={'verify_signature': False})

        return payload

    def _get_signing_key(self, token: str, jwks_uri: str):
        """
        Retrieves the signing key for a given JWT token from the specified JWKS URI. We ensure
        that the key matches both the token's 'kid' and the expected algorithm.

        Args:
            token (str): The JWT token for which the signing key is needed.
            jwks_uri (str): The JWKS URI to fetch the signing keys from.

        Raises:
            InvalidRequestError: If no matching signing key is found or multiple matching keys are found.

        Returns:
            jwt.PyJWK: The matching signing key.
        """
        jwks_client = jwt.PyJWKClient(jwks_uri)
        # Extract the algorithm and kid from the unverified header
        unverified_header = jwt.get_unverified_header(token)
        token_alg = unverified_header.get('alg')
        token_kid = unverified_header.get('kid')
        # Get potential signing keys from the JWKS URI
        potential_keys = jwks_client.get_signing_keys()
        keys_list = []
        for key in potential_keys:
            key_kty = key.key_type
            key_kid = key.key_id
            # Need to ensure that we only consider keys that match both the token's kid and alg
            # Spec here: https://hl7.org/fhir/smart-app-launch/STU2.2/client-confidential-asymmetric.html
            is_valid_rsa = token_alg.startswith('RS') and key_kty == 'RSA'
            is_valid_ec = token_alg.startswith('ES') and key_kty == 'EC'
            if key_kid == token_kid and (is_valid_rsa or is_valid_ec):
                keys_list.append(key)

        if len(keys_list) == 0:
            self._log_failure(error_message='No matching signing key found')
            raise InvalidRequestError
        elif len(keys_list) > 1:
            self._log_failure(error_message='Multiple matching signing keys found')
            raise InvalidRequestError
        else:
            return keys_list[0]


class CMSAlignedNetworksJWTValidator(BaseJWTValidator):
    """Validation class for JSON Web Token validation specific to the CAN auth flow"""

    def _get_required_fields(self) -> list[str]:
        """Returns the list of required claim fields for the CMS Aligned Networks Validator."""
        return CLIENT_CREDENTIALS_REQUIRED_CLAIM_FIELDS

    def _get_waffle_switch(self) -> str:
        """Returns the waffle switch name for the CMS Aligned Networks Validator."""
        return 'client_credentials_validation'

    def authenticate_and_validate_token(self, client_assertion: str) -> tuple[dict, str]:
        """
        Authenticates and validates a client credentials token.

        Args:
            client_assertion (str): The client credentials JWT.

        Raises:
            InvalidRequestError: If any validation step fails.

        Returns:
            tuple[dict, str]: A tuple containing the processed payload extracted from the IAL JWT and the CSP issuer.
        """
        payload = self._decode_and_validate_client_assertion(client_assertion, self.app.jwks_uri)
        id_token = self._validate_smart_extension(payload)
        csp_jwks_url, csp_issuer = self._get_csp_jwks_url(id_token)
        ial_valid = self._validate_ial_jwt(id_token, csp_jwks_url)
        processed_payload = self._parse_ial_into_parameter(ial_valid)
        return processed_payload, csp_issuer

    def _validate_smart_extension(self, payload: dict) -> dict:
        """
        Validates the CMS Smart extension within the JWT payload and extracts the id_token.

        Args:
            payload (dict): The decoded JWT payload containing extensions.

        Raises:
            InvalidRequestError: If the CMS Smart extension is missing or malformed.

        Returns:
            dict: The extracted id_token from the CMS Smart extension.
        """
        waffle_switch = self._get_waffle_switch()
        if waffle.switch_is_active(waffle_switch):
            cms_smart = payload.get('extensions', {}).get('cms_smart')
            if not cms_smart:
                self._log_failure(error_message='No CMS_Smart extension')
                raise InvalidRequestError

            if (
                cms_smart.get('version') != '1'
                or cms_smart.get('purpose_of_use') != 'PATRQT'
                or not cms_smart.get('id_token')
            ):
                self._log_failure(error_message='Malformed CMS_Smart extension')
                raise InvalidRequestError

            id_token = cms_smart.get('id_token')

            return id_token
        else:
            return payload.get('extensions', {}).get('cms_smart', {}).get('id_token')

    def _validate_ial_jwt(self, id_token: str, jwks_uri: str) -> dict:
        """Validates an IAL JWT from a trusted CSP

        Args:
            id_token (str): base64 encoded id_token jwt from cms_smart extension
            jwks_uri (str): The JWKS URI for fetching signing keys.

        Raises:
            InvalidRequestError: if any validation step fails, log and raise

        Returns:
            dict: the decoded payload of the IAL JWT
        """
        waffle_switch = self._get_waffle_switch()
        if waffle.switch_is_active(waffle_switch):
            signing_key = self._get_signing_key(id_token, jwks_uri)
            try:
                data = jwt.decode_complete(
                    id_token,
                    signing_key,
                    # leeway=timedelta(minutes=5),
                    options={
                        'require': [
                            'iss',
                            'sub',
                            'aud',
                            'jti',
                            'exp',
                            'iat',
                            'identity_assurance_level',
                            'auth_time',
                            'family_name',
                            'given_name',
                            'birthdate',
                        ],
                        'verify_aud': False,
                    },
                    algorithms=CSP_IAL_ACCEPTED_JWT_ALGORITHMS,
                )
            except jwt.PyJWTError as e:
                self._log_failure(error_message=f'"User identity JWT decode failed: {e}')
                raise InvalidRequestError
            payload, header = data.get('payload'), data.get('header')

            if not payload or not header or header.get('typ') != 'JWT':
                self._log_failure(error_message='Malformed header / payload')
                raise InvalidRequestError

            # Validate iat and auth_time
            self._validate_time_comparison(payload, 'iat', 300)
            self._validate_time_comparison(payload, 'auth_time', 300)

            if not self._validate_url_for_id_token_and_environment(payload.get('iss', '')):
                self._log_failure(error_message='The issuer of the token is not valid for this environment')
                raise InvalidRequestError

            if not cache.add(f'{payload.get("iss")}-{payload.get("jti")}', 'sentinel', 300):
                self._log_failure(error_message='jti/iss combo replay')
                raise InvalidRequestError

            if payload.get('identity_assurance_level') < 2:
                self._log_failure(
                    error_message=f'identity_assurance_level was invalid: {payload.get("identity_assurance_level")}'
                )
                raise InvalidRequestError

            if not validate_latin_extended_string(payload.get('family_name')):
                self._log_failure(
                    error_message=f'family_name is empty or has encoded characters greater than 383: {payload.get("family_name")}'
                )
                raise InvalidRequestError

            if not validate_latin_extended_string(payload.get('given_name')):
                self._log_failure(
                    error_message=f'given_name is empty or has encoded characters greater than 383: {payload.get("given_name")}'
                )
                raise InvalidRequestError

            if not re.match(YYYY_MM_DD_REGEX, payload.get('birthdate')):
                self._log_failure(error_message='birthdate was not a valid string')
                raise InvalidRequestError
        else:
            try:
                payload = jwt.decode(id_token, options={'verify_signature': False})
            except jwt.PyJWTError as e:
                self._log_failure(error_message=f'"User identity JWT decode failed: {e}')
                raise InvalidRequestError
            if not self._validate_url_for_id_token_and_environment(payload.get('iss', '')):
                self._log_failure(error_message='The issuer of the token is not valid for this environment')
                raise InvalidRequestError

        return payload

    def _validate_time_comparison(
        self, payload_data: dict[str, Any], jwt_key: str, max_age_seconds: int
    ) -> bool | InvalidRequestError:
        """
        Validates if iat or auth_time:
         1. Are numbers
         2. Does not occur in the future
         3. Is within the required amount of time.

        Args:
            payload_data: The payload of the IAL JWT after being decoded
            jwt_key: The key to get the jwt timestamp from (iat or auth_time for now)
            max_age_seconds: The max time window/delta (in seconds) that the jwt_key is valid for

        Raises:
            InvalidRequestError: if any validation step fails, log and raise

        Returns:
            True if no InvalidRequestError's are raised
        """
        # Verify we get the correct type
        try:
            jwt_key_ts = float(payload_data.get(jwt_key))
        except (TypeError, ValueError):
            self._log_failure(error_message=f'{jwt_key} was not a numeric timestamp ({jwt_key})')
            raise InvalidRequestError

        current_ts = datetime.now(timezone.utc).timestamp()
        # Verify iat or auth_time isn't in the future
        if jwt_key_ts > current_ts:
            self._log_failure(error_message=f'JWT {jwt_key} is in the future ({jwt_key})')
            raise InvalidRequestError

        # Verify iat or auth_time isn't too old
        if current_ts - jwt_key_ts > max_age_seconds:
            self._log_failure(
                error_message=f'JWT {jwt_key} was older than {float(max_age_seconds / 60)} minutes ({jwt_key})'
            )
            raise InvalidRequestError
        return True

    def _parse_ial_into_parameter(self, payload: dict) -> dict:
        """Parses an IAL token into a Patient and Parameters resource

        Args:
            payload (dict): the IAL token

        Returns:
            dict: a dictionary representing the Parameters object
        """
        patient_name = HumanName(
            use='official',
            family=payload.get('family_name'),
            given=[payload.get('given_name')],
        )

        telecoms = []
        if payload.get('phone_number') and payload.get('phone_number_verified'):
            telecoms.append(
                ContactPoint(
                    system='phone',
                    value=payload.get('phone_number'),
                    use='mobile',
                    rank=1,
                )
            )

        if payload.get('email'):
            telecoms.append(ContactPoint(system='email', value=payload.get('email'), use='home', rank=2))

        gender_map = {'f': 'female', 'm': 'male', 'o': 'other', 'u': 'unknown'}
        gender = payload.get('gender', 'u').lower()
        patient_gender = gender_map.get(gender[0], 'unknown')

        patient_birthdate = payload.get('birthdate')

        addresses = []
        if (home := payload.get('address')) and home.get('street_address'):
            street_address = home.get('street_address')

            parts = [
                street_address,
                home.get('locality', ''),
                home.get('region', ''),
                home.get('postal_code', ''),
            ]
            address_parts = ', '.join(part for part in parts if part)
            normalized_address = normalize_address(address_parts)

            if normalized_address:
                addresses.append(
                    Address(
                        use='home',
                        type='both',
                        text=normalized_address,
                        line=[normalized_address],
                        city=home.get('locality'),
                        state=home.get('region'),
                        postalCode=home.get('postal_code'),
                        country=home.get('country'),
                    )
                )

        for historical in payload.get('historical_address', []):
            if not (street_address := historical.get('street_address')):
                continue

            parts = [
                street_address,
                historical.get('locality', ''),
                historical.get('region', ''),
                historical.get('postal_code', ''),
            ]
            address_parts = ', '.join(part for part in parts if part)
            normalized_address = normalize_address(address_parts)

            if normalized_address:
                addresses.append(
                    Address(
                        use='old',
                        type='both',
                        text=normalized_address,
                        line=[normalized_address],
                        city=historical.get('locality'),
                        state=historical.get('region'),
                        postalCode=historical.get('postal_code'),
                        country=historical.get('country'),
                    )
                )

        identifiers = []
        if (ssn := payload.get('ssn_itin_short') or payload.get('SSN', '')[-4:]) and len(ssn) == 4:
            ssn_coding = Coding(
                system=CC_SYSTEM_CODING_SYSTEM,
                code='SS',
                display='Social Security Number',
            )
            ssn_type = CodeableConcept(coding=[ssn_coding])
            identifiers.append(
                Identifier(
                    use='official',
                    type=ssn_type,
                    system=CC_SYSTEM_SOCIAL_SECURITY_NUMBER,
                    value=ssn,
                )
            )

        patient_meta = Meta(profile=[PATIENT_ID_MATCH_META])

        patient = Patient(
            name=[patient_name],
            telecom=telecoms,
            gender=patient_gender,
            birthDate=patient_birthdate,
            address=addresses,
            identifier=identifiers,
            meta=patient_meta,
        )

        id_match_meta = Meta(profile=[PARAMETERS_ID_MATCH_META])

        id_match_payload = Parameters(
            id='IDIMatchInputParameters',
            meta=id_match_meta,
            parameter=[ParametersParameter(name='IDIPatient', resource=patient)],
        )

        return id_match_payload.model_dump(mode='json', exclude_none=True)

    def _get_csp_jwks_url(self, id_token: str) -> tuple[str, str]:
        """Get the JSON Web Key Set (JWKS) URL for the given ID token.

        Args:
            id_token (str): The ID token to extract the issuer from.

        Returns:
            tuple[str, str]: A tuple containing the JWKS URL and the issuer.

        Raises:
            InvalidRequestError: If the ID token does not have a valid issuer.
        """
        pre_verified_ial = jwt.decode(id_token, options={'verify_signature': False})
        csp_issuer = pre_verified_ial.get('iss', '')
        url_map = build_jwks_urls()
        csp_jwks_url = url_map.get(csp_issuer)

        if not csp_jwks_url:
            self._log_failure(error_message='id_token did not have a valid iss')
            raise InvalidRequestError

        return csp_jwks_url, csp_issuer

    def _validate_url_for_id_token_and_environment(self, issuer: str) -> bool:
        """Determine if the issuer of the id_token is valid for the environment for ID.me client_credentials
        calls
        Args:
            issuer (str): Where the token was issued from
        Returns:
            bool: Whether or not the environment is valid for the id token issuer
        """
        env = os.environ.get('TARGET_ENV', 'local')
        # if the env is prod, and the issuer is not the prod url, return false
        # or if the env is not prod, and the issuer is not the lower env url, return false
        if env == 'prod':
            valid_issuers = [IDME_HIGHER_ISS, CLEAR_HIGHER_ISS]
        else:
            valid_issuers = [IDME_LOWER_ISS, CLEAR_LOWER_ISS]
        if issuer not in valid_issuers:
            self._log_failure(error_message=f'Invalid URL for env: {env}: {issuer}')
            return False

        return True


class AsymmetricAuthJWTValidator(BaseJWTValidator):
    """Validation class for JSON Web Token validation specific to the asymmetric auth flow"""

    def _get_waffle_switch(self) -> str:
        """Returns the waffle switch name for the Asymmetric Auth Validator."""
        return 'asymmetric_auth_validation'

    def _get_required_fields(self) -> list[str]:
        """Returns the list of required claim fields for the Asymmetric Auth Validator."""
        return CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS

    def _validate_and_get_jwks_uri(self, token: str, registered_jwks_uri: str) -> None:
        """
        Validates the 'jku' (JSON Web Key URL) parameter against the expected jwks_uri.

        Args:
            token (str): the base64 encoded auth jwt
            registered_jwks_uri (str): the expected JSON Web Key URL

        Raises:
            InvalidRequestError: if the 'jku' is not valid
        """
        # Spec here: https://hl7.org/fhir/smart-app-launch/STU2.2/client-confidential-asymmetric.html
        waffle_switch = self._get_waffle_switch()
        if waffle.switch_is_active(waffle_switch):
            unverified_header = jwt.get_unverified_header(token)
            jku = unverified_header.get('jku')
            if jku:
                if jku != registered_jwks_uri:
                    self._log_failure(error_message='id_token did not have a valid jku')
                    raise InvalidRequestError(
                        status_code=HTTPStatus.BAD_REQUEST,
                    )
                return jku
            else:
                # Just use the registered JWKS URI if 'jku' is not present in the token header
                return registered_jwks_uri
        else:
            return registered_jwks_uri

    def authenticate_and_validate_token(self, client_assertion: str) -> None:
        """
        Authenticates and validates the given token using the provided client ID and JWKS client.

        Args:
            client_assertion (str): the base64 encoded auth jwt

        Returns:
            None: It just passes validation once it gets through the necessary calls

        Raises:
            InvalidRequestError: if the token is not valid
        """
        validated_jwks_uri = self._validate_and_get_jwks_uri(client_assertion, self.app.jwks_uri)
        # We can assign the result of _decode_and_validate_client_assertion to payload but it's not necessary
        # at this time for asymmetric auth since it just needs to pass validation
        self._decode_and_validate_client_assertion(client_assertion, validated_jwks_uri)
        # This is returning none right now but it can be changed to return the payload
        # in the future in case more validation/steps are needed
        return None


class SmartPermissionTicketJWTValidator(BaseJWTValidator):
    """Validation class for JSON Web Token validation specific to the smart permission ticket flow"""

    def _get_waffle_switch(self) -> str:
        """Returns the waffle switch name for the Asymmetric Auth Validator."""
        return 'smart_permission_ticket_validation'

    def _get_required_fields(self) -> list[str]:
        """Returns the list of required claim fields for the Smart Permission Ticket Validator."""
        return CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS

    def authenticate_and_validate_token(self, client_assertion: str) -> None:
        """
        Authenticates and validates the given token using the provided client ID and JWKS client.

        Args:
            client_assertion (str): the base64 encoded auth jwt

        Returns:
            None: It just passes validation once it gets through the necessary calls

        Raises:
            InvalidRequestError: if the token is not valid
        """
        payload = self._decode_and_validate_client_assertion(client_assertion, self.app.jwks_uri)
        # NOTE: More validation will be added here in future stories including subject_token
        return payload
