import datetime
import json
import os
import uuid
from datetime import timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.test import TestCase
from django.urls import reverse
from freezegun import freeze_time
from jwt.algorithms import RSAAlgorithm
from jwt.exceptions import InvalidKeyError
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError
from waffle.testutils import override_switch

from apps.constants import (
    CLIENT_CREDENTIALS,
    TEST_APP_CLIENT_ID,
    TOKEN_EXCHANGE,
)
from apps.dot_ext.constants import (
    ALIGNED_NETWORKS_AUD,
    ASYMMETRIC_AUTH_REQUIRED_PARAMS,
    AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
    AUTH_CODE_AND_TOKEN_EXCHANGE_TYPE,
    AUTH_CODE_TYPE,
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    CLIENT_ASSERTION_REQUIRED_CLAIM_FIELDS,
    CLIENT_ASSERTION_TYPE_VALUE,
    CLIENT_CREDENTIALS_REQUIRED_CLAIM_FIELDS,
    CLIENT_CREDENTIALS_TYPE,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
    JWK_TEST_CASE,
    JWT_REQUIRED_PARAMS,
    RESOURCE_SERVER_AUD_TYPE,
    SMART_PERMISSION_TICKET_REQUIRED_PARAMS,
    SUBJECT_TOKEN_TICKET_TYPE,
    SUBJECT_TOKEN_TYPE_VALUE,
    TOKEN_EXCHANGE_REQUIRED_CLAIM_FIELDS,
    TOKEN_EXCHANGE_TYPE,
    TRUST_FRAMEWORK_AUD_TYPE,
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
        'subject_token': 'valid.jwt.string',
        'subject_token_type': SUBJECT_TOKEN_TYPE_VALUE,
    },
}

GRANT_TYPE_MAP = {
    AsymmetricAuthJWTValidator: 'authorization_code',
    AsymmetricAuthTokenRequestValidator: 'authorization_code',
    CMSAlignedNetworksJWTValidator: 'client_credentials',
    CMSAlignedNetworksTokenRequestValidator: 'client_credentials',
    SmartPermissionTicketJWTValidator: TOKEN_EXCHANGE,
    SmartPermissionTicketTokenRequestValidator: TOKEN_EXCHANGE,
}


def build_subject_token_jwt(private_key, header_overrides=None, payload_overrides=None, remove_claims=None):
    """Build a subject token JWT with optional header and payload overrides, and claims removal.

    Args:
        private_key (str): The private key to sign the JWT.
        header_overrides (dict, optional): Header fields to override.
        payload_overrides (dict, optional): Payload fields to override.
        remove_claims (list, optional): List of claims to remove from the payload.

    Returns:
        str: The encoded JWT.
    """
    headers = {'typ': 'JWT', 'alg': 'RS384', 'kid': 'local-jwks-rs384'}
    if header_overrides:
        headers.update(header_overrides)

    payload = {
        'iss': TEST_APP_CLIENT_ID,
        'sub': TEST_APP_CLIENT_ID,
        'aud': ALIGNED_NETWORKS_AUD,
        'aud_type': TRUST_FRAMEWORK_AUD_TYPE,
        'exp': datetime.datetime.now(timezone.utc).timestamp() + 240,
        'iat': datetime.datetime.now(timezone.utc).timestamp(),
        'jti': str(uuid.uuid4()),
        'ticket_type': SUBJECT_TOKEN_TICKET_TYPE,
        'subject': {'patient': 'patient-123'},
        'subject_identity_evidence': [
            {'source': 'embedded', 'token_type': 'id_token', 'jwt': 'eyJhbGciOiJSUzI1NiIsImtpZCI6ImNzcC1rZXktMSJd...'}
        ],
        'presenter_binding': {'method': 'jkt', 'jkt': 'valid-thumbprint-123'},
        'smart_scopes': ['patient/ExplanationOfBenefit.rs'],
    }
    if payload_overrides:
        payload.update(payload_overrides)
    if remove_claims:
        for claim in remove_claims:
            payload.pop(claim, None)

    return jwt.encode(payload, private_key, algorithm='RS384', headers=headers)


def build_client_assertion_jwt(
    private_key, header_overrides=None, payload_overrides=None, remove_claims=None, validator_class=None
):
    """Build a client assertion JWT with optional header and payload overrides, claims removal, and validator-specific extensions.

    Args:
        private_key (str): The private key to sign the JWT.
        header_overrides (dict, optional): Header fields to override.
        payload_overrides (dict, optional): Payload fields to override.
        remove_claims (list, optional): List of claims to remove from the payload.
        validator_class (type, optional): The validator class to determine if extensions should be included.

    Returns:
        str: The encoded JWT.
    """
    headers = {'typ': 'JWT', 'alg': 'RS384', 'kid': 'local-jwks-rs384'}
    if header_overrides:
        headers.update(header_overrides)

    payload = {
        **(EXTENSIONS_PAYLOAD if validator_class == CMSAlignedNetworksJWTValidator else {}),
        'iss': TEST_APP_CLIENT_ID,
        'sub': TEST_APP_CLIENT_ID,
        'aud': _start_url_with_http_or_https(settings.HOSTNAME_URL) + reverse('oauth2_provider_v3:token-v3'),
        'exp': datetime.datetime.now(timezone.utc).timestamp() + 240,
        'iat': datetime.datetime.now(timezone.utc).timestamp(),
        'jti': str(uuid.uuid4()),
    }
    if payload_overrides:
        payload.update(payload_overrides)
    if remove_claims:
        for claim in remove_claims:
            payload.pop(claim, None)

    return jwt.encode(payload, private_key, algorithm='RS384', headers=headers)


def make_validator(validator_class):
    """
    Helper function for tests to help make a validator instance with default data.

    Args:
        validator_class (type): The validator class to instantiate.

    Returns:
        object: An instance of the specified validator class with default data.
    """
    defaults = {
        'app': SimpleNamespace(
            id=1,
            name='new_app',
            client_id=TEST_APP_CLIENT_ID,
            allowed_auth_type=AUTH_CODE_TYPE,
        ),
        'request': SimpleNamespace(path='v3/o/token'),
        'grant_type': GRANT_TYPE_MAP.get(validator_class, TOKEN_EXCHANGE),
    }
    # Add subject token and scope for SmartPermissionTicketJWTValidator
    if validator_class is SmartPermissionTicketJWTValidator:
        defaults.update(
            {
                'subject_token': 'token',
                'scope': 'patient/ExplanationOfBenefit.rs patient/Patient.rs',
            }
        )

    return validator_class(**defaults)


def create_mock_pyjwk(kid: str, kty: str, fake_key: str) -> MagicMock:
    """Helper factory to create mock objects that mirror jwks_client.get_signing_keys() return."""
    mock_jwk_obj = MagicMock()
    mock_jwk_obj.key_id = kid
    mock_jwk_obj.key_type = kty
    mock_jwk_obj.key = fake_key
    return mock_jwk_obj


def rsa_keys():
    """Generate a new RSA private key and its corresponding public key in PEM format.

    Returns:
        tuple: A tuple containing the private key object and the public key PEM bytes.
    """
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_key, public_pem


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
        (SmartPermissionTicketJWTValidator, TOKEN_EXCHANGE_REQUIRED_CLAIM_FIELDS),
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
    'validator_class',
    [(CMSAlignedNetworksJWTValidator), (AsymmetricAuthJWTValidator), (SmartPermissionTicketJWTValidator)],
)
@pytest.mark.parametrize(
    'header_overrides, payload_overrides, remove_claims, expected_error_msg',
    [
        # Wrong issuer failure case
        (
            {},
            {'iss': 'wrong-issuer'},
            [],
            'client_assertion JWT decode failed: Invalid issuer',
        ),
        # Wrong subject failure case
        (
            {},
            {'sub': 'wrong-subject'},
            [],
            'client_assertion JWT decode failed: Invalid subject',
        ),
        # Wrong audience failure case
        (
            {},
            {'aud': 'wrong-audience'},
            [],
            "client_assertion JWT decode failed: Audience doesn't match",
        ),
        # Missing jti claim in the payload
        (
            {},
            {},
            ['jti'],
            'client_assertion JWT decode failed: Token is missing the "jti" claim',
        ),
        # Missing iss claim in the payload
        (
            {},
            {},
            ['iss'],
            'client_assertion JWT decode failed: Token is missing the "iss" claim',
        ),
        # Missing sub claim in the payload
        (
            {},
            {},
            ['sub'],
            'client_assertion JWT decode failed: Token is missing the "sub" claim',
        ),
        # Missing aud claim in the payload
        (
            {},
            {},
            ['aud'],
            'client_assertion JWT decode failed: Token is missing the "aud" claim',
        ),
        # Missing exp claim in the payload
        (
            {},
            {},
            ['exp'],
            'client_assertion JWT decode failed: Token is missing the "exp" claim',
        ),
        # Incorrect typ claim in the header
        (
            {'typ': 'at+jwt'},
            {},
            [],
            'Malformed JWT',
        ),
        # Exp claim is longer than 5 minutes away
        (
            {},
            {'exp': datetime.datetime.now(timezone.utc).timestamp() + 600},
            [],
            'JWT exp is longer than 5 minutes away',
        ),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
def test_decode_and_validate_client_assertion_failures(
    mock_asymmetric_auth_get_signing_key,
    mock_cms_aligned_networks_get_signing_key,
    mock_smart_permission_ticket_get_signing_key,
    validator_class,
    header_overrides,
    payload_overrides,
    remove_claims,
    expected_error_msg,
):
    """Test various failure scenarios for decoding and validating the client assertion."""
    private_key, public_key_pem = rsa_keys()
    validator = make_validator(validator_class)
    token = build_client_assertion_jwt(private_key, header_overrides, payload_overrides, remove_claims, validator_class)

    mock_smart_permission_ticket_get_signing_key.return_value = public_key_pem
    mock_cms_aligned_networks_get_signing_key.return_value = public_key_pem
    mock_asymmetric_auth_get_signing_key.return_value = public_key_pem

    with patch.object(validator, '_log_failure', wraps=validator._log_failure) as spy_log:
        with pytest.raises(InvalidRequestError):
            validator._decode_and_validate_client_assertion(token, 'https://example.com')

    spy_log.assert_called_once()
    logged_arg = spy_log.call_args.kwargs['error_message']

    assert expected_error_msg in logged_arg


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
def test_validate_and_decode_client_assertion_cache_successful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
):
    """Test correct cache behavior for decoding and validating client assertion"""
    validator = make_validator(validator_class)
    private_key, public_key_pem = rsa_keys()
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    with freeze_time() as frozen_time:
        token = build_client_assertion_jwt(private_key)
        test_payload = jwt.decode(token, options={'verify_signature': False})

        mock_decode_complete.return_value = {
            'payload': test_payload,
            'header': {'typ': 'JWT'},
        }

        # Don't need the signing key here
        result_payload, _ = validator._decode_and_validate_client_assertion('token', 'jwks_uri')
        assert result_payload == test_payload

        # Assert cache has the key we'd expect and that the result is what we'd expect
        cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
        assert cache.get(cache_key) == 'sentinel'

        # Advance time by 300 seconds and assert cache no longer has key
        frozen_time.tick(delta=datetime.timedelta(seconds=300))
        assert cache.get(cache_key) is None


@pytest.mark.django_db
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_and_decode_subject_token_cache_successful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
):
    """Test correct cache behavior for decoding and validating client assertion"""
    validator = make_validator(SmartPermissionTicketJWTValidator)
    private_key, public_key_pem = rsa_keys()
    validator.thumbprint = 'valid-thumbprint-123'
    validator.scopes = {'patient/ExplanationOfBenefit.rs'}
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    with freeze_time() as frozen_time:
        token = build_subject_token_jwt(private_key)
        test_payload = jwt.decode(token, options={'verify_signature': False})

        mock_decode_complete.return_value = {
            'payload': test_payload,
            'header': {'typ': 'JWT'},
        }

        # Don't need the signing key here
        result_payload = validator._decode_and_validate_subject_token('token', 'jwks_uri')
        assert result_payload == test_payload

        # Assert cache has the key we'd expect and that the result is what we'd expect
        cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
        assert cache.get(cache_key) == 'sentinel'

        # Advance time by 300 seconds and assert cache no longer has key
        frozen_time.tick(delta=datetime.timedelta(seconds=300))
        assert cache.get(cache_key) is None


@pytest.mark.django_db
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_and_decode_subject_token_cache_unsuccessful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
):
    """Test correct cache behavior for decoding and validating client assertion"""
    validator = make_validator(SmartPermissionTicketJWTValidator)
    private_key, public_key_pem = rsa_keys()
    validator.thumbprint = 'valid-thumbprint-123'
    validator.scopes = {'patient/ExplanationOfBenefit.rs'}
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    token = build_subject_token_jwt(private_key)
    test_payload = jwt.decode(token, options={'verify_signature': False})

    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    result_payload = validator._decode_and_validate_subject_token('token', 'jwks_uri')
    assert result_payload == test_payload

    # Assert cache has the key we'd expect and that the result is what we'd expect
    cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
    assert cache.get(cache_key) == 'sentinel'

    # Second call with same jti/iss fails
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
def test_decode_and_validate_client_assertion_cache_replay_unsuccessful(
    mock_decode_complete,
    mock_smart_permission_ticket_get_signing_key,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
):
    """Test _decode_and_validate_client_assertion fails on second cache hit with same iss/jti combo"""
    validator = make_validator(validator_class)
    private_key, _ = rsa_keys()
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    token = build_client_assertion_jwt(private_key)
    test_payload = jwt.decode(token, options={'verify_signature': False})
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }
    # Don't need the signing key for this test, only the payload
    result_payload, _ = validator._decode_and_validate_client_assertion('token', 'jwks_uri')
    assert result_payload == test_payload

    # Assert cache has the key we'd expect and that the result is what we'd expect
    cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
    assert cache.get(cache_key) == 'sentinel'

    # Second call with same jti/iss fails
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
        'iat': datetime.datetime.now(timezone.utc).timestamp(),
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
            payload, _ = validator._decode_and_validate_client_assertion(token, 'jwks_uri')
            assert payload['iss'] == TEST_APP_CLIENT_ID


@pytest.mark.django_db
@pytest.mark.parametrize(
    'header_overrides, payload_overrides, remove_claims, expected_error_msg',
    [
        # Wrong issuer failure case
        (
            {},
            {'iss': 'wrong-issuer'},
            [],
            'subject_token JWT decode failed: Invalid issuer',
        ),
        # Wrong subject failure case
        (
            {},
            {'sub': 'wrong-subject'},
            [],
            'subject_token JWT decode failed: Invalid subject',
        ),
        # Wrong audience failure case
        (
            {},
            {'aud': 'wrong-audience'},
            [],
            "subject_token JWT decode failed: Audience doesn't match",
        ),
        # Missing jti claim in the payload
        (
            {},
            {},
            ['jti'],
            'subject_token JWT decode failed: Token is missing the "jti" claim',
        ),
        # Missing iss claim in the payload
        (
            {},
            {},
            ['iss'],
            'subject_token JWT decode failed: Token is missing the "iss" claim',
        ),
        # Missing sub claim in the payload
        (
            {},
            {},
            ['sub'],
            'subject_token JWT decode failed: Token is missing the "sub" claim',
        ),
        # Missing iat claim in the payload
        (
            {},
            {},
            ['iat'],
            'subject_token JWT decode failed: Token is missing the "iat" claim',
        ),
        # Missing aud claim in the payload
        (
            {},
            {},
            ['aud'],
            'subject_token JWT decode failed: Token is missing the "aud" claim',
        ),
        # Missing exp claim in the payload
        (
            {},
            {},
            ['exp'],
            'subject_token JWT decode failed: Token is missing the "exp" claim',
        ),
        # Missing aud_type claim in the payload
        (
            {},
            {},
            ['aud_type'],
            'subject_token JWT decode failed: Token is missing the "aud_type" claim',
        ),
        # Missing ticket_type claim in the payload
        (
            {},
            {},
            ['ticket_type'],
            'subject_token JWT decode failed: Token is missing the "ticket_type" claim',
        ),
        # Missing subject patient claim in the payload
        (
            {},
            {},
            ['subject'],
            'subject_token JWT decode failed: Token is missing the "subject" claim',
        ),
        # Missing subject_identity_evidence claim in the payload
        (
            {},
            {},
            ['subject_identity_evidence'],
            'subject_token JWT decode failed: Token is missing the "subject_identity_evidence" claim',
        ),
        # Missing presenter_binding claim in the payload
        (
            {},
            {},
            ['presenter_binding'],
            'subject_token JWT decode failed: Token is missing the "presenter_binding" claim',
        ),
        # Missing smart_scopes claim in the payload
        (
            {},
            {},
            ['smart_scopes'],
            'subject_token JWT decode failed: Token is missing the "smart_scopes" claim',
        ),
        # Incorrect typ claim in the header
        (
            {'typ': 'at+jwt'},
            {},
            [],
            'Malformed JWT',
        ),
        # Exp claim is longer than 5 minutes away
        (
            {},
            {'exp': datetime.datetime.now(timezone.utc).timestamp() + 600},
            [],
            'JWT exp is longer than 5 minutes away',
        ),
        # Aligned networks audience with incorrect aud_type
        (
            {},
            {'aud': ALIGNED_NETWORKS_AUD, 'aud_type': RESOURCE_SERVER_AUD_TYPE},
            [],
            'JWT aud_type is not accepted by SMART Permission Tickets',
        ),
        # Token endpoint audience with incorrect aud_type
        (
            {},
            {'aud': 'http://localhost:8000/v3/o/token', 'aud_type': TRUST_FRAMEWORK_AUD_TYPE},
            [],
            'JWT aud_type is not accepted by SMART Permission Tickets',
        ),
        # Incorrect ticket_type claim in the payload
        (
            {},
            {'ticket_type': 'wrong_ticket_type'},
            [],
            'JWT ticket_type is not correct',
        ),
        # Malformed subject claim in the payload
        (
            {},
            {'subject': {'practitioner': 'doc-1'}},
            [],
            'JWT subject is malformed',
        ),
        # Malformed presenter_binding claim in the payload (incorrect method)
        (
            {},
            {'presenter_binding': {'method': 'x5t', 'jkt': 'valid-thumbprint-123'}},
            [],
            'JWT presenter_binding is malformed',
        ),
        # Malformed presenter_binding claim in the payload (empty jkt)
        (
            {},
            {'presenter_binding': {'method': 'jkt', 'jkt': ''}},
            [],
            'JWT presenter_binding is malformed',
        ),
        # Presenter_binding jkt does not match client assertion thumbprint
        (
            {},
            {'presenter_binding': {'method': 'jkt', 'jkt': 'mismatched-thumbprint'}},
            [],
            'JWT presenter_binding jkt does not match client assertion thumbprint',
        ),
        # Requested scopes exceed ticket smart_scopes.
        # Requested scopes are found within make_validator and
        # include a scope not listed in smart_scopes
        (
            {},
            {'smart_scopes': ['patient/ExplanationOfBenefit.rs']},
            [],
            'Requested scopes exceed ticket smart_scopes',
        ),
        # Requested scopes exceed ticket smart_scopes.
        # Requested scopes are included within make_validator in this case but
        # include a scope not listed in smart_scopes even when the size of the
        # smart_scopes set is the same as the requested scopes and therefore fails
        (
            {},
            {'smart_scopes': ['patient/ExplanationOfBenefit.rs', 'patient/Coverage.rs']},
            [],
            'Requested scopes exceed ticket smart_scopes',
        ),
    ],
)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
def test_decode_and_validate_subject_token_failures(
    mock_smart_permission_ticket_get_signing_key,
    header_overrides,
    payload_overrides,
    remove_claims,
    expected_error_msg,
):
    private_key, public_key_pem = rsa_keys()
    validator = make_validator(SmartPermissionTicketJWTValidator)
    validator.thumbprint = 'valid-thumbprint-123'
    token = build_subject_token_jwt(private_key, header_overrides, payload_overrides, remove_claims)
    mock_smart_permission_ticket_get_signing_key.return_value = public_key_pem

    with patch.object(validator, '_log_failure', wraps=validator._log_failure) as spy_log:
        with pytest.raises(InvalidRequestError):
            validator._decode_and_validate_subject_token(token, 'https://example.com')

    spy_log.assert_called_once()
    logged_arg = spy_log.call_args.kwargs['error_message']

    assert expected_error_msg in logged_arg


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


@pytest.mark.django_db
@pytest.mark.parametrize(
    'test_thumbprint',
    [
        'hEYID_OqG4LjAa3WE4W864MDJi0xXThwUXnyTqVufgg',
    ],
)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
def test_calculate_thumbprint_successful(mock_smart_permission_ticket_get_signing_key, test_thumbprint):
    """Test correct behavior for thumbprint calculation"""
    jwk_constant = {
        'kty': 'RSA',
        'key_ops': ['verify'],
        'n': 'zPDAILp8zA3D88iauqQqCDPb8K2OznmZOrJSi8xmQNEOZb18_2sZnyPUZhwj_QwmFsOJQXvmiO3CAGX-kvNKOaVkb-CwLXgMS22eNLS2Plev1AM_LhJH-ac9c1lXoGmW1BMxPYL7X9lJVKFeOm_E1V1gmHQE3wXCF534pK_EowngOQ0-8W7z50D2F6JjFs-3LK5m7ei2nJYCvHJv7i6SYoLbS84f6oyNF5NCAI9rUzXHNCxFo5m7X9Sck8JC9kBnLR63E2-QcgCPEatnWLwcvXWNy-QIRWBcU1oG8VnR7xHdYWTqIZD4puKttY5Y6CJQdPzpF1fR5Z-8CXPFNV9gyQ',
        'e': 'AQAB',
        'kid': 'registered-kid',
        'alg': 'RS256',
        'use': 'sig',
    }
    validator = make_validator(SmartPermissionTicketJWTValidator)
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    with patch.object(validator, '_get_signing_key', return_value=jwt.PyJWK.from_dict(jwk_constant)):
        result_thumbprint = validator._calculate_thumbprint(validator._get_signing_key())
    assert result_thumbprint == test_thumbprint


@pytest.mark.django_db
@pytest.mark.parametrize(
    'kty, alg, expected_message',
    [
        # No Key type
        (
            '',
            'RS256',
            'kty is not found',
        ),
        # wrong Key type
        (
            'aaaaahhh',
            'RS256',
            'Not an RSA key',
        ),
    ],
)
@override_switch('smart_permission_ticket_validation', active=True)
@patch('apps.dot_ext.validators.SmartPermissionTicketJWTValidator._get_signing_key')
def test_calculate_thumbprint_unsuccessful(mock_smart_permission_ticket_get_signing_key, kty, alg, expected_message):
    """Test correct behavior for thumbprint calculation"""
    jwk_constant = JWK_TEST_CASE
    jwk_constant['kty'] = kty
    jwk_constant['alg'] = alg

    validator = make_validator(SmartPermissionTicketJWTValidator)
    mock_smart_permission_ticket_get_signing_key.return_value = MagicMock()
    with pytest.raises(InvalidKeyError) as exc_info:
        with patch.object(validator, '_get_signing_key', return_value=jwt.PyJWK.from_dict(jwk_constant)):
            _ = validator._calculate_thumbprint(validator._get_signing_key())

    assert expected_message in str(exc_info.value)
