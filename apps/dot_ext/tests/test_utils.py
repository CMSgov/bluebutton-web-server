import json
import logging
import os
from datetime import datetime, timezone
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from dateutil.relativedelta import relativedelta
from django.test import RequestFactory, TestCase
from oauthlib.oauth2.rfc6749.errors import InvalidClientError

from apps.constants import TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET
from apps.dot_ext.constants import (
    CLEAR_HIGHER_ISS,
    CLEAR_LOWER_ISS,
    IDME_HIGHER_ISS,
    IDME_LOWER_ISS,
    SUPPORTED_VERSION_TEST_CASES,
)
from apps.dot_ext.utils import (
    build_jwks_urls,
    check_can_token_scope_for_audit_event_scopes,
    check_session_and_create_access_token_extension,
    create_authorization_header,
    create_smart_ticket_refresh_token,
    format_relationships_data,
    get_api_version_number_from_url,
    log_jwt_auth,
    remove_application_user_pair_tokens_data_access,
    validate_client_id,
    validate_latin_extended_string,
    validate_symmetric_client_secret,
)
from apps.versions import VersionNotMatched


class TestDOTUtils(TestCase):
    def setUp(self):
        self.token = MagicMock()
        self.code = 'test_code'
        self.prior_include_samhsa = False

    def test_get_api_version_number(self):
        for test in SUPPORTED_VERSION_TEST_CASES:
            result = get_api_version_number_from_url(test['url_path'])
            assert result == test['expected']

    def test_get_api_version_number_unsupported_version(self):
        # unsupported version will raise an exception
        with self.assertRaises(VersionNotMatched, msg='4 extracted from /v4/fhir/Coverage/'):
            get_api_version_number_from_url('/v4/fhir/Coverage/')

    def test_latin_extended_success(self):
        valid_inputs = ['HelloWorld123!', 'naïve café über', chr(383), f'valid{chr(383)}']

        for text in valid_inputs:
            assert validate_latin_extended_string(text)

    def test_latin_extended_failure(self):
        invalid_inputs = [
            'Hello 🌍',
            'Привет',
            'こんにちは',
            chr(384),
            f'invalid{chr(384)}',
        ]

        for text in invalid_inputs:
            assert not validate_latin_extended_string(text)

    @patch('apps.dot_ext.utils.AccessTokenExtension')
    def test_check_session_and_create_access_token_extension_use_session_value(self, mock_access_token_extension):
        """
        When grant_type is NOT refresh_token,
        the session's value should be used for include_samhsa.
        """

        check_session_and_create_access_token_extension(
            prior_include_samhsa=False,
            grant_type='authorization_code',
            token=self.token,
            prior_part_d_eob_only=False,
            session_include_samhsa=False,
        )

        mock_access_token_extension.objects.get_or_create.assert_called_once_with(
            access_token=self.token,
            include_samhsa=False,
            part_d_eob_only=False,
        )

    @patch('apps.dot_ext.utils.AccessTokenExtension')
    def test_check_session_and_create_access_token_extension_use_session_value_true(self, mock_access_token_extension):
        """
        When grant_type is NOT refresh_token,
        the session's value should be used for include_samhsa.
        """
        check_session_and_create_access_token_extension(
            prior_include_samhsa=True,
            grant_type='authorization_code',
            token=self.token,
            prior_part_d_eob_only=False,
            session_include_samhsa=True,
        )

        mock_access_token_extension.objects.get_or_create.assert_called_once_with(
            access_token=self.token,
            include_samhsa=True,
            part_d_eob_only=False,
        )

    @patch('apps.dot_ext.utils.AccessTokenExtension')
    def test_check_session_and_create_access_token_extension_refresh_token_grant(self, mock_access_token_extension):
        """
        When grant_type is 'refresh_token', prior_include_samhsa=False
        should override any session include_samhsa value.
        """
        check_session_and_create_access_token_extension(
            prior_include_samhsa=False,
            grant_type='refresh_token',
            token=self.token,
            prior_part_d_eob_only=False,
            session_include_samhsa=True,
        )

        mock_access_token_extension.objects.get_or_create.assert_called_once_with(
            access_token=self.token,
            include_samhsa=False,
            part_d_eob_only=False,
        )

    @patch('apps.dot_ext.utils.AccessTokenExtension')
    def test_check_session_and_create_access_token_extension_stores_revocation_pointer(
        self, mock_access_token_extension
    ):
        """A SMART Permission Ticket status list pointer is persisted on the extension when provided."""
        check_session_and_create_access_token_extension(
            prior_include_samhsa=True,
            grant_type='urn:ietf:params:oauth:grant-type:token-exchange',
            token=self.token,
            prior_part_d_eob_only=False,
            session_include_samhsa=True,
            revocation_url='https://trusted-issuer.org/.well-known/status/patient-access',
            revocation_index=4722,
        )

        mock_access_token_extension.objects.get_or_create.assert_called_once_with(
            access_token=self.token,
            include_samhsa=True,
            part_d_eob_only=False,
            revocation_url='https://trusted-issuer.org/.well-known/status/patient-access',
            revocation_index=4722,
        )

    @patch('apps.dot_ext.utils.AccessTokenExtension')
    def test_check_session_and_create_access_token_extension_stores_refresh_until(self, mock_access_token_extension):
        refresh_until = datetime(2099, 1, 1, tzinfo=timezone.utc)
        check_session_and_create_access_token_extension(
            prior_include_samhsa=True,
            grant_type='refresh_token',
            token=self.token,
            prior_part_d_eob_only=False,
            session_include_samhsa=True,
            refresh_until=refresh_until,
        )

        mock_access_token_extension.objects.get_or_create.assert_called_once_with(
            access_token=self.token,
            include_samhsa=True,
            part_d_eob_only=False,
            refresh_until=refresh_until,
        )

    @patch('apps.dot_ext.utils.RefreshToken')
    def test_create_smart_ticket_refresh_token(self, mock_refresh_token):
        """A refresh token tied to the access token is created and included in the response."""
        mock_refresh_token.objects.create.return_value.token = 'new-rt'
        body = {'access_token': 'at'}

        create_smart_ticket_refresh_token(body, self.token)

        assert body['refresh_token'] == 'new-rt'
        create_kwargs = mock_refresh_token.objects.create.call_args.kwargs
        assert create_kwargs['access_token'] is self.token
        assert create_kwargs['user'] is self.token.user
        assert create_kwargs['application'] is self.token.application

    @patch('apps.dot_ext.utils.AccessToken')
    @patch('apps.dot_ext.utils.DataAccessGrant')
    @patch('apps.dot_ext.utils.RefreshToken')
    def test_remove_application_user_pair_tokens_data_access_delete_access_tokens_not_grant(
        self, mock_refresh_token, mock_data_access_grant, mock_access_token
    ) -> None:
        application = MagicMock()
        user = MagicMock()
        access_token_queryset = MagicMock()
        mock_access_token.objects.filter.return_value = access_token_queryset
        data_access_grant_queryset = MagicMock()
        mock_data_access_grant.objects.filter.return_value = data_access_grant_queryset
        refresh_token_queryset = MagicMock()
        mock_refresh_token.objects.filter.return_value = refresh_token_queryset

        remove_application_user_pair_tokens_data_access(application, user, False, True)

        mock_access_token.objects.filter.assert_called_once_with(application=application, user=user)
        access_token_queryset.delete.assert_called_once()

        data_access_grant_queryset.delete.assert_not_called()

        mock_refresh_token.objects.filter.assert_called_once_with(application=application, user=user)
        refresh_token_queryset.delete.assert_called_once()


@pytest.mark.parametrize(
    'client_id',
    [
        'short',
        '',
        'a' * 39,
        'a' * 41,
        'abcdefghijklmnopqrstuvwxyz12345678901234!',  # 40 chars with special char
        'abcdefghijklmnopqrstuvwxyz1234567890123 ',  # 40 chars with space
        '../../../etc/' + 'a' * 27,  # path traversal attempt
        "'; DROP TABLE not_a_real_table;--",  # SQL injection attempt
    ],
    ids=[
        'too_short',
        'empty',
        '39_chars',
        '41_chars',
        'special_char',
        'contains_space',
        'path_traversal',
        'sql_injection',
    ],
)
def test_validate_client_id_rejects_invalid(client_id):
    with patch.dict(os.environ, {'TARGET_ENV': 'test'}):
        with pytest.raises(InvalidClientError):
            validate_client_id(client_id)


@pytest.mark.parametrize(
    'client_id',
    [
        'a' * 40,
        'A' * 40,
        '0' * 40,
        'aB3cD4eF5gH6iJ7kL8mN9oP0qR1sT2uV3wX4y5Z0',
    ],
    ids=['lowercase', 'uppercase', 'digits', 'mixed'],
)
def test_validate_client_id_accepts_valid(client_id):
    # Should not raise
    with patch.dict(os.environ, {'TARGET_ENV': 'test'}):
        validate_client_id(client_id)


@pytest.mark.parametrize(
    'passed_in_scope, expected_scope',
    [
        (
            'profile patient/Patient.rs patient/AuditEvent.rs patient/AuditEvent.r',
            'profile patient/Patient.rs patient/AuditEvent.rs',
        ),
        (
            'profile patient/Patient.rs patient/AuditEvent.rs patient/AuditEvent.s',
            'profile patient/Patient.rs patient/AuditEvent.rs',
        ),
        ('profile patient/Patient.rs patient/AuditEvent.r', 'profile patient/Patient.rs patient/AuditEvent.rs'),
        ('profile patient/Patient.rs patient/AuditEvent.s', 'profile patient/Patient.rs patient/AuditEvent.rs'),
        ('profile patient/Patient.rs', 'profile patient/Patient.rs patient/AuditEvent.rs'),
        (
            'profile patient/Patient.rs patient/AuditEvent.s patient/AuditEvent.r',
            'profile patient/Patient.rs patient/AuditEvent.rs',
        ),
        (
            'profile patient/Patient.rs patient/AuditEvent.s patient/AuditEvent.r patient/AuditEvent.rs',
            'profile patient/Patient.rs patient/AuditEvent.rs',
        ),
        ('profile patient/Patient.rs patient/AuditEvent.rs', 'profile patient/Patient.rs patient/AuditEvent.rs'),
    ],
)
def test_check_can_token_scope_for_audit_event_scopes(passed_in_scope, expected_scope) -> None:
    """Confirm that no matter what combination of AuditEvent scopes is passed into
    check_can_token_scope_for_audit_event_scopes, that only patient/AuditEvent.rs is present
    on the returned scope.
    Args:
        passed_in_scope (_type_): scope being passed into check_can_token_scope_for_audit_event_scopes
        expected_scope (_type_): expected scope to be returned
    """
    scope = check_can_token_scope_for_audit_event_scopes(passed_in_scope)
    assert scope == expected_scope


def test_build_jwks_urls_returns_higher_environment(settings) -> None:
    """
    Test that settings returns higher environment ISS and JWKS_URLs
    """
    settings.TARGET_ENV = 'prod'
    expected = {
        CLEAR_HIGHER_ISS: settings.CLEAR_HIGHER_JWKS_URL,
        IDME_HIGHER_ISS: settings.IDME_HIGHER_JWKS_URL,
    }
    result = build_jwks_urls()
    assert result == expected


def test_build_jwks_urls_returns_lower_environment(settings) -> None:
    """
    Test that settings returns lower environment ISS and JWKS_URLs
    (except CLEAR is still higher since it's one environment)
    """
    settings.TARGET_ENV = 'test'
    expected = {
        CLEAR_LOWER_ISS: settings.CLEAR_LOWER_JWKS_URL,
        IDME_LOWER_ISS: settings.IDME_LOWER_JWKS_URL,
    }
    result = build_jwks_urls()
    assert result == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    'kwargs, expected_level, expected_payload',
    [
        # Test auth_status success with some input params and the rest default vals
        # Uses authorization_code for grant_type to represent asymmetric auth
        # Should produce a logging level of info
        (
            {
                'request': SimpleNamespace(path='/v3/o/token'),
                'status_code': HTTPStatus.OK,
                'app': SimpleNamespace(id=42, name='test', client_id='client-id'),
                'grant_type': 'authorization_code',
                'auth_status': 'OK',
            },
            'INFO',
            {
                'auth_status': 'OK',
                'grant_type': 'authorization_code',
                'app_id': 42,
                'app_name': 'test',
                'app_client_id': 'client-id',
                'path': '/v3/o/token',
                'type': 'request_response_middleware',
                'status_code': HTTPStatus.OK,
            },
        ),
        # Test auth_status failure case with some input params and the rest default.
        # Uses authorization_code for grant_type to represent asymmetric auth
        # Should produce a logging level of warning
        (
            {
                'request': SimpleNamespace(path='/v3/o/token'),
                'status_code': HTTPStatus.BAD_REQUEST,
                'app': SimpleNamespace(id=42, name='test', client_id='client-id'),
                'grant_type': 'authorization_code',
                'auth_status': 'FAIL',
            },
            'WARNING',
            {
                'auth_status': 'FAIL',
                'grant_type': 'authorization_code',
                'app_id': 42,
                'app_name': 'test',
                'app_client_id': 'client-id',
                'path': '/v3/o/token',
                'type': 'request_response_middleware',
                'status_code': HTTPStatus.BAD_REQUEST,
            },
        ),
        # Test auth_status success with passing in all input params and no defaults, and use client_credentials to represent CAN flow
        # Should prduce a logging level of info
        # Also pass in a patient match found of True
        (
            {
                'request': SimpleNamespace(path='/v3/o/token'),
                'status_code': HTTPStatus.OK,
                'app': SimpleNamespace(id=42, name='test', client_id='client-id'),
                'grant_type': 'client_credentials',
                'auth_status': 'OK',
                'error_message': 'Malformed JWT',
                'log_type': 'request_response_middleware',
                'csp': 'CLEAR',
                'patient_match_found': True,
                'patient': '123456',
            },
            'INFO',
            {
                'auth_status': 'OK',
                'grant_type': 'client_credentials',
                'app_id': 42,
                'app_name': 'test',
                'app_client_id': 'client-id',
                'patient_match_found': True,
                'error_message': 'Malformed JWT',
                'csp': 'CLEAR',
                'patient': '123456',
                'path': '/v3/o/token',
                'type': 'request_response_middleware',
                'status_code': HTTPStatus.OK,
            },
        ),
        # Test auth_status failure with passing in all input params and no defaults, and use client_credentials to represent CAN flow
        # Should prduce a logging level of warning
        # Also pass in a false patient match found
        (
            {
                'request': SimpleNamespace(path='/v3/o/token'),
                'status_code': HTTPStatus.UNAUTHORIZED,
                'app': SimpleNamespace(id=42, name='test', client_id='client-id'),
                'grant_type': 'client_credentials',
                'auth_status': 'FAIL',
                'error_message': 'Malformed JWT',
                'log_type': 'request_response_middleware',
                'csp': 'CLEAR',
                'patient_match_found': False,
                'patient': '123456',
            },
            'WARNING',
            {
                'auth_status': 'FAIL',
                'grant_type': 'client_credentials',
                'app_id': 42,
                'app_name': 'test',
                'app_client_id': 'client-id',
                'patient_match_found': False,
                'error_message': 'Malformed JWT',
                'csp': 'CLEAR',
                'patient': '123456',
                'path': '/v3/o/token',
                'type': 'request_response_middleware',
                'status_code': HTTPStatus.UNAUTHORIZED,
            },
        ),
    ],
)
def test_log_jwt_auth(caplog, kwargs, expected_level, expected_payload):
    with caplog.at_level(logging.INFO, logger='hhs_server.apps.dot_ext.utils'):
        log_jwt_auth(**kwargs)

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelname == expected_level
    json_loaded = json.loads(record.getMessage())
    for key, val in expected_payload.items():
        assert json_loaded[key] == val
    assert 'request_uuid' in json_loaded


@pytest.mark.django_db
@pytest.mark.parametrize(
    'post_data, headers, expected_result',
    [
        # Valid client secret in post body ensures client_secret is not empty and passes validation
        ({'client_secret': 'valid_secret_123'}, {}, {'passed': True, 'message': ''}),
        # Valid client secret in header ensures client secret is not empty and passes validation
        (
            {},
            {
                'HTTP_AUTHORIZATION': create_authorization_header(TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET),
            },
            {'passed': True, 'message': ''},
        ),
        # Empty client secret being passed in to the post body fails validation
        ({'client_secret': ''}, {}, {'passed': False, 'message': 'The client secret is empty or missing.'}),
        # Client secret with spaces being passed in fails validation
        ({'client_secret': '    '}, {}, {'passed': False, 'message': 'The client secret is empty or missing.'}),
        # Empty client secret being passed into the header and fails validation
        (
            {},
            {
                'HTTP_AUTHORIZATION': create_authorization_header(TEST_APP_CLIENT_ID, ''),
            },
            {'passed': False, 'message': 'The client secret is empty or missing.'},
        ),
        # No client secret in header or body fails validation
        ({}, {}, {'passed': False, 'message': 'The client secret is empty or missing.'}),
        # Mismatched client secrets between post body and header fails validation
        (
            {'client_secret': TEST_APP_CLIENT_SECRET},
            {
                'HTTP_AUTHORIZATION': create_authorization_header(TEST_APP_CLIENT_ID, 'invalid-secret'),
            },
            {'passed': False, 'message': 'The client secret in Authorization header and POST body do not match.'},
        ),
        # Matching client secrets between post body and header passes validation
        (
            {'client_secret': TEST_APP_CLIENT_SECRET},
            {
                'HTTP_AUTHORIZATION': create_authorization_header(TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET),
            },
            {'passed': True, 'message': ''},
        ),
    ],
)
def test_validate_symmetric_client_secret(post_data, headers, expected_result):
    """
    Test successful and unsuccessful outcomes of validate_symmetric_client_secret
    """
    factory = RequestFactory()

    request = factory.post('/token', data=post_data, **headers)

    passed_validation, error_message = validate_symmetric_client_secret(request)

    assert passed_validation is expected_result['passed']
    assert error_message == expected_result['message']


two_months_later = datetime.now(timezone.utc) + relativedelta(months=2)
formatted_date = two_months_later.strftime('%m-%d-%Y')
two_months_later_timestamp = float(two_months_later.timestamp())
date_text = 'Authorization ends ' + formatted_date


@pytest.mark.parametrize(
    'user_relationships, expected_result',
    [
        # single user, no expiry to format
        (
            [
                {
                    'beneFirstName': 'Jane',
                    'beneLastName': 'Smith',
                    'createdTime': 1794602487,
                    'expiresAt': None,
                    'id': '1404f7a1-c33f-480e-9925-23a34b1f7ce5',
                    'proxyType': 'caregiver',
                    'role': 'full',
                    'roleLevel': 90,
                    'scopes': ['enrollment'],
                    'status': 'active',
                    'updatedTime': 1794602487,
                    'userFirstName': 'John',
                    'userLastName': 'Smith',
                }
            ],
            {'beneFirstName': 'Jane', 'formatted_expires_at': ''},
        ),
        # single user, black text
        (
            [
                {
                    'beneFirstName': 'Jane',
                    'beneLastName': 'Smith',
                    'createdTime': 1794602487,
                    'expiresAt': 1294602487,
                    'id': '1404f7a1-c33f-480e-9925-23a34b1f7ce5',
                    'proxyType': 'caregiver',
                    'role': 'full',
                    'roleLevel': 90,
                    'scopes': ['enrollment'],
                    'status': 'active',
                    'updatedTime': 1794602487,
                    'userFirstName': 'John',
                    'userLastName': 'Smith',
                }
            ],
            {'beneFirstName': 'Jane', 'formatted_expires_at': 'Authorization Expired'},
        ),
        # single user, expired
        (
            [
                {
                    'beneFirstName': 'Jane',
                    'beneLastName': 'Smith',
                    'createdTime': 1794602487,
                    'expiresAt': two_months_later_timestamp,
                    'id': '1404f7a1-c33f-480e-9925-23a34b1f7ce5',
                    'proxyType': 'caregiver',
                    'role': 'full',
                    'roleLevel': 90,
                    'scopes': ['enrollment'],
                    'status': 'active',
                    'updatedTime': 1794602487,
                    'userFirstName': 'John',
                    'userLastName': 'Smith',
                }
            ],
            {'beneFirstName': 'Jane', 'formatted_expires_at': date_text},
        ),
    ],
)
def test_format_relationships_data(user_relationships, expected_result):
    """
    Test successful and unsuccessful outcomes of format_relationships_data
    """

    formatted_relationships = format_relationships_data(user_relationships)

    assert formatted_relationships[0]['beneFirstName'] == expected_result['beneFirstName']
    assert formatted_relationships[0]['formatted_expires_at'] == expected_result['formatted_expires_at']
