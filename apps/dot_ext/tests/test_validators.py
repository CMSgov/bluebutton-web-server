import datetime
import json
import os
from datetime import timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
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

from apps.constants import CLIENT_CREDENTIALS, TEST_APP_CLIENT_ID
from apps.dot_ext.constants import (
    ASYMMETRIC_AUTH_REQUIRED_CLAIM_FIELDS,
    AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
    AUTH_CODE_TYPE,
    CAN_REQUIRED_CLAIM_FIELDS,
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    CLIENT_ASSERTION_TYPE_VALUE,
    CLIENT_CREDENTIALS_TYPE,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
)
from apps.dot_ext.validators import (
    AsymmetricAuthJWTValidator,
    AsymmetricAuthTokenRequestValidator,
    CMSAlignedNetworksJWTValidator,
    CMSAlignedNetworksTokenRequestValidator,
    validate_presenter_binding,
    validate_url,
)
from apps.testclient.utils import _start_url_with_http_or_https

ASYMMETRIC_AUTH_PAYLOAD = {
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
CMS_ALIGNED_NETWORKS_PAYLOAD = {**ASYMMETRIC_AUTH_PAYLOAD, **EXTENSIONS_PAYLOAD}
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


def make_validator(validator_class):
    """Helper function for tests to help make a validator instance with default data"""
    # Asymmetric should have authorization_code grant type, otherwise CAN has client credentials
    if (validator_class == AsymmetricAuthJWTValidator) or (validator_class == AsymmetricAuthTokenRequestValidator):
        grant_type = 'authorization_code'
    else:
        grant_type = 'client_credentials'

    app = SimpleNamespace(
        id=1,
        name='new_app',
        client_id='test_client_id',
        allowed_auth_type=AUTH_CODE_TYPE,
    )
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
        (AsymmetricAuthJWTValidator, ASYMMETRIC_AUTH_REQUIRED_CLAIM_FIELDS),
        (CMSAlignedNetworksJWTValidator, CAN_REQUIRED_CLAIM_FIELDS),
    ],
)
def test_get_required_fields(validator_class, expected_fields):
    """Test that the validator returns the correct required fields."""
    validator = make_validator(validator_class)
    assert validator._get_required_fields() == expected_fields


@pytest.mark.parametrize(
    'validator_class, waffle_switch',
    [
        (AsymmetricAuthJWTValidator, 'asymmetric_auth_validation'),
        (CMSAlignedNetworksJWTValidator, 'client_credentials_validation'),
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
    token = jwt.encode(ASYMMETRIC_AUTH_PAYLOAD.copy(), 'secret', algorithm='HS256', headers=header)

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
    [(CMSAlignedNetworksJWTValidator, 'can_cache_replay'), (AsymmetricAuthJWTValidator, 'asym_auth_cache_replay')],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_validate_and_decode_token_cache_successful(
    mock_decode_complete,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    jti,
):
    """Test correct cache behavior for _validate_and_decode_token"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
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

        result = validator._decode_and_validate_token('token', 'jwks_uri')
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
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_token_cache_replay_unsuccessful(
    mock_decode_complete,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    jti,
):
    """Test _decode_and_validate_token fails on second cache hit with same iss/jti combo"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    # Don't modify the original CMS_ALIGNED_NETWORKS_PAYLOAD directly
    test_payload = CMS_ALIGNED_NETWORKS_PAYLOAD.copy()
    test_payload['jti'] = jti
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    result = validator._decode_and_validate_token('token', 'jwks_uri')
    assert result == test_payload

    # Assert cache has the key we'd expect and that the result is what we'd expect
    cache_key = f'{test_payload.get("iss")}-{test_payload.get("jti")}'
    assert cache.get(cache_key) == 'sentinel'

    # Second call with same jti/iss fails
    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_token('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, header',
    [
        (CMSAlignedNetworksJWTValidator, 'invalid-typ'),
        (AsymmetricAuthJWTValidator, 'invalid-typ'),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_token_invalid_header(
    mock_decode_complete,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
    header,
):
    """Test _decode_and_validate_token fails with invalid typ in header"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    # Return invalid headers that aren't 'JWT'
    mock_decode_complete.return_value = {
        'payload': CMS_ALIGNED_NETWORKS_PAYLOAD,
        'header': {'typ': header},
    }

    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_token('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class',
    [
        (CMSAlignedNetworksJWTValidator),
        (AsymmetricAuthJWTValidator),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
@patch('apps.dot_ext.validators.CMSAlignedNetworksJWTValidator._get_signing_key')
@patch('apps.dot_ext.validators.AsymmetricAuthJWTValidator._get_signing_key')
@patch('jwt.decode_complete')
def test_decode_and_validate_token_expired(
    mock_decode_complete,
    mock_asym_auth_get_signing_key,
    mock_cms_get_signing_key,
    validator_class,
):
    """Test _decode_and_validate_token fails with expired token"""
    validator = make_validator(validator_class)
    # Need to assign a sample app so that it can use an app instance for comparison within the function
    mock_asym_auth_get_signing_key.return_value = MagicMock()
    mock_cms_get_signing_key.return_value = MagicMock()
    # Make expiration time 6 minutes in the past to simulate an expired token scenario
    # Don't modify the original CMS_ALIGNED_NETWORKS_PAYLOAD directly
    test_payload = CMS_ALIGNED_NETWORKS_PAYLOAD.copy()
    test_payload['exp'] = datetime.datetime.now(timezone.utc).timestamp() + 360
    mock_decode_complete.return_value = {
        'payload': test_payload,
        'header': {'typ': 'JWT'},
    }

    with pytest.raises(InvalidRequestError):
        validator._decode_and_validate_token('token', 'jwks_uri')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, signing_with_registered_key, should_raise',
    [
        (CMSAlignedNetworksJWTValidator, True, False),
        (CMSAlignedNetworksJWTValidator, False, True),
        (AsymmetricAuthJWTValidator, True, False),
        (AsymmetricAuthJWTValidator, False, True),
    ],
)
@override_switch('client_credentials_validation', active=True)
@override_switch('asymmetric_auth_validation', active=True)
def test_decode_and_validate_token_signature_against_registered_key(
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
                validator._decode_and_validate_token(token, 'jwks_uri')
        else:
            assert validator._decode_and_validate_token(token, 'jwks_uri')['iss'] == TEST_APP_CLIENT_ID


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
@override_switch('asymmetric_auth_validation', active=True)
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
@override_switch('asymmetric_auth_validation', active=True)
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
@pytest.mark.parametrize(
    'validator_class, token, jwks_uri, mocked_keys, token_kid, token_alg, should_raise, expected_key',
    [
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'RS256',
            False,
            'real-rsa-key',
        ),
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm (switch algorithms)
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'ES384',
            False,
            'real-es-key',
        ),
        # Case where the 'kid' in the token does not match any key in the JWKS and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'RS256',
            True,
            None,
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'ES256',
            True,
            None,
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS (switches algorithms)
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'RSA256',
            True,
            None,
        ),
        # Case where both the 'kid' and 'alg' in the token do not match any key in the JWKS and
        # thus should raise an error with 0 matching keys in the JWKS
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'ES256',
            True,
            None,
        ),
        # Case where there are multiple matches
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
            ],
            'kid-v1',
            'ES384',
            True,
            None,
        ),
        # Case where there are multiple matches (switch alogrithms)
        (
            CMSAlignedNetworksJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
            ],
            'kid-v1',
            'RS256',
            True,
            None,
        ),
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'RS256',
            False,
            'real-rsa-key',
        ),
        # Successful retrieval of signing key with matching kid in JWKS and correct algorithm (switch algorithms)
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'ES384',
            False,
            'real-es-key',
        ),
        # Case where the 'kid' in the token does not match any key in the JWKS and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'RS256',
            True,
            None,
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'kid-v1',
            'ES256',
            True,
            None,
        ),
        # Case where the 'alg' in the token does not match the key's algorithm and thus should raise an error
        # with 0 matching keys in the JWKS (switches algorithms)
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('different-kid', 'EC', 'ignored-key'),
            ],
            'kid-v1',
            'RSA256',
            True,
            None,
        ),
        # Case where both the 'kid' and 'alg' in the token do not match any key in the JWKS and
        # thus should raise an error with 0 matching keys in the JWKS
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('different-kid', 'RSA', 'ignored-key'),
            ],
            'non-existent-kid',
            'ES256',
            True,
            None,
        ),
        # Case where there are multiple matches
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
                create_mock_pyjwk('kid-v1', 'EC', 'real-es-key'),
            ],
            'kid-v1',
            'ES384',
            True,
            None,
        ),
        # Case where there are multiple matches (switch alogrithms)
        (
            AsymmetricAuthJWTValidator,
            'dummy_token',
            'https://example.com/.well-known/jwks.json',
            [
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
                create_mock_pyjwk('kid-v1', 'RSA', 'real-rsa-key'),
            ],
            'kid-v1',
            'RS256',
            True,
            None,
        ),
    ],
)
@patch('jwt.get_unverified_header')
@patch('jwt.PyJWKClient')
def test_get_signing_key(
    mock_pyjwk_client,
    mock_get_unverified_header,
    validator_class,
    token,
    jwks_uri,
    mocked_keys,
    token_kid,
    token_alg,
    should_raise,
    expected_key,
):
    """Test _get_signing_key for correct behavior"""
    validator = make_validator(validator_class)
    mock_client_instance = MagicMock()
    mock_client_instance.get_signing_keys.return_value = mocked_keys
    mock_pyjwk_client.return_value = mock_client_instance
    mock_get_unverified_header.return_value = {'kid': token_kid, 'alg': token_alg}

    if should_raise:
        with pytest.raises(InvalidRequestError):
            validator._get_signing_key(token, jwks_uri)
    else:
        key = validator._get_signing_key(token, jwks_uri)
        assert key.key == expected_key


@pytest.mark.django_db
@pytest.mark.parametrize(
    'validator_class, allowed_auth_type, version, should_fail, status_code, expected_message',
    [
        # Tests successful cases for both validators
        (AsymmetricAuthTokenRequestValidator, AUTH_CODE_TYPE, 3, False, None, None),
        (CMSAlignedNetworksTokenRequestValidator, CLIENT_CREDENTIALS_TYPE, 3, False, None, None),
        (
            AsymmetricAuthTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            3,
            False,
            None,
            None,
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            3,
            False,
            None,
            None,
        ),
        # Test different versions raise error
        (
            AsymmetricAuthTokenRequestValidator,
            AUTH_CODE_TYPE,
            1,
            True,
            HTTPStatus.BAD_REQUEST,
            'A asymmetric_auth token call was made for version: 1. You must use version 3 for asymmetric_auth calls.',
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            CLIENT_CREDENTIALS_TYPE,
            1,
            True,
            HTTPStatus.BAD_REQUEST,
            'A client_credentials token call was made for version: 1. You must use version 3 for client_credentials calls.',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            1,
            True,
            HTTPStatus.BAD_REQUEST,
            'A asymmetric_auth token call was made for version: 1. You must use version 3 for asymmetric_auth calls.',
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            1,
            True,
            HTTPStatus.BAD_REQUEST,
            'A client_credentials token call was made for version: 1. You must use version 3 for client_credentials calls.',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            AUTH_CODE_TYPE,
            2,
            True,
            HTTPStatus.BAD_REQUEST,
            'A asymmetric_auth token call was made for version: 2. You must use version 3 for asymmetric_auth calls.',
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            CLIENT_CREDENTIALS_TYPE,
            2,
            True,
            HTTPStatus.BAD_REQUEST,
            'A client_credentials token call was made for version: 2. You must use version 3 for client_credentials calls.',
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            2,
            True,
            HTTPStatus.BAD_REQUEST,
            'A asymmetric_auth token call was made for version: 2. You must use version 3 for asymmetric_auth calls.',
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            AUTH_CODE_AND_CLIENT_CREDENTIALS_TYPE,
            2,
            True,
            HTTPStatus.BAD_REQUEST,
            'A client_credentials token call was made for version: 2. You must use version 3 for client_credentials calls.',
        ),
        # Tests for having unsupported allowed auth type
        (
            AsymmetricAuthTokenRequestValidator,
            CLIENT_CREDENTIALS_TYPE,
            3,
            True,
            HTTPStatus.FORBIDDEN,
            'This application, new_app, does not yet have access to this authorization method.',
        ),
        (
            CMSAlignedNetworksTokenRequestValidator,
            AUTH_CODE_TYPE,
            3,
            True,
            HTTPStatus.FORBIDDEN,
            'This application, new_app, does not yet have access to this authorization method.',
        ),
    ],
)
def test_check_if_call_is_allowed(
    validator_class, allowed_auth_type, version, should_fail, status_code, expected_message
):
    validator = make_validator(validator_class)
    # Override sample application/request values for testing
    validator.app.allowed_auth_type = allowed_auth_type
    if should_fail:
        result = validator.check_if_call_is_allowed(version)
        assert isinstance(result, JsonResponse)
        assert result.status_code == status_code
        response_data = json.loads(result.content.decode('utf-8'))
        assert expected_message in response_data['message']
    else:
        result = validator.check_if_call_is_allowed(version)
        assert result is None


@pytest.mark.parametrize(
    'validator_class, post_data, expected_message, should_fail, should_raise_error',
    [
        # All parameters valid and present
        (
            CMSAlignedNetworksTokenRequestValidator,
            {
                'grant_type': CLIENT_CREDENTIALS,
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
            },
            None,
            False,
            False,
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'redirect_uri': 'a redirect_uri',
                'code': 'a code',
                'code_verifier': 'a code verifier',
            },
            None,
            False,
            False,
        ),
        # Missing required parameters returns a 400 JsonResponse
        (
            CMSAlignedNetworksTokenRequestValidator,
            {'grant_type': 'authorization_code', 'scope': 'patient/ExplanationOfBenefit.rs'},
            'Missing Required Parameter(s): client_assertion_type, client_assertion',
            True,
            False,
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'redirect_uri': 'a redirect_uri',
                'code': 'a code',
                'code_verifier': 'a code verifier',
            },
            'Missing Required Parameter(s): client_assertion_type, client_assertion',
            True,
            False,
        ),
        # Wrong client_assertion_type value raises InvalidRequestError
        (
            CMSAlignedNetworksTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': 'invalid-urn-type',
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
            },
            'client_assertion_type was wrong',
            True,
            True,
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': 'random_client_assertion_type',
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'redirect_uri': 'a redirect_uri',
                'code': 'a code',
                'code_verifier': 'a code verifier',
            },
            'client_assertion_type was wrong',
            True,
            True,
        ),
        # Client mistakenly passes a client_secret raises InvalidRequestError
        (
            CMSAlignedNetworksTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'client_secret': 'super_secret_string',
            },
            'client_secret should not be included in client_credentials call',
            True,
            True,
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'redirect_uri': 'a redirect_uri',
                'code': 'a code',
                'code_verifier': 'a code verifier',
                'client_secret': 'super_secret_string',
            },
            'client_secret should not be included in client_credentials call',
            True,
            True,
        ),
        # Client mistakenly passes an empty client_secret raises InvalidRequestError
        (
            CMSAlignedNetworksTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'client_secret': '',
            },
            'client_secret should not be included in client_credentials call',
            True,
            True,
        ),
        (
            AsymmetricAuthTokenRequestValidator,
            {
                'grant_type': 'authorization_code',
                'client_assertion_type': CLIENT_ASSERTION_TYPE_VALUE,
                'client_assertion': 'valid.jwt.string',
                'scope': 'patient/ExplanationOfBenefit.rs',
                'redirect_uri': 'a redirect_uri',
                'code': 'a code',
                'code_verifier': 'a code verifier',
                'client_secret': '',
            },
            'client_secret should not be included in client_credentials call',
            True,
            True,
        ),
    ],
)
def test_validate_request_params(validator_class, post_data, expected_message, should_fail, should_raise_error):
    validator = make_validator(validator_class)
    # Override sample request values for testing
    validator.request.POST = post_data

    if should_fail:
        if should_raise_error:
            with pytest.raises(InvalidRequestError) as exc_info:
                result = validator.validate_request_params()
                assert expected_message in str(exc_info.value)
        else:
            result = validator.validate_request_params()
            assert isinstance(result, JsonResponse)
            assert result.status_code == HTTPStatus.BAD_REQUEST
            response_data = json.loads(result.content.decode('utf-8'))
            assert expected_message in response_data['message']
    else:
        result = validator.validate_request_params()
        assert result is None


@pytest.mark.parametrize(
    'jwks, expected_thumbprint, should_fail',
    [
        # success case
        (
            {
                'keys': [
                    {
                        'kty': 'EC',
                        'crv': 'P-384',
                        'x': 'eszgkjS41gWRmli1MUus48-MExrwixG5JLvilAaJfXhbbO2m6NSpRpou86R0u4-e',
                        'y': '5CPRF2bZIiv3pyoIRyiJAjNoLuY4dMpg4i9S3_Y_Ua2u6hxc30HYotRs4uD5kKSr',
                        'use': 'sig',
                        'alg': 'ES384',
                        'kid': 'local-jwks-es384',
                    },
                    {
                        'kty': 'RSA',
                        'key_ops': ['verify'],
                        'n': 'uG9Tp3t7OrN6DApyDbl81Ho7vyxxfm2QkNDyAn6JHNmTFn7pXOEUUSIKLvkTXNrHUGzaP3Lon-UPo11_KuOSDUx96fWFp7-sHX7-tJTGB8Bne-d6hDIZWaUWrQSYDdxA6ZY4m6rcYmwU9VbtkzAwxCmz2Eoby66eFnkOpH7tBhTtDkjmskAHyHD-8sDH8hX9UfMZzd2VrG_tTJD2w2VeerLu_lGDBY5TSrFqq8R3rz3n6xud1VwoTDjnsY5ysBqPW7qLimhhQ2iMzpQvjLkW5NUjxTGlPXi5PyR_BbiZBeEtzMgj5n_GqWvKpUs-4B_d-0gOwhFl8Fo-MTtR-4j_cRPgdlhSj_2AlNDEW628qRr1PU-FidgBmNGUmOQoP-jRNfNuBU_BHL8THc0K0-lyGj7pI2Y7DMnnvRIiZCnuotJ246L1yZYDssFEjtA0DqY9CpXxM9VbV6HTfm1lTWyDicX0H4QWt9fF4FrQzCFs4O9Ae27ktBy3N7_WTKCzV9789YXRYSSnr3bGWWMxBD2pxWuefb9yw-JLvf0EAUiRGn5v5lW4yIkRozfq1swLR_Hpv-BZrcu0bcDCn9UB6xpH2fWCDywQUl4RIp_dbbB7_guWSCr9lkkswQVINMjLQptiu3U4k8qPlCBtwfUgkie9pC_EfaUMaTW1torOwbhy2o8',
                        'e': 'AQAB',
                        'use': 'sig',
                        'alg': 'RS256',
                        'kid': 'local-jwks-rs256',
                    },
                    {
                        'kty': 'RSA',
                        'key_ops': ['verify'],
                        'n': 'uG9Tp3t7OrN6DApyDbl81Ho7vyxxfm2QkNDyAn6JHNmTFn7pXOEUUSIKLvkTXNrHUGzaP3Lon-UPo11_KuOSDUx96fWFp7-sHX7-tJTGB8Bne-d6hDIZWaUWrQSYDdxA6ZY4m6rcYmwU9VbtkzAwxCmz2Eoby66eFnkOpH7tBhTtDkjmskAHyHD-8sDH8hX9UfMZzd2VrG_tTJD2w2VeerLu_lGDBY5TSrFqq8R3rz3n6xud1VwoTDjnsY5ysBqPW7qLimhhQ2iMzpQvjLkW5NUjxTGlPXi5PyR_BbiZBeEtzMgj5n_GqWvKpUs-4B_d-0gOwhFl8Fo-MTtR-4j_cRPgdlhSj_2AlNDEW628qRr1PU-FidgBmNGUmOQoP-jRNfNuBU_BHL8THc0K0-lyGj7pI2Y7DMnnvRIiZCnuotJ246L1yZYDssFEjtA0DqY9CpXxM9VbV6HTfm1lTWyDicX0H4QWt9fF4FrQzCFs4O9Ae27ktBy3N7_WTKCzV9789YXRYSSnr3bGWWMxBD2pxWuefb9yw-JLvf0EAUiRGn5v5lW4yIkRozfq1swLR_Hpv-BZrcu0bcDCn9UB6xpH2fWCDywQUl4RIp_dbbB7_guWSCr9lkkswQVINMjLQptiu3U4k8qPlCBtwfUgkie9pC_EfaUMaTW1torOwbhy2o8',
                        'e': 'AQAB',
                        'use': 'sig',
                        'alg': 'RS384',
                        'kid': 'local-jwks-rs384',
                    },
                    {
                        'kty': 'RSA',
                        'key_ops': ['verify'],
                        'n': 'uG9Tp3t7OrN6DApyDbl81Ho7vyxxfm2QkNDyAn6JHNmTFn7pXOEUUSIKLvkTXNrHUGzaP3Lon-UPo11_KuOSDUx96fWFp7-sHX7-tJTGB8Bne-d6hDIZWaUWrQSYDdxA6ZY4m6rcYmwU9VbtkzAwxCmz2Eoby66eFnkOpH7tBhTtDkjmskAHyHD-8sDH8hX9UfMZzd2VrG_tTJD2w2VeerLu_lGDBY5TSrFqq8R3rz3n6xud1VwoTDjnsY5ysBqPW7qLimhhQ2iMzpQvjLkW5NUjxTGlPXi5PyR_BbiZBeEtzMgj5n_GqWvKpUs-4B_d-0gOwhFl8Fo-MTtR-4j_cRPgdlhSj_2AlNDEW628qRr1PU-FidgBmNGUmOQoP-jRNfNuBU_BHL8THc0K0-lyGj7pI2Y7DMnnvRIiZCnuotJ246L1yZYDssFEjtA0DqY9CpXxM9VbV6HTfm1lTWyDicX0H4QWt9fF4FrQzCFs4O9Ae27ktBy3N7_WTKCzV9789YXRYSSnr3bGWWMxBD2pxWuefb9yw-JLvf0EAUiRGn5v5lW4yIkRozfq1swLR_Hpv-BZrcu0bcDCn9UB6xpH2fWCDywQUl4RIp_dbbB7_guWSCr9lkkswQVINMjLQptiu3U4k8qPlCBtwfUgkie9pC_EfaUMaTW1torOwbhy2o8',
                        'e': 'AQAB',
                        'use': 'sig',
                        'alg': 'RS512',
                        'kid': 'local-jwks-rs512',
                    },
                ]
            },
            {'method': 'jkt', 'jkt': '0ZcOCORZNYy-DWpqq30jZyJGHTN0d2HglBV3uiguA4I'},
            False,
        ),
    ],
)
def test_jwk_thumbprint(jwks, expected_thumbprint, should_fail):
    thumbprint = validate_presenter_binding(jwks)

    assert thumbprint == expected_thumbprint
