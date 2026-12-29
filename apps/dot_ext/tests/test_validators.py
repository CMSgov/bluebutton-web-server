import base64
import copy
import datetime
import gzip
import json
import os
from datetime import timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
import requests
import urllib3
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.test import TestCase
from django.urls import reverse
from freezegun import freeze_time
from jwt.algorithms import RSAAlgorithm
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError
from waffle.testutils import override_switch

from apps.constants import (
    CLIENT_CREDENTIALS,
    TEST_APP_CLIENT_ID,
    TOKEN_EXCHANGE,
)
from apps.dot_ext.constants import (
    ASYMMETRIC_AUTH_REQUIRED_PARAMS,
    AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
    AUTH_CODE_AND_TOKEN_EXCHANGE_TYPE,
    AUTH_CODE_TYPE,
    CC_SYSTEM_MEDICARE_NUMBER,
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS,
    CLIENT_ASSERTION_TYPE_VALUE,
    CLIENT_CREDENTIALS_REQUIRED_CLAIM_FIELDS,
    CLIENT_CREDENTIALS_TYPE,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
    JWT_REQUIRED_PARAMS,
    SMART_PERMISSION_TICKET_REQUIRED_PARAMS,
    SUBJECT_TOKEN_TYPE_VALUE,
    TICKET_CONTINUATION_INVALID_ERROR,
    TICKET_CONTINUATION_WITHOUT_REVOCATION_ERROR,
    TICKET_PATIENT_MBI_MISSING_ERROR,
    TICKET_REVOCATION_CHECK_FAILED_ERROR,
    TICKET_REVOCATION_MAX_RESPONSE_BYTES,
    TICKET_REVOKED_ERROR,
    TICKET_SCOPE_NOT_PERMITTED_ERROR,
    TICKET_VERIFICATION_FAILED_ERROR,
    TOKEN_EXCHANGE_TYPE,
)
from apps.dot_ext.validators import (
    AsymmetricAuthJWTValidator,
    AsymmetricAuthTokenRequestValidator,
    CMSAlignedNetworksJWTValidator,
    CMSAlignedNetworksTokenRequestValidator,
    SmartPermissionTicketJWTValidator,
    SmartPermissionTicketTokenRequestValidator,
    validate_url,
)
from apps.testclient.utils import _start_url_with_http_or_https
from apps.versions import Versions

CLIENT_ASSERTION_PAYLOAD = {
    'iss': 'test-client-id',
    'sub': 'test-client-id',
    'aud': 'payload',
    'jti': 'payload',
    'exp': datetime.datetime.now(timezone.utc).timestamp(),
}
EXTENSIONS_PAYLOAD = {
    'extensions': {
        'cms_smart': {
            'version': '1',
            'purpose_of_use': 'PATRQT',
            'id_token': 'alksjdlksajdlskajdskladsksdalkdsakldaskldaskljadsj',
        }
    }
}
CMS_ALIGNED_NETWORKS_PAYLOAD = {**CLIENT_ASSERTION_PAYLOAD, **EXTENSIONS_PAYLOAD}
VALID_IAL_JWT_PAYLOAD = {
    'iss': 'test_iss',
    'jti': 'test_validate_ial_jwt',
    'sub': 'test_sub',
    'aud': 'test_aud',
    'exp': datetime.datetime.now(timezone.utc).timestamp() + 300,
    'iat': datetime.datetime.now(timezone.utc).timestamp(),
    'auth_time': datetime.datetime.now(timezone.utc).timestamp() - 60,
    'identity_assurance_level': 2,
    'family_name': 'Doe',
    'given_name': 'John',
    'birthdate': '1990-01-01',
}

VALID_VALIDATOR_AND_AUTH_TYPE_PAIRS = [
    (AsymmetricAuthTokenRequestValidator, AUTH_CODE_TYPE),
    (AsymmetricAuthTokenRequestValidator, AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE),
    (AsymmetricAuthTokenRequestValidator, AUTH_CODE_AND_TOKEN_EXCHANGE_TYPE),
    (CMSAlignedNetworksTokenRequestValidator, CLIENT_CREDENTIALS_TYPE),
    (CMSAlignedNetworksTokenRequestValidator, AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE),
    (SmartPermissionTicketTokenRequestValidator, TOKEN_EXCHANGE_TYPE),
    (SmartPermissionTicketTokenRequestValidator, AUTH_CODE_AND_TOKEN_EXCHANGE_TYPE),
]
INVALID_VALIDATOR_AND_AUTH_TYPE_PAIRS = [
    (AsymmetricAuthTokenRequestValidator, CLIENT_CREDENTIALS_TYPE),
    (AsymmetricAuthTokenRequestValidator, TOKEN_EXCHANGE_TYPE),
    (CMSAlignedNetworksTokenRequestValidator, AUTH_CODE_TYPE),
    (CMSAlignedNetworksTokenRequestValidator, TOKEN_EXCHANGE_TYPE),
    (CMSAlignedNetworksTokenRequestValidator, AUTH_CODE_AND_TOKEN_EXCHANGE_TYPE),
    (SmartPermissionTicketTokenRequestValidator, AUTH_CODE_TYPE),
    (SmartPermissionTicketTokenRequestValidator, CLIENT_CREDENTIALS_TYPE),
    (SmartPermissionTicketTokenRequestValidator, AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE),
]

TICKET_PATIENT_MBI = '1EG4-TE5-MK73'
TICKET_BASE_CLAIMS = {
    'iss': 'https://trusted-issuer.org',
    'smart_scopes': ['patient/*.rs'],
    'subject': {
        'patient': {
            'resourceType': 'Patient',
            'identifier': [{'system': CC_SYSTEM_MEDICARE_NUMBER, 'value': TICKET_PATIENT_MBI}],
        }
    },
}
# Stands in for the key published at the requesting application's jwks_uri
TICKET_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
TICKET_JWKS_URI = 'https://client.example.org/.well-known/jwks.json'


def encode_ticket(claims: dict, signing_key=TICKET_RSA_KEY) -> str:
    """RS384-signs a ticket, defaulting the required claims. A claim set to None is omitted."""
    now = int(datetime.datetime.now(timezone.utc).timestamp())
    ticket_claims = {
        'sub': 'pat-user',
        'aud': 'https://hte.cms.gov/aligned-networks',
        'iat': now,
        'exp': now + 24 * 3600,
        'jti': 'ticket-jti',
        **claims,
    }
    ticket_claims = {k: v for k, v in ticket_claims.items() if v is not None}
    return jwt.encode(ticket_claims, signing_key, algorithm='RS384', headers={'kid': 'ticket-kid'})


@pytest.fixture
def verified_tickets(db):
    """Enables ticket verification, with TICKET_RSA_KEY as the key published at the application's jwks_uri."""
    with (
        override_switch('smart_permission_ticket_validation', active=True),
        patch(
            'apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key',
            return_value=TICKET_RSA_KEY.public_key(),
        ) as mock_get_signing_key,
    ):
        yield mock_get_signing_key


VALID_POST_DATA = {
    CMSAlignedNetworksTokenRequestValidator: {
        'grant_type': CLIENT_CREDENTIALS,
        'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
        'client_assertion': 'valid.jwt.string',
        'scope': 'patient/ExplanationOfBenefit.rs',
    },
    AsymmetricAuthTokenRequestValidator: {
        'grant_type': 'authorization_code',
        'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
        'client_assertion': 'valid.jwt.string',
        'scope': 'patient/ExplanationOfBenefit.rs',
        'redirect_uri': 'a redirect_uri',
        'code': 'a code',
        'code_verifier': 'a code verifier',
    },
    SmartPermissionTicketTokenRequestValidator: {
        'grant_type': TOKEN_EXCHANGE,
        'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
        'client_assertion': 'valid.jwt.string',
        'scope': 'patient/ExplanationOfBenefit.rs',
        'subject_token': encode_ticket(TICKET_BASE_CLAIMS),
        'subject_token_type': SUBJECT_TOKEN_TYPE_VALUE,
    },
}


def make_validator(validator_class):
    """Helper function for tests to help make a validator instance with default data"""
    # Asymmetric should have authorization_code grant type, otherwise CAN has client credentials
    if (validator_class == AsymmetricAuthJWTValidator) or (validator_class == AsymmetricAuthTokenRequestValidator):
        grant_type = 'authorization_code'
    elif (validator_class == CMSAlignedNetworksJWTValidator) or (
        validator_class == CMSAlignedNetworksTokenRequestValidator
    ):
        grant_type = 'client_credentials'
    else:
        grant_type = TOKEN_EXCHANGE

    app = SimpleNamespace(
        id=1,
        name='new_app',
        client_id='test_client_id',
        allowed_auth_type=AUTH_CODE_TYPE,
    )
    if validator_class == SmartPermissionTicketTokenRequestValidator:
        app.jwks_uri = TICKET_JWKS_URI
    request = SimpleNamespace(path='v3/o/token')
    return validator_class(app=app, request=request, grant_type=grant_type)


def create_mock_pyjwk(kid: str, kty: str, fake_key: str) -> MagicMock:
    """Helper factory to create mock objects that mirror jwks_client.get_signing_keys() return."""
    mock_jwk_obj = MagicMock()
    mock_jwk_obj.key_id = kid
    mock_jwk_obj.key_type = kty
    mock_jwk_obj.key = fake_key
    return mock_jwk_obj


def load_fhir_json(filename):
    """Helper function to load JSON test data from the test_data directory."""
    base_path = os.path.dirname(__file__)
    file_path = os.path.join(base_path, 'test_data', filename)
    with open(file_path, 'r') as f:
        return json.load(f)


class ValidateURLTests(TestCase):
    def test_valid_urls(self):
        valid_urls = [
            'https://example.com',
            'https://foo.bar/baz',
            'https://sub.domain.co.uk/path?query=1',
        ]
        for url in valid_urls:
            try:
                validate_url(url)
            except ValidationError:
                self.fail(f'validate_url() raised ValidationError unexpectedly for {url}')

    def test_invalid_urls(self):
        invalid_urls = [
            'not-a-url',
            'example',
            'http://',
            '://example.com',
            'javascript:alert(document.cookie)',
            'javascript:alert(document.domain)',
            'https://localhost',
            'http://localhost',
            ' ',
        ]
        for url in invalid_urls:
            with self.assertRaises(ValidationError, msg=f'Expected failure for {url}'):
                validate_url(url)

    def test_empty_value_allowed(self):
        """Empty values should pass without raising error"""
        try:
            validate_url('')
            validate_url(None)
        except ValidationError:
            self.fail('validate_url() raised ValidationError for empty value')


@pytest.mark.parametrize(
    'validator_class, expected_fields',
    [
        (AsymmetricAuthJWTValidator, CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS),
        (CMSAlignedNetworksJWTValidator, CLIENT_CREDENTIALS_REQUIRED_CLAIM_FIELDS),
        (SmartPermissionTicketJWTValidator, CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS),
    ],
)
def test_get_required_fields(validator_class, expected_fields):
    """Test that the validator returns the correct required fields."""
    validator = make_validator(validator_class)
    assert validator._get_required_fields() == expected_fields


@pytest.mark.parametrize(
    'validator_class, expected_params',
    [
        (AsymmetricAuthTokenRequestValidator, ASYMMETRIC_AUTH_REQUIRED_PARAMS),
        (CMSAlignedNetworksTokenRequestValidator, JWT_REQUIRED_PARAMS),
        (SmartPermissionTicketTokenRequestValidator, SMART_PERMISSION_TICKET_REQUIRED_PARAMS),
    ],
)
def test_get_required_params(validator_class, expected_params):
    """Test that the validator returns the correct required params."""
    validator = make_validator(validator_class)
    assert validator._get_required_params() == expected_params


@pytest.mark.parametrize(
    'validator_class, waffle_switch',
    [
        (AsymmetricAuthJWTValidator, 'asymmetric_auth_validation'),
        (CMSAlignedNetworksJWTValidator, 'client_credentials_validation'),
        (SmartPermissionTicketJWTValidator, 'smart_permission_ticket_validation'),
    ],
)
def test_get_waffle_switch(validator_class, waffle_switch):
    """Test that the validator returns the correct waffle switch."""
    validator = make_validator(validator_class)
    assert validator._get_waffle_switch() == waffle_switch


@pytest.mark.django_db
@pytest.mark.parametrize(
    'jku, header, should_raise',
    [
        # Case for testing the 'jku' header field validation matches the expected JWKS URL
        (
            'https://example.com/jwks.json',
            {'typ': 'JWT', 'kid': 'some-kid', 'jku': 'https://example.com/jwks.json'},
            False,
        ),
        # Case where the 'jku' header is missing
        ('https://example.com/jwks.json', {'typ': 'JWT', 'kid': 'some-kid'}, False),
        # Case where the 'jku' header does not match the expected JWKS URL
        (
            'different-jwks_url',
            {'typ': 'JWT', 'kid': 'some-kid', 'jku': 'https://example.com/jwks.json'},
            True,
        ),
    ],
)
@override_switch('asymmetric_auth_validation', active=True)
def test_validate_and_get_jwks_uri(jku, header, should_raise):
    """Test the validation of the 'jku' header field for successful and unsuccessful cases."""
    validator = make_validator(AsymmetricAuthJWTValidator)
    token = jwt.encode(CLIENT_ASSERTION_PAYLOAD.copy(), 'secret', algorithm='HS256', headers=header)

    if should_raise:
        with pytest.raises(InvalidRequestError):
            validator._validate_and_get_jwks_uri(token, jku)
    else:
        response = validator._validate_and_get_jwks_uri(token, jku)
        assert response == jku


@pytest.mark.django_db
@pytest.mark.parametrize(
    'claim_key, subtract, time_delta, string, should_raise',
    [
        # Case where the 'auth_time' field is a string, which should raise an error
        (
            'auth_time',
            False,
            0,
            True,
            True,
        ),
        # Case where the 'iat' field is a string, which should raise an error
        (
            'iat',
            False,
            0,
            True,
            True,
        ),
        # Case where the 'auth_time' field is in the future, which should raise an error
        (
            'auth_time',
            False,
            60,
            False,
            True,
        ),
        # Case where the 'iat' field is in the future, which should raise an error
        (
            'iat',
            False,
            60,
            False,
            True,
        ),
        # Case where the 'auth_time' field is too far in the past, which should raise an error
        (
            'auth_time',
            True,
            301,
            False,
            True,
        ),
        # Case where the 'iat' field is too far in the past, which should raise an error
        (
            'iat',
            True,
            301,
            False,
            True,
        ),
        # Case where the 'auth_time' field is within the acceptable time window, which should not raise an error
        (
            'auth_time',
            True,
            180,
            False,
            False,
        ),
        # Case where the 'iat' field is within the acceptable time window, which should not raise an error
        (
            'iat',
            True,
            180,
            False,
            False,
        ),
    ],
)
def test_validate_time_comparison(claim_key, subtract, time_delta, string, should_raise):
    """Test the successful and unsuccessful _validate_time_comparison cases."""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    test_payload = VALID_IAL_JWT_PAYLOAD.copy()
    if subtract:
        test_payload[claim_key] = datetime.datetime.now(timezone.utc).timestamp() - time_delta
    else:
        if string:
            test_payload[claim_key] = "I'm a string"
        else:
            test_payload[claim_key] = datetime.datetime.now(timezone.utc).timestamp() + time_delta
    if should_raise:
        with pytest.raises(InvalidRequestError):
            validator._validate_time_comparison(test_payload, claim_key, 300)
    else:
        response = validator._validate_time_comparison(test_payload, claim_key, 300)
        assert response is True


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, jti',
    [
        (CMSAlignedNetworksJWTValidator, 'can_cache_replay'),
        (AsymmetricAuthJWTValidator, 'asym_auth_cache_replay'),
        (SmartPermissionTicketJWTValidator, 'smart_permission_ticket_cache_replay'),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_and_decode_token_cache_successful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    jti,
):
    """Test correct cache behavior for _validate_and_decode_token"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    with freeze_time() as frozen_time:
        # Don't modify the original CMS_ALIGNED_NETWORKS_PAYLOAD directly
        test_payload = CMS_ALIGNED_NETWORKS_PAYLOAD.copy()
        test_payload['jti'] = jti
        mock_decode_complete.return_value = {
            'payload': test_payload,
            'header': {'typ': 'JWT'},
        }

        result = validator._decode_and_validate_client_assertion('token', 'jwks_uri')
        assert result == test_payload

        # Assert cache has the key we'd expect and that the result is what we'd expect
        cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
        assert cache.get(cache_key) == 'sentinel'

        # Advance time by 300 seconds and assert cache no longer has key
        frozen_time.tick(delta=datetime.timedelta(seconds=300))
        assert cache.get(cache_key) is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, jti',
    [
        (CMSAlignedNetworksJWTValidator, 'can_cache_replay'),
        (AsymmetricAuthJWTValidator, 'asym_auth_cache_replay'),
        (SmartPermissionTicketJWTValidator, 'smart_permission_ticket_cache_replay'),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_client_assertion_cache_replay_unsuccessful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    jti,
):
    """Test _decode_and_validate_client_assertion fails on second cache hit with same iss/jti combo"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    # Don't modify the original CMS_ALIGNED_NETWORKS_PAYLOAD directly
    test_payload = CMS_ALIGNED_NETWORKS_PAYLOAD.copy()
    test_payload['jti'] = jti
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    result = validator._decode_and_validate_client_assertion('token', 'jwks_uri')
    assert result == test_payload

    # Assert cache has the key we'd expect and that the result is what we'd expect
    cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
    assert cache.get(cache_key) == 'sentinel'

    # Second call with same jti/iss fails
    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_client_assertion('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, header',
    [
        (CMSAlignedNetworksJWTValidator, 'invalid-typ'),
        (AsymmetricAuthJWTValidator, 'invalid-typ'),
        (SmartPermissionTicketJWTValidator, 'invalid-typ'),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_client_assertion_invalid_header(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    header,
):
    """Test _decode_and_validate_client_assertion fails with invalid typ in header"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    # Return invalid headers that aren't 'JWT'
    mock_decode_complete.return_value = {
        'payload': CMS_ALIGNED_NETWORKS_PAYLOAD,
        'header': {'typ': header},
    }

    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_client_assertion('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class',
    [
        (CMSAlignedNetworksJWTValidator),
        (AsymmetricAuthJWTValidator),
        (SmartPermissionTicketJWTValidator),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_client_assertion_expired(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
):
    """Test _decode_and_validate_client_assertion fails with expired token"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    # Make expiration time 6 minutes in the past to simulate an expired token scenario
    # Don't modify the original CMS_ALIGNED_NETWORKS_PAYLOAD directly
    test_payload = (
        CMS_ALIGNED_NETWORKS_PAYLOAD.copy()
        if validator_class == CMSAlignedNetworksJWTValidator
        else CLIENT_ASSERTION_PAYLOAD.copy()
    )
    test_payload['exp'] = datetime.datetime.now(timezone.utc).timestamp() + 360
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_client_assertion('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, signing_with_registered_key, should_raise',
    [
        (CMSAlignedNetworksJWTValidator, True, False),
        (CMSAlignedNetworksJWTValidator, False, True),
        (AsymmetricAuthJWTValidator, True, False),
        (AsymmetricAuthJWTValidator, False, True),
        (SmartPermissionTicketJWTValidator, True, False),
        (SmartPermissionTicketJWTValidator, False, True),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
def test_decode_and_validate_client_assertion_signature_against_registered_key(
    validator_class, signing_with_registered_key, should_raise
):
    """Real signature check: a JWT signed with a key not in the app's JWKS is rejected."""
    registered_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = 'registered-kid'
    registered_public_jwk = RSAAlgorithm.to_jwk(registered_key.public_key(), as_dict=True)
    registered_public_jwk.update({'kid': kid, 'alg': 'RS256', 'use': 'sig'})

    validator = make_validator(validator_class)
    validator.app.client_id = TEST_APP_CLIENT_ID
    payload = {
        **(EXTENSIONS_PAYLOAD if validator_class == CMSAlignedNetworksJWTValidator else {}),
        'iss': TEST_APP_CLIENT_ID,
        'sub': TEST_APP_CLIENT_ID,
        'aud': _start_url_with_http_or_https(settings.HOSTNAME_URL) + reverse('oauth2_provider_v3:token-v3'),
        'jti': f'signature-test-{signing_with_registered_key}-{validator_class.__name__}',
        'exp': datetime.datetime.now(timezone.utc).timestamp() + 60,
    }
    token = jwt.encode(
        payload,
        registered_key if signing_with_registered_key else other_key,
        algorithm='RS256',
        headers={'kid': kid, 'typ': 'JWT'},
    )

    with patch.object(validator_class, '_get_signing_key', return_value=jwt.PyJWK.from_dict(registered_public_jwk)):
        if should_raise:
            with pytest.raises(InvalidRequestError):
                validator._decode_and_validate_client_assertion(token, 'jwks_uri')
        else:
            assert validator._decode_and_validate_client_assertion(token, 'jwks_uri')['iss'] == TEST_APP_CLIENT_ID


@pytest.mark.django_db
@override_switch('client_credentials_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._validate_url_for_id_token_and_environment')
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._validate_time_comparison')
@patch('jwt.decode_complete')
def test_validate_ial_jwt_success(
    mock_decode_complete,
    mock_validate_time_comparison,
    mock_cms_get_signing_key,
    mock_validate_url_for_id_token_and_environment,
):
    """Test _validate_ial_jwt succeeds with basic validation."""
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_validate_time_comparison.return_value = True
    mock_validate_url_for_id_token_and_environment.return_value = True
    with freeze_time() as frozen_time:
        # Don't modify the original VALID_IAL_JWT_PAYLOAD directly
        test_payload = VALID_IAL_JWT_PAYLOAD.copy()
        test_payload['jti'] = 'can_cache_replay'
        mock_decode_complete.return_value = {
            'payload': test_payload,
            'header': {'typ': 'JWT'},
        }

        validator = make_validator(CMSAlignedNetworksJWTValidator)
        result = validator._validate_ial_jwt('token', 'jwks_uri')
        assert result == test_payload

        # Assert cache has the key we'd expect and that the result is what we'd expect
        cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
        assert cache.get(cache_key) == 'sentinel'

        # Advance time by 300 seconds and assert cache no longer has key
        frozen_time.tick(delta=datetime.timedelta(seconds=300))
        assert cache.get(cache_key) is None


@pytest.mark.django_db
@override_switch('client_credentials_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._validate_url_for_id_token_and_environment')
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._validate_time_comparison')
@patch('jwt.decode_complete')
def test_validate_ial_jwt_cache_replay_unsuccessful(
    mock_decode_complete,
    mock_validate_time_comparison,
    mock_cms_get_signing_key,
    mock_validate_url_for_id_token_and_environment,
):
    """Test _validate_ial_jwt fails on second cache hit with same iss/jti combo"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_validate_time_comparison.return_value = True
    mock_validate_url_for_id_token_and_environment.return_value = True
    # Don't modify the original VALID_IAL_JWT_PAYLOAD directly
    test_payload = VALID_IAL_JWT_PAYLOAD.copy()
    test_payload['jti'] = 'can_cache_replay'
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    result = validator._validate_ial_jwt('token', 'jwks_uri')
    assert result == test_payload

    # Assert cache has the key we'd expect and that the result is what we'd expect
    cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
    assert cache.get(cache_key) == 'sentinel'

    # Second call with same jti/iss fails
    with pytest.raises(InvalidRequestError):
        validator._validate_ial_jwt('token', 'jwks_uri')


@pytest.mark.django_db
@override_switch('client_credentials_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_ial_jwt_invalid_header(
    mock_decode_complete,
    mock_cms_get_signing_key,
):
    """Test _validate_ial_jwt fails with invalid typ in header"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    mock_cms_get_signing_key.return_value = MagicMock()
    test_payload = VALID_IAL_JWT_PAYLOAD.copy()
    # Return invalid headers that aren't 'JWT'
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'random_header'},
    }

    with pytest.raises(InvalidRequestError):
        validator._validate_ial_jwt('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'claim, value',
    [
        ('identity_assurance_level', 1),
        ('birthdate', 'cdjcdhbfdf'),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_ial_jwt_invalid_request(
    mock_decode_complete,
    mock_cms_get_signing_key,
    claim,
    value,
):
    """Test _validate_ial_jwt fails with invalid identity assurance level or birthdate"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    mock_cms_get_signing_key.return_value = MagicMock()
    # Don't modify the original VALID_IAL_JWT_PAYLOAD directly
    test_payload = VALID_IAL_JWT_PAYLOAD.copy()
    test_payload[claim] = value
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    with pytest.raises(InvalidRequestError):
        validator._validate_ial_jwt('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'target_env, parameter, expected_result',
    [
        ('prod', CLEAR_HIGHER_ISS, True),
        ('prod', CLEAR_LOWER_ISS, False),
        ('prod', IDME_HIGHER_ISS, True),
        ('prod', IDME_LOWER_ISS, False),
        ('impl', IDME_HIGHER_ISS, False),
        ('impl', IDME_LOWER_ISS, True),
        ('impl', CLEAR_HIGHER_ISS, False),
        ('impl', CLEAR_LOWER_ISS, True),
        ('test', IDME_HIGHER_ISS, False),
        ('test', IDME_LOWER_ISS, True),
        ('test', CLEAR_HIGHER_ISS, False),
        ('test', CLEAR_LOWER_ISS, True),
        ('local', IDME_HIGHER_ISS, False),
        ('local', IDME_LOWER_ISS, True),
        ('local', CLEAR_HIGHER_ISS, False),
        ('local', CLEAR_LOWER_ISS, True),
    ],
)
@override_switch('client_credentials_validation', active=True)
def test_validate_environment_for_id_token(target_env, parameter, expected_result) -> None:
    """Confirm that, given a specific environment and an issuer URL, the
    _validate_url_for_id_token_and_environment will correctly return True or False
    """
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    os.environ['TARGET_ENV'] = target_env
    result = validator._validate_url_for_id_token_and_environment(parameter)
    assert result == expected_result


@pytest.mark.django_db
@pytest.mark.parametrize(
    'payload, expected_output, should_raise',
    [
        # Valid payload with correct extensions should return the id_token without raising an error
        (EXTENSIONS_PAYLOAD, 'alksjdlksajdlskajdskladsksdalkdsakldaskldaskljadsj', False),
        # Invalid payload without extensions should raise an error
        ({}, None, True),
        # Invalid payload with incorrect version should raise an error
        (
            {
                'extensions': {
                    'cms_smart': {
                        'version': 'INVALID',
                        'purpose_of_use': 'PATRQT',
                        'id_token': 'alksjdlksajdlskajdskladsksdalkdsakldaskldaskljadsj',
                    }
                }
            },
            None,
            True,
        ),
        # Invalid payload with incorrect purpose_of_use should raise an error
        (
            {
                'extensions': {
                    'cms_smart': {
                        'version': '1',
                        'purpose_of_use': 'INVALID',
                        'id_token': 'alksjdlksajdlskajdskladsksdalkdsakldaskldaskljadsj',
                    }
                }
            },
            None,
            True,
        ),
    ],
)
@override_switch('client_credentials_validation', active=True)
def test_validate_smart_extension(payload, expected_output, should_raise):
    """Test _validate_smart_extension for correct behavior"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    if should_raise:
        with pytest.raises(InvalidRequestError):
            validator._validate_smart_extension(payload)
    else:
        result = validator._validate_smart_extension(payload)
        assert result == expected_output


@pytest.mark.django_db
@pytest.mark.parametrize(
    'iss, expected_result, should_raise, environment',
    [
        (CLEAR_HIGHER_ISS, settings.CLEAR_HIGHER_JWKS_URL, False, 'prod'),
        (CLEAR_LOWER_ISS, settings.CLEAR_LOWER_JWKS_URL, False, 'local'),
        (CLEAR_LOWER_ISS, settings.CLEAR_LOWER_JWKS_URL, False, 'test'),
        (CLEAR_LOWER_ISS, settings.CLEAR_LOWER_JWKS_URL, False, 'sbx'),
        (IDME_HIGHER_ISS, settings.IDME_HIGHER_JWKS_URL, False, 'prod'),
        (IDME_LOWER_ISS, settings.IDME_LOWER_JWKS_URL, False, 'local'),
        (IDME_LOWER_ISS, settings.IDME_LOWER_JWKS_URL, False, 'test'),
        (IDME_LOWER_ISS, settings.IDME_LOWER_JWKS_URL, False, 'sbx'),
        ('INVALID_ISS', None, True, 'local'),
        ('INVALID_ISS', None, True, 'test'),
        ('INVALID_ISS', None, True, 'sbx'),
        ('INVALID_ISS', None, True, 'prod'),
    ],
)
@override_switch('client_credentials_validation', active=True)
def test_get_csp_jwks_url(iss, expected_result, should_raise, environment, settings):
    """Test _get_csp_jwks_url for correct behavior"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    settings.TARGET_ENV = environment
    token = jwt.encode({'iss': iss}, 'secret', algorithm='HS256')
    if should_raise:
        with pytest.raises(InvalidRequestError):
            validator._get_csp_jwks_url(token)
    else:
        result, csp_issuer = validator._get_csp_jwks_url(token)
        assert result == expected_result
        assert csp_issuer == iss


@pytest.mark.parametrize(
    'payload, mock_normalized_address, json_file_response',
    [
        (
            # Happy path test case for a valid patient payload
            {
                'family_name': 'Smith',
                'given_name': 'John',
                'phone_number': '+15555555555',
                'phone_number_verified': True,
                'email': 'john@example.com',
                'gender': 'MALE',
                'birthdate': '1990-01-01',
                'address': {
                    'street_address': '123 Main St',
                    'locality': 'Baltimore',
                    'region': 'MD',
                    'postal_code': '21201',
                    'country': 'US',
                },
                'ssn_itin_short': '1234',
            },
            '123 Main St, Baltimore, MD, 21201',
            'happy_path_response.json',
        ),
        # Test case for a patient with an unverified phone number
        (
            {
                'family_name': 'Doe',
                'given_name': 'Jane',
                'phone_number': '+15555555555',
                'phone_number_verified': False,
                'email': 'jane@example.com',
            },
            None,
            'phone_unverified_response.json',
        ),
        # Test case for a patient with an SSN that needs slicing
        (
            {
                'family_name': 'Doe',
                'given_name': 'Sam',
                'SSN': '000-11-6789',
            },
            None,
            'slice_ssn_response.json',
        ),
        # Test case for a patient with historical address information
        (
            {
                'family_name': 'Doe',
                'given_name': 'Sam',
                'historical_address': [
                    {
                        'street_address': '456 Old Rd',
                        'locality': 'Boston',
                        'region': 'MA',
                        'postal_code': '02108',
                        'country': 'US',
                    }
                ],
            },
            '456 Old Rd, Boston, MA, 02108',
            'historical_address_response.json',
        ),
    ],
)
@patch('apps.dot_ext.validators.normalize_address')
def test_parse_ial_into_parameter(mock_normalize, payload, mock_normalized_address, json_file_response):
    """Test _parse_into_parameter for correct behavior"""
    validator = make_validator(CMSAlignedNetworksJWTValidator)
    mock_normalize.return_value = mock_normalized_address
    expected_output = load_fhir_json(json_file_response)
    result = validator._parse_ial_into_parameter(payload)
    assert result == expected_output


@pytest.mark.django_db
# Each of the parametrized test cases will run for all combinations
# of validator_class and the key retrieval scenarios
@pytest.mark.parametrize(
    'validator_class',
    [(CMSAlignedNetworksJWTValidator), (AsymmetricAuthJWTValidator), (SmartPermissionTicketJWTValidator)],
)
@pytest.mark.parametrize(
    'mocked_keys, token_kid, token_alg, expected_key',
    [
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm
        (
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'RS256',
            'real-rsa-key',
        ),
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm (switch algorithms)
        (
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'ES384',
            'real-es-key',
        ),
    ],
)
@patch('jwt.get_unverified_header')
@patch('jwt.PyJWKClient')
def test_get_signing_key_successful(
    mock_pyjwk_client,
    mock_get_unverified_header,
    validator_class,
    mocked_keys,
    token_kid,
    token_alg,
    expected_key,
):
    """Test _get_signing_key for successful scenarios"""
    validator = make_validator(validator_class)
    jwks_uri = 'https://example.com/.well-known/jwks.json'
    token = 'dummy_token'
    mock_client_instance = MagicMock()
    mock_client_instance.get_signing_keys.return_value = mocked_keys
    mock_pyjwk_client.return_value = mock_client_instance
    mock_get_unverified_header.return_value = {'kid': token_kid, 'alg': token_alg}
    key = validator._get_signing_key(token, jwks_uri)
    assert key.key == expected_key


@pytest.mark.django_db
# Each of the parametrized test cases will run for all combinations
# of validator_class and the key retrieval scenarios
@pytest.mark.parametrize(
    'validator_class',
    [(CMSAlignedNetworksJWTValidator), (AsymmetricAuthJWTValidator), (SmartPermissionTicketJWTValidator)],
)
@pytest.mark.parametrize(
    'mocked_keys, token_kid, token_alg',
    [
        # Case where the 'kid' in the token does not match any key in the JWKS and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'RS256',
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'ES256',
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS (switches algorithms)
        (
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'RSA256',
        ),
        # Case where both the 'kid' and 'alg' in the token do not match any key in the JWKS and
        # thus should raise an error with 0 matching keys in the JWKS
        (
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'ES256',
        ),
        # Case where there are multiple matches
        (
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
            ],
            'kid-v1',
            'ES384',
        ),
        # Case where there are multiple matches (switch alogrithms)
        (
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
            ],
            'kid-v1',
            'RS256',
        ),
    ],
)
@patch('jwt.get_unverified_header')
@patch('jwt.PyJWKClient')
def test_get_signing_key_failure(
    mock_pyjwk_client,
    mock_get_unverified_header,
    validator_class,
    mocked_keys,
    token_kid,
    token_alg,
):
    """Test _get_signing_key for failure scenarios"""
    validator = make_validator(validator_class)
    jwks_uri = 'https://example.com/.well-known/jwks.json'
    token = 'dummy_token'
    mock_client_instance = MagicMock()
    mock_client_instance.get_signing_keys.return_value = mocked_keys
    mock_pyjwk_client.return_value = mock_client_instance
    mock_get_unverified_header.return_value = {'kid': token_kid, 'alg': token_alg}
    with pytest.raises(InvalidRequestError):
        validator._get_signing_key(token, jwks_uri)


@pytest.mark.django_db
@pytest.mark.parametrize('validator_class, allowed_auth_type', VALID_VALIDATOR_AND_AUTH_TYPE_PAIRS)
def test_check_if_call_is_allowed_success(validator_class, allowed_auth_type):
    """Test that a call with a valid version and allowed auth type passes."""
    version = Versions.V3
    validator = make_validator(validator_class)
    # Override sample application/request values for testing
    validator.app.allowed_auth_type = allowed_auth_type
    result = validator.check_if_call_is_allowed(version)
    assert result is None


@pytest.mark.django_db
@pytest.mark.parametrize('version', [1, 2])
@pytest.mark.parametrize('validator_class, allowed_auth_type', VALID_VALIDATOR_AND_AUTH_TYPE_PAIRS)
def test_check_if_call_is_allowed_invalid_version(validator_class, allowed_auth_type, version):
    """Test that a call with an invalid version returns a BAD_REQUEST response."""
    validator = make_validator(validator_class)
    validator.app.allowed_auth_type = allowed_auth_type
    expected_message = (
        f'A {validator.call_type} token call was made for version: {version}. '
        f'You must use version 3 for {validator.call_type} calls.'
    )
    result = validator.check_if_call_is_allowed(version)
    assert isinstance(result, JsonResponse)
    assert result.status_code == HTTPStatus.BAD_REQUEST
    response_data = json.loads(result.content.decode('utf-8'))
    assert expected_message in response_data['message']


@pytest.mark.django_db
@pytest.mark.parametrize('validator_class, allowed_auth_type', INVALID_VALIDATOR_AND_AUTH_TYPE_PAIRS)
def test_check_if_call_is_allowed_forbidden_auth_type(validator_class, allowed_auth_type):
    """Test that a call with a forbidden auth type returns a FORBIDDEN response."""
    version = Versions.V3
    validator = make_validator(validator_class)
    validator.app.allowed_auth_type = allowed_auth_type
    expected_message = 'This application, new_app, does not yet have access to this authorization method.'
    result = validator.check_if_call_is_allowed(version)
    assert isinstance(result, JsonResponse)
    assert result.status_code == HTTPStatus.FORBIDDEN
    response_data = json.loads(result.content.decode('utf-8'))
    assert expected_message in response_data['message']


@pytest.mark.parametrize('validator_class', VALID_POST_DATA.keys())
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_success(validator_class):
    """Test that validate_request_params passes with valid POST data."""
    validator = make_validator(validator_class)
    validator.request.POST = VALID_POST_DATA[validator_class].copy()
    assert validator.validate_request_params() is None


@pytest.mark.parametrize(
    'validator_class, omit_keys, expected_message',
    [
        (
            CMSAlignedNetworksTokenRequestValidator,
            ['client_assertion_type', 'client_assertion'],
            'Missing Required Parameter(s): client_assertion_type, client_assertion',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            ['client_assertion_type', 'client_assertion'],
            'Missing Required Parameter(s): client_assertion_type, client_assertion',
        ),
        (
            SmartPermissionTicketTokenRequestValidator,
            ['subject_token', 'subject_token_type'],
            'Missing Required Parameter(s): subject_token, subject_token_type',
        ),
    ],
)
def test_validate_request_params_missing_fields(validator_class, omit_keys, expected_message):
    """Test that validate_request_params returns a BAD_REQUEST response when required fields are missing."""
    validator = make_validator(validator_class)
    post_data = VALID_POST_DATA[validator_class].copy()
    for key in omit_keys:
        post_data.pop(key)
    validator.request.POST = post_data

    result = validator.validate_request_params()

    assert isinstance(result, JsonResponse)
    assert result.status_code == HTTPStatus.BAD_REQUEST
    response_data = json.loads(result.content.decode('utf-8'))
    assert expected_message in response_data['message']


@pytest.mark.parametrize(
    'validator_class, overrides, expected_message',
    [
        # Wrong client_assertion_type across all 3 validators
        (
            CMSAlignedNetworksTokenRequestValidator,
            {'client_assertion_type': 'invalid-urn-type'},
            'client_assertion_type was wrong',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {'client_assertion_type': 'random_client_assertion_type'},
            'client_assertion_type was wrong',
        ),
        (
            SmartPermissionTicketTokenRequestValidator,
            {'client_assertion_type': 'wrong-value'},
            'client_assertion_type was wrong',
        ),
        # Client mistakenly passes client_secret across all 3 validators
        (
            CMSAlignedNetworksTokenRequestValidator,
            {'client_secret': 'super_secret_string'},
            'client_secret should not be included in client_credentials call',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {'client_secret': 'super_secret_string'},
            'client_secret should not be included in asymmetric_auth call',
        ),
        (
            SmartPermissionTicketTokenRequestValidator,
            {'client_secret': 'super_secret_string'},
            'client_secret should not be included in smart_permission_ticket call',
        ),
        # Wrong subject_token_type for SmartPermissionTicket
        (
            SmartPermissionTicketTokenRequestValidator,
            {'subject_token_type': 'invalid_subject_token_type'},
            'subject_token_type was wrong',
        ),
    ],
)
def test_validate_request_params_raises_error(validator_class, overrides, expected_message):
    validator = make_validator(validator_class)
    validator.request.POST = {**VALID_POST_DATA[validator_class], **overrides}

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()

    assert expected_message in str(exc_info.value)


REVOCATION_URL = 'https://trusted-issuer.org/.well-known/status/patient-access'


def make_status_list_response(bitstring: bytes, urlsafe: bool = True) -> MagicMock:
    """Builds a mock requests response serving a bitstring status list document."""
    encoder = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    bits = encoder(gzip.compress(bitstring)).decode().rstrip('=')
    response = MagicMock()
    response.__enter__.return_value = response
    response.raw.read.return_value = json.dumps({'kid': 'issuer-signing-key-id', 'bits': bits}).encode()
    return response


def make_ticket_validator(revocation, continuation=None) -> SmartPermissionTicketTokenRequestValidator:
    validator = make_validator(SmartPermissionTicketTokenRequestValidator)
    claims = copy.deepcopy(TICKET_BASE_CLAIMS)
    if revocation is not None:
        claims['revocation'] = revocation
    if continuation is not None:
        claims['continuation'] = continuation
    validator.request.POST = {
        **VALID_POST_DATA[SmartPermissionTicketTokenRequestValidator],
        'subject_token': encode_ticket(claims),
    }
    return validator


# Index 0 is the most significant bit of byte 0; 0b00100000 sets index 2, 0b00000001 sets index 15
REVOCATION_BITSTRING = bytes([0b00100000, 0b00000001])


@pytest.mark.parametrize(
    'index, urlsafe, expected_revoked',
    [
        (2, True, True),
        (15, False, True),
        (0, True, False),
        (3, True, False),
        (14, False, False),
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_revocation_status(mock_get, index, urlsafe, expected_revoked):
    mock_get.return_value = make_status_list_response(REVOCATION_BITSTRING, urlsafe=urlsafe)
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': index})

    if expected_revoked:
        with pytest.raises(InvalidRequestError) as exc_info:
            validator.validate_request_params()
        assert TICKET_REVOKED_ERROR in str(exc_info.value)
        assert validator.revocation_url is None
        assert validator.revocation_index is None
    else:
        assert validator.validate_request_params() is None
        assert validator.revocation_url == REVOCATION_URL
        assert validator.revocation_index == index

    assert mock_get.call_args.args[0] == REVOCATION_URL
    assert mock_get.call_args.kwargs['allow_redirects'] is False


@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_without_revocation_skips_check(mock_get):
    validator = make_ticket_validator(None)
    assert validator.validate_request_params() is None
    assert validator.revocation_url is None
    mock_get.assert_not_called()


@pytest.mark.parametrize(
    'revocation',
    [
        'not-an-object',
        {'url': 'http://trusted-issuer.org/status', 'index': 1},
        {'url': REVOCATION_URL},
        {'url': REVOCATION_URL, 'index': -1},
        {'url': REVOCATION_URL, 'index': '1'},
        {'url': REVOCATION_URL, 'index': True},
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_invalid_revocation_claim(mock_get, revocation):
    with pytest.raises(InvalidRequestError) as exc_info:
        make_ticket_validator(revocation).validate_request_params()
    assert 'revocation claim is invalid' in str(exc_info.value)
    mock_get.assert_not_called()


@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_malformed_subject_token():
    validator = make_validator(SmartPermissionTicketTokenRequestValidator)
    validator.request.POST = {
        **VALID_POST_DATA[SmartPermissionTicketTokenRequestValidator],
        'subject_token': 'not.a.jwt',
    }
    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_VERIFICATION_FAILED_ERROR in str(exc_info.value)


def _status_list_with_raw_content(content: bytes) -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value = response
    response.raw.read.return_value = content
    return response


def _status_list_with_body_read_error() -> MagicMock:
    response = MagicMock()
    response.__enter__.return_value = response
    response.raw.read.side_effect = urllib3.exceptions.ProtocolError('connection reset mid-body')
    return response


@pytest.mark.parametrize(
    'side_effect, return_value',
    [
        (requests.ConnectionError('boom'), None),
        (requests.HTTPError('404'), None),
        (None, _status_list_with_body_read_error()),
        (None, _status_list_with_raw_content(b'not json')),
        (None, _status_list_with_raw_content(json.dumps({'kid': 'k'}).encode())),
        (None, _status_list_with_raw_content(json.dumps({'bits': 'not-gzip'}).encode())),
        (None, _status_list_with_raw_content(b'x' * (TICKET_REVOCATION_MAX_RESPONSE_BYTES + 1))),
        # Index 16 is just past the end of the 2 byte bitstring
        (None, make_status_list_response(REVOCATION_BITSTRING)),
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_revocation_check_fails_closed(mock_get, side_effect, return_value):
    mock_get.side_effect = side_effect
    mock_get.return_value = return_value
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 16})

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_REVOCATION_CHECK_FAILED_ERROR in str(exc_info.value)


@patch('apps.dot_ext.validators.TICKET_REVOCATION_MAX_BITSTRING_BYTES', 4)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_revocation_bitstring_too_large(mock_get):
    mock_get.return_value = make_status_list_response(bytes(64))
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 0})

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_REVOCATION_CHECK_FAILED_ERROR in str(exc_info.value)


FUTURE_REFRESH_UNTIL = int(datetime.datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp())
PAST_REFRESH_UNTIL = int(datetime.datetime(2000, 1, 1, tzinfo=timezone.utc).timestamp())


@pytest.mark.parametrize(
    'continuation, expected_issue_refresh_token, expected_refresh_until',
    [
        # No continuation claim: no refresh token
        (None, False, None),
        # continuation.refresh_until absent: no refresh token
        ({}, False, None),
        # refresh_until null means indefinite continuation
        ({'refresh_until': None}, True, None),
        (
            {'refresh_until': FUTURE_REFRESH_UNTIL},
            True,
            datetime.datetime(2099, 1, 1, tzinfo=timezone.utc),
        ),
        # Continuation that has already ended does not yield a refresh token
        ({'refresh_until': PAST_REFRESH_UNTIL}, False, None),
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_continuation(
    mock_get, continuation, expected_issue_refresh_token, expected_refresh_until
):
    mock_get.return_value = make_status_list_response(REVOCATION_BITSTRING)
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 0}, continuation)

    assert validator.validate_request_params() is None
    assert validator.issue_refresh_token is expected_issue_refresh_token
    assert validator.refresh_until == expected_refresh_until


@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_continuation_requires_revocation(mock_get):
    validator = make_ticket_validator(None, {'refresh_until': FUTURE_REFRESH_UNTIL})

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_CONTINUATION_WITHOUT_REVOCATION_ERROR in str(exc_info.value)
    assert validator.issue_refresh_token is False
    mock_get.assert_not_called()


@pytest.mark.parametrize(
    'continuation',
    [
        'not-an-object',
        {'refresh_until': 'tomorrow'},
        {'refresh_until': True},
        {'refresh_until': -1},
        {'refresh_until': 10**20},
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_invalid_continuation_claim(mock_get, continuation):
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 0}, continuation)

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_CONTINUATION_INVALID_ERROR in str(exc_info.value)
    assert validator.issue_refresh_token is False
    mock_get.assert_not_called()


@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_revoked_ticket_with_continuation_rejected(mock_get):
    mock_get.return_value = make_status_list_response(REVOCATION_BITSTRING)
    # Index 2 is revoked in REVOCATION_BITSTRING
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 2}, {'refresh_until': None})

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_REVOKED_ERROR in str(exc_info.value)


def make_signed_ticket_validator(
    claims: dict, signing_key=TICKET_RSA_KEY
) -> SmartPermissionTicketTokenRequestValidator:
    validator = make_validator(SmartPermissionTicketTokenRequestValidator)
    validator.request.POST = {
        **VALID_POST_DATA[SmartPermissionTicketTokenRequestValidator],
        'subject_token': encode_ticket(claims, signing_key),
    }
    return validator


def test_validate_request_params_verifies_ticket_signature(verified_tickets):
    validator = make_signed_ticket_validator(TICKET_BASE_CLAIMS)

    assert validator.validate_request_params() is None
    assert verified_tickets.call_args.args[1] == TICKET_JWKS_URI


@pytest.mark.parametrize(
    'claims, signing_key',
    [
        # Signed with a key other than the one published at the application's jwks_uri
        (TICKET_BASE_CLAIMS, rsa.generate_private_key(public_exponent=65537, key_size=2048)),
        # Expired ticket
        ({**TICKET_BASE_CLAIMS, 'exp': 1770000000, 'iat': 1769996400}, TICKET_RSA_KEY),
        # Missing a required claim (jti)
        ({**TICKET_BASE_CLAIMS, 'jti': None}, TICKET_RSA_KEY),
    ],
)
@patch('apps.dot_ext.validators.requests.get')
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_rejects_unverified_ticket(mock_get, claims, signing_key):
    validator = make_signed_ticket_validator({**claims, 'revocation': {'url': REVOCATION_URL, 'index': 0}}, signing_key)

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_VERIFICATION_FAILED_ERROR in str(exc_info.value)
    # The status list is never fetched for an unverified ticket
    mock_get.assert_not_called()


@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_requires_app_jwks_uri():
    validator = make_signed_ticket_validator(TICKET_BASE_CLAIMS)
    validator.app.jwks_uri = None

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_VERIFICATION_FAILED_ERROR in str(exc_info.value)


@patch('apps.dot_ext.validators.requests.get')
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@pytest.mark.django_db
def test_validate_request_params_rejects_ticket_when_verification_disabled(mock_get_signing_key, mock_get):
    """Fails closed: with smart_permission_ticket_validation off, even a correctly signed ticket is rejected
    without fetching the signing key or the status list."""
    mock_get_signing_key.return_value = TICKET_RSA_KEY.public_key()
    validator = make_ticket_validator({'url': REVOCATION_URL, 'index': 0}, {'refresh_until': None})

    with pytest.raises(InvalidRequestError) as exc_info:
        validator.validate_request_params()
    assert TICKET_VERIFICATION_FAILED_ERROR in str(exc_info.value)
    assert validator.issue_refresh_token is False
    mock_get_signing_key.assert_not_called()
    mock_get.assert_not_called()


@pytest.mark.parametrize(
    'smart_scopes, requested_scope, permitted',
    [
        (['patient/*.rs'], 'patient/ExplanationOfBenefit.rs', True),
        (['patient/*.rs'], 'patient/Coverage.r patient/Patient.s', True),
        (['patient/ExplanationOfBenefit.rs'], 'patient/ExplanationOfBenefit.r', True),
        (['patient/ExplanationOfBenefit.rs'], 'patient/Coverage.rs', False),
        (['patient/*.r'], 'patient/ExplanationOfBenefit.rs', False),
        (['user/*.rs'], 'patient/ExplanationOfBenefit.rs', False),
        (['patient/*.rs'], 'patient/ExplanationOfBenefit.rs openid', False),
        ('patient/*.rs', 'patient/ExplanationOfBenefit.rs', False),
        (None, 'patient/ExplanationOfBenefit.rs', False),
    ],
)
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_smart_scopes(smart_scopes, requested_scope, permitted):
    claims = copy.deepcopy(TICKET_BASE_CLAIMS)
    claims['smart_scopes'] = smart_scopes
    validator = make_validator(SmartPermissionTicketTokenRequestValidator)
    validator.request.POST = {
        **VALID_POST_DATA[SmartPermissionTicketTokenRequestValidator],
        'scope': requested_scope,
        'subject_token': encode_ticket(claims),
    }

    if permitted:
        assert validator.validate_request_params() is None
    else:
        with pytest.raises(InvalidRequestError) as exc_info:
            validator.validate_request_params()
        assert TICKET_SCOPE_NOT_PERMITTED_ERROR in str(exc_info.value)


@pytest.mark.parametrize(
    'identifiers, expected_mbi',
    [
        ([{'system': CC_SYSTEM_MEDICARE_NUMBER, 'value': '1SA0A00AA00'}], '1SA0A00AA00'),
        (
            [{'system': 'urn:other', 'value': 'x'}, {'system': CC_SYSTEM_MEDICARE_NUMBER, 'value': '1SA0A00AA00'}],
            '1SA0A00AA00',
        ),
        ([{'system': 'urn:other', 'value': '1SA0A00AA00'}], None),
        ([{'system': CC_SYSTEM_MEDICARE_NUMBER, 'value': 'not-an-mbi'}], None),
        ([{'system': CC_SYSTEM_MEDICARE_NUMBER, 'value': 12345678901}], None),
        (None, None),
    ],
)
@pytest.mark.usefixtures('verified_tickets')
def test_validate_request_params_ticket_patient_mbi(identifiers, expected_mbi):
    claims = copy.deepcopy(TICKET_BASE_CLAIMS)
    claims['subject']['patient']['identifier'] = identifiers
    validator = make_validator(SmartPermissionTicketTokenRequestValidator)
    validator.request.POST = {
        **VALID_POST_DATA[SmartPermissionTicketTokenRequestValidator],
        'subject_token': encode_ticket(claims),
    }

    if expected_mbi:
        assert validator.validate_request_params() is None
        assert validator.patient_mbi == expected_mbi
    else:
        with pytest.raises(InvalidRequestError) as exc_info:
            validator.validate_request_params()
        assert TICKET_PATIENT_MBI_MISSING_ERROR in str(exc_info.value)
