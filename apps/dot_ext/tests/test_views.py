import base64
import json
import os
from datetime import date, timedelta
from http import HTTPStatus

# from oauth2_provider.compat import parse_qs, urlparse
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.core.management import call_command
from django.http import HttpRequest
from django.urls import reverse
from httmock import HTTMock, urlmatch
from oauth2_provider.models import AccessToken, RefreshToken
from rest_framework.test import APIClient
from waffle.testutils import override_switch

from apps.authorization.models import ArchivedDataAccessGrant, DataAccessGrant
from apps.capabilities.models import ProtectedCapability
from apps.constants import (
    AUDIT_EVENT_READ_SCOPE,
    AUDIT_EVENT_SCOPE,
    AUDIT_EVENT_SEARCH_SCOPE,
    DEFAULT_SAMPLE_FHIR_ID_V2,
)
from apps.dot_ext.constants import (
    BENE_PERSONAL_INFO_SCOPES,
    SCOPES_TO_URL_BASE_PATH,
    VIEW_OAUTH2_SCOPES_TEST_CASES,
)
from apps.dot_ext.models import Application, ArchivedToken
from apps.dot_ext.utils import tkn_checksum
from apps.fhir.server.tests.mock_fhir_responses import mock_fhir_responses
from apps.test import BaseApiTest
from hhs_oauth_server.settings.base import MOCK_FHIR_ENDPOINT_HOSTNAME


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestApplicationRegistrationView(BaseApiTest):
    maxDiff = 2000

    def test_assigns_default_scopes(self):
        """
        Test that the registration view assigns default scopes to apps it creates.
        """
        capability_a = self._create_capability('Capability A', [], default=True)
        capability_b = self._create_capability('Capability B', [], default=True)
        self._create_capability('Capability C', [], default=False)

        self._create_user('anna', '123456')
        self.client.login(request=HttpRequest(), username='anna', password='123456')

        response = self.client.post(
            reverse('oauth2_provider:register'),
            data={'name': 'an app', 'agree': 'on', 'require_demographic_scopes': True},
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        app = Application.objects.get(name='an app')

        self.assertQuerySetEqual(app.scope.all(), [capability_a, capability_b], ordered=False)

    @override_switch('enable_auditevents', True)
    def test_assigns_demographic_scopes(self):
        """
        Assert that the registration view assigns demographic scopes when the user
        selects "yes" for "Does your application need to collect beneficiary demographic information"
        Asserts that the patient/AuditEvent.rs scope is added by create_blue_button_scopes.
        """
        call_command('create_blue_button_scopes')

        self._create_user('anna', '123456')
        self.client.login(request=HttpRequest(), username='anna', password='123456')

        response = self.client.post(
            reverse('oauth2_provider:register'),
            data={'name': 'an app', 'agree': 'on', 'require_demographic_scopes': True},
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        app = Application.objects.get(name='an app')

        default_scopes = ProtectedCapability.objects.filter(default=True)
        self.assertQuerySetEqual(app.scope.all(), default_scopes, ordered=False)

        audit_event_scope = ProtectedCapability.objects.filter(slug=AUDIT_EVENT_SCOPE, default=False)
        assert audit_event_scope.exists()

        audit_event_read_scope = ProtectedCapability.objects.filter(slug=AUDIT_EVENT_READ_SCOPE, default=False)
        assert audit_event_read_scope.exists()

        audit_event_search_scope = ProtectedCapability.objects.filter(slug=AUDIT_EVENT_SEARCH_SCOPE, default=False)
        assert audit_event_search_scope.exists()

    def test_does_not_assign_demographic_scopes(self):
        """
        Assert that the registration view does not assign demographic scopes when the
        user selects "no" for "Does your application need to collect beneficiary demographic information"
        """
        call_command('create_blue_button_scopes')

        self._create_user('anna', '123456')
        self.client.login(request=HttpRequest(), username='anna', password='123456')

        response = self.client.post(
            reverse('oauth2_provider:register'),
            data={'name': 'an app', 'agree': 'on', 'require_demographic_scopes': False},
        )
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        app = Application.objects.get(name='an app')

        default_scopes = ProtectedCapability.objects.filter(default=True)
        self.assertQuerySetEqual(
            app.scope.all(), default_scopes.exclude(slug__in=BENE_PERSONAL_INFO_SCOPES), ordered=False
        )


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestApplicationUpdateView(BaseApiTest):
    maxDiff = 2000

    def test_update_form_show(self):
        """ """
        read_group = self._create_group('read')
        self._create_capability('Read-Scope', [], read_group)
        write_group = self._create_group('write')
        self._create_capability('Write-Scope', [], write_group)
        # create user and add it to the read group
        user = self._create_user('john', '123456')
        user.groups.add(read_group)
        # create an application
        app = self._create_application('john_app', user=user)
        # render the edit view for the app
        request = HttpRequest()
        self.client.login(request=request, username=user.username, password='123456')
        uri = reverse('oauth2_provider:update', args=[app.pk])
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 200)

    def test_adds_or_removes_demographic_scopes(self):
        """
        Assert that the update view adds or removes demographic scopes to match the
        new value of require_demographic_scopes.
        """
        call_command('create_blue_button_scopes')
        default_scopes = ProtectedCapability.objects.filter(default=True)
        default_non_demographic = default_scopes.exclude(slug__in=BENE_PERSONAL_INFO_SCOPES)

        user = self._create_user('anna', '123456')
        self.client.login(request=HttpRequest(), username='anna', password='123456')

        # TODO pytest.mark.parameterize
        for start, end in [(True, False), (False, True), (None, True), (None, False)]:
            starting_scopes = default_scopes if start else default_non_demographic
            desired_ending_scopes = default_scopes if end else default_non_demographic

            app = self._create_application('an app', user=user)
            app.require_demographic_scopes = start
            app.save()
            app.scope.set(starting_scopes)

            response = self.client.post(
                reverse('oauth2_provider:update', args=[app.pk]),
                data={'name': 'an app', 'agree': 'on', 'require_demographic_scopes': end},
            )
            self.assertEqual(response.status_code, HTTPStatus.FOUND)

            self.assertQuerySetEqual(app.scope.all(), desired_ending_scopes, ordered=False)

            app.delete()


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestAuthorizationView(BaseApiTest):
    MOCK_FHIR_URL = MOCK_FHIR_ENDPOINT_HOSTNAME  # "fhir.backend.bluebutton.hhsdevcloud.us"
    MOCK_FHIR_PATIENT_READVIEW_PATH = r'/v1/fhir/Patient/[-]?\d+[/]?'
    MOCK_FHIR_PATIENT_SEARCHVIEW_PATH = r'/v1/fhir/Patient[/]?'
    MOCK_FHIR_EOB_PATH = r'/v1/fhir/ExplanationOfBenefit[/]?'
    MOCK_FHIR_COVERAGE_PATH = r'/v1/fhir/Coverage[/]?'

    @urlmatch(netloc=MOCK_FHIR_URL, path=MOCK_FHIR_PATIENT_READVIEW_PATH)
    def fhir_request_patient_readview_success_mock(self, url, request):
        # Return successful response for Patient FHIR requests
        return mock_fhir_responses['success_patient_readview']

    @urlmatch(netloc=MOCK_FHIR_URL, path=MOCK_FHIR_PATIENT_SEARCHVIEW_PATH)
    def fhir_request_patient_searchview_success_mock(self, url, request):
        # Return successful response for Patient FHIR requests
        return mock_fhir_responses['success_patient_searchview']

    @urlmatch(netloc=MOCK_FHIR_URL, path=MOCK_FHIR_EOB_PATH)
    def fhir_request_eob_success_mock(self, url, request):
        # Return successful response for EOB FHIR requests
        return mock_fhir_responses['success_eob']

    @urlmatch(netloc=MOCK_FHIR_URL, path=MOCK_FHIR_COVERAGE_PATH)
    def fhir_request_coverage_success_mock(self, url, request):
        # Return successful response for coverage FHIR requests
        return mock_fhir_responses['success_coverage']

    @override_switch('require-scopes', active=True)
    def _authorize_and_request_token(self, payload, application):
        auth_payload = dict(payload)
        auth_payload.setdefault('state', '0123456789abcdef')
        auth_payload.setdefault('code_challenge', 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo')
        auth_payload.setdefault('code_challenge_method', 'S256')
        response = self.client.post(reverse('oauth2_provider:authorize'), data=auth_payload)
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': 'http://example.it',
            'client_id': application.client_id,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        return self.client.post(reverse('oauth2_provider:token'), data=token_request_data)

    def _assertScopeResponse(self, scope, scopes_granted_access_token, response, content):
        # Assert expected response and content for scope vs. what is granted.
        if scope in scopes_granted_access_token:
            # Path is allowed by scopes.
            self.assertEqual(response.status_code, 200)
        else:
            # Path is NOT allowed by scopes.
            self.assertEqual(response.status_code, 403)

    def test_start_authorization_flow(self):
        redirect_uri = 'http://localhost'
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)

        payload = {
            'client_id': application.client_id,
            'client_secret': '1234567890',
            'response_type': 'code',
            'redirect_uri': redirect_uri,
        }

        response = self.client.get('/v1/o/authorize', data=payload, follow=True)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.content.decode('utf-8'),
            'Illegal query parameter [client_secret] detected',
        )

    def test_post_with_restricted_scopes_issues_token_with_same_scopes(self):
        """
        Test that when user unchecks some of the scopes the token is issued
        with the checked scopes only.
        """
        # create a user
        self._create_user('anna', '123456')
        # create a couple of capabilities
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': 'http://example.it',
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self._authorize_and_request_token(payload, application)
        self.assertEqual(response.status_code, 200)
        content = json.loads(response.content.decode('utf-8'))
        # and here we test that only the capability-a scope has been issued
        self.assertEqual(content['scope'], 'capability-a')

    @override_switch('require-scopes', active=True)
    def test_post_with_share_demographic_scopes(self):
        """
        Test authorization related to different, beneficiary "share_demographic_scopes",
        application.require_demographic_scopes, and requested scopes values.

        The "VIEW_OAUTH2_SCOPES_TEST_CASES" dictionary of test cases
            for the different values is used.
        """
        call_command('create_blue_button_scopes')
        # create a user
        self._create_user('anna', '123456')

        # create an application and add some extra capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )

        # Give the app some additional scopes.
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        application.scope.add(capability_a, capability_b)

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        # Loop through test cases in dictionary
        cases = VIEW_OAUTH2_SCOPES_TEST_CASES
        for case in cases:
            # Setup request parameters for test case
            request_bene_share_demographic_scopes = cases[case]['request_bene_share_demographic_scopes']
            request_app_requires_demographic = cases[case]['request_app_requires_demographic']
            request_scopes = cases[case]['request_scopes']

            # Setup expected results for test case
            result_has_error = cases[case]['result_has_error']
            result_raises_exception = cases[case].get('result_raises_exception', None)
            result_exception_mesg = cases[case].get('result_exception_mesg', None)
            result_token_scopes_granted = cases[case].get('result_token_scopes_granted', None)
            result_access_token_count = cases[case].get('result_access_token_count', None)
            result_refresh_token_count = cases[case].get('result_refresh_token_count', None)
            result_archived_token_count = cases[case].get('result_archived_token_count', None)
            result_archived_data_access_grant_count = cases[case].get('result_archived_data_access_grant_count', None)

            payload = {
                'client_id': application.client_id,
                'response_type': 'code',
                'redirect_uri': 'http://example.it',
                'expires_in': 86400,
                'allow': True,
                'state': '0123456789abcdef',
            }

            # Does the application choose to require demographic info?
            application.require_demographic_scopes = request_app_requires_demographic
            application.save()

            # Does the beneficiary choose to block demographic info?
            if request_bene_share_demographic_scopes is not None:
                payload['share_demographic_scopes'] = request_bene_share_demographic_scopes

            # Scopes to be requested in the authorization request
            if request_scopes is not None:
                payload['scope'] = ' '.join(request_scopes)

            # Perform authorization request
            if result_has_error:
                # Expecting an error with request
                with self.assertRaisesRegex(result_raises_exception, result_exception_mesg):
                    response = self._authorize_and_request_token(payload, application)
                # Continue to next test case
                continue
            else:
                # Expecting no errors with request
                response = self._authorize_and_request_token(payload, application)

            # Assert auth request was successful
            self.assertEqual(response.status_code, 200)
            content = json.loads(response.content.decode('utf-8'))

            # Test scope in response content
            self.assertEqual(sorted(content['scope'].split()), sorted(result_token_scopes_granted))

            # Test scope in access_token
            at = AccessToken.objects.get(token_checksum=tkn_checksum(content['access_token']))
            scopes_granted_access_token = sorted(at.scope.split())
            self.assertEqual(scopes_granted_access_token, sorted(result_token_scopes_granted))

            # Verify token counts expected.
            if result_access_token_count:
                self.assertEqual(AccessToken.objects.count(), result_access_token_count)
            if result_refresh_token_count:
                self.assertEqual(RefreshToken.objects.count(), result_refresh_token_count)
            if result_archived_token_count:
                self.assertEqual(ArchivedToken.objects.count(), result_archived_token_count)
            if result_archived_data_access_grant_count:
                self.assertEqual(
                    ArchivedDataAccessGrant.objects.count(),
                    result_archived_data_access_grant_count,
                )
            # Verify DataAccessGrant count is always = 1
            if result_archived_data_access_grant_count:
                self.assertEqual(DataAccessGrant.objects.count(), 1)

            # Test end points with APIClient
            # Test that resource end points are limited by scopes
            # Loop through all scope paths.
            for scope in SCOPES_TO_URL_BASE_PATH:
                base_path = SCOPES_TO_URL_BASE_PATH[scope]['base_path']
                is_fhir_url = SCOPES_TO_URL_BASE_PATH[scope]['is_fhir_url']
                test_readview = SCOPES_TO_URL_BASE_PATH[scope].get('test_readview', False)

                # Setup token in APIClient
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + at.token)

                # Mock back end FHIR resource calls
                with HTTMock(
                    self.fhir_request_patient_readview_success_mock,
                    self.fhir_request_patient_searchview_success_mock,
                    self.fhir_request_eob_success_mock,
                    self.fhir_request_coverage_success_mock,
                ):
                    # Is this a FHIR type URL?
                    if is_fhir_url:
                        # Test SearchView for base path
                        response = client.get(base_path)
                        content = json.loads(response.content)
                        self._assertScopeResponse(scope, scopes_granted_access_token, response, content)

                        # Test Searchiew for base path with ending "/"
                        response = client.get(base_path + '/')
                        content = json.loads(response.content)
                        self._assertScopeResponse(scope, scopes_granted_access_token, response, content)

                        # Test ReadView for base path with FHIR_ID
                        if test_readview:
                            response = client.get(base_path + '/' + DEFAULT_SAMPLE_FHIR_ID_V2)
                            content = json.loads(response.content)
                            self._assertScopeResponse(scope, scopes_granted_access_token, response, content)

                        # Test SearchView for base path with FHIR_ID
                        response = client.get(base_path + '?' + DEFAULT_SAMPLE_FHIR_ID_V2)
                        content = json.loads(response.content)
                        self._assertScopeResponse(scope, scopes_granted_access_token, response, content)
                    else:
                        # Test base path.
                        response = client.get(base_path)
                        content = json.loads(response.content)
                        self._assertScopeResponse(scope, scopes_granted_access_token, response, content)


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestTokenView(BaseApiTest):
    test_uuid = '0123456789abcdefghijklmnopqrstuvwxyz'
    test_username = '0123456789abcdefghijklmnopqrstuvwxyz'

    def _create_test_token(self, user: User, application: Application):
        # user logs in
        self.client.force_login(user)
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': application.redirect_uris,
            'scope': application.scopes().split(' '),
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM',  # betterleaks:allow
            'code_challenge_method': 'S256',
        }
        if application.authorization_grant_type == Application.GRANT_IMPLICIT:
            payload['response_type'] = 'token'
        response = self.client.post('/v1/o/authorize/', data=payload)
        self.client.logout()
        if response.status_code != 302:
            raise Exception(response.context_data)
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        if application.authorization_grant_type == Application.GRANT_IMPLICIT:
            fragment = parse_qs(urlparse(response['Location']).fragment)
            tkn = fragment.pop('access_token')[0]
        else:
            query_dict = parse_qs(urlparse(response['Location']).query)
            authorization_code = query_dict.pop('code')
            token_request_data = {
                'grant_type': 'authorization_code',
                'code': authorization_code,
                'redirect_uri': application.redirect_uris,
                'client_id': application.client_id,
                'client_secret': application.client_secret_plain,
                'code_verifier': 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk',  # betterleaks:allow
            }

            response = self.client.post('/v1/o/token/', data=token_request_data)
            self.assertEqual(response.status_code, 200)
            # Now we have a token and refresh token
            tkn = response.json()['access_token']

        t = AccessToken.objects.get(token_checksum=tkn_checksum(tkn))
        t.scope = 'patient/Coverage.read patient/Patient.read patient/ExplanationOfBenefit.read'
        t.save()
        return t

    def _create_authorization_header(self, client_id, client_secret):
        return 'Basic {0}'.format(
            base64.b64encode('{0}:{1}'.format(client_id, client_secret).encode('utf-8')).decode('utf-8')
        )

    def _create_authentication_header(self, username):
        return 'SLS {0}'.format(base64.b64encode(username.encode('utf-8')).decode('utf-8'))

    def test_get_tokens_success(self):
        anna = self._create_user(self.test_username, '123456')
        # create a couple of capabilities
        capability_a = self._create_capability('token_management', [['GET', '/v1/o/tokens/']], default=False)
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability_a)
        self._create_test_token(anna, application)
        response = self.client.get(
            reverse('token_management:token-list'),
            headers={
                'authorization': self._create_authorization_header(
                    application.client_id, application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()
        expected = [
            {
                # can't predict the id in this case
                'id': result[0]['id'],
                'user': anna.id,
                'application': {
                    'id': application.id,
                    'name': 'an app',
                    'logo_uri': '',
                    'tos_uri': '',
                    'policy_uri': '',
                    'contacts': '',
                },
            }
        ]
        self.assertEqual(result, expected)

        # Check tokens endpoint doesn't return expired
        application2 = self._create_application(
            'an expired app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
            user=anna,
        )
        DataAccessGrant.objects.update_or_create(
            beneficiary=anna, application=application2, expiration_date=date.today() - timedelta(days=1)
        )
        response = self.client.get(
            '/v1/o/tokens/',
            headers={
                'authorization': self._create_authorization_header(
                    application.client_id, application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()
        expected = [
            {
                'id': result[0]['id'],
                'user': anna.id,
                'application': {
                    'id': application.id,
                    'name': 'an app',
                    'logo_uri': '',
                    'tos_uri': '',
                    'policy_uri': '',
                    'contacts': '',
                },
            }
        ]
        self.assertEqual(result, expected)

    def test_get_tokens_on_inactive_app(self):
        anna = self._create_user(self.test_username, '123456')
        # create a couple of capabilities
        capability_a = self._create_capability('token_management', [['GET', '/v1/o/tokens/']], default=False)
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability_a)
        application.active = False
        application.save()
        # create token in self._create_test_token will check app.active for access control
        with self.assertRaises(Exception) as e:
            self._create_test_token(anna, application)

        msg_expected = 'invalid_client'
        err_msg = str(e.exception)
        found = True
        index = -1
        try:
            index = err_msg.index(msg_expected)
        except ValueError:
            found = False
        self.assertTrue(index >= 0)
        self.assertTrue(found)

        application.active = True
        application.save()

    def test_delete_token_success(self):
        anna = self._create_user(self.test_username, '123456', fhir_id_v2='19990000000002', fhir_id_v3='39990000000002')
        bob = self._create_user(
            'bob',
            '123456',
            fhir_id_v2='19990000000001',
            fhir_id_v3=None,
            user_hicn_hash='86228a57f37efea543f4f370f96f1dbf01c3e3129041dba3ea4367545507c6e7',
            user_mbi='1SA0A00AA02',
        )
        # create a couple of capabilities
        capability_a = self._create_capability('token_management', [['DELETE', r'/v1/o/tokens/\d+/']], default=False)
        # create an application and add capabilities
        anna_application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        anna_application.scope.add(capability_a)
        bob_application = self._create_application(
            'another app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_PUBLIC,
            redirect_uris='http://example.it',
            user=anna_application.user,
        )
        bob_application.scope.add(capability_a)
        anna_token = self._create_test_token(anna, bob_application)

        self.assertTrue(
            DataAccessGrant.objects.filter(
                beneficiary=anna,
                application=bob_application,
            ).exists()
        )

        # This assertion is incorrectly crafted - it actually requires a local server started
        # so that the fhir fetch data is called and hence generate cert file not found error.
        # 20251120 This test is now gated on a variable; if the variable does not exist, or
        # is not set, the test will run. This is the desired behavior.
        if os.getenv('RUNNING_IN_LOCAL_STACK', None) != 'true':
            with self.assertRaisesRegex(OSError, 'Could not find the TLS certificate file'):
                response = self.client.get('/v1/fhir/Patient', headers={'authorization': 'Bearer ' + anna_token.token})

        bob_tkn = self._create_test_token(bob, bob_application)
        self.assertTrue(
            DataAccessGrant.objects.filter(
                beneficiary=bob,
                application=bob_application,
            ).exists()
        )

        response = self.client.get(
            reverse('token_management:token-list'),
            headers={
                'authorization': self._create_authorization_header(
                    anna_application.client_id, anna_application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        grant_list = response.json()
        self.assertEqual(1, len(grant_list))
        http_authz = self._create_authorization_header(anna_application.client_id, anna_application.client_secret_plain)
        http_authn = self._create_authentication_header(self.test_uuid)
        response = self.client.delete(
            reverse('token_management:token-detail', args=[grant_list[0]['id']]),
            headers={'authorization': http_authz, 'x-authentication': http_authn},
        )
        self.assertEqual(response.status_code, 204)
        url_1 = reverse('token_management:token-detail', args=[grant_list[0]['id']])
        http_authz = self._create_authorization_header(anna_application.client_id, anna_application.client_secret_plain)
        http_authn = self._create_authentication_header(self.test_uuid)
        failed_response = self.client.delete(
            url_1, headers={'authorization': http_authz, 'x-authentication': http_authn}
        )
        self.assertEqual(failed_response.status_code, 404)
        response = self.client.get('/v1/fhir/Patient', headers={'authorization': 'Bearer ' + anna_token.token})
        self.assertEqual(response.status_code, 401)

        self.assertFalse(
            DataAccessGrant.objects.filter(
                beneficiary=anna,
                application=anna_application,
            ).exists()
        )

        # Post Django 2.2:  An OSError exception is expected when trying to reach the
        #                   backend FHIR server and proves authentication worked.
        if os.getenv('RUNNING_IN_LOCAL_STACK', None) != 'true':
            with self.assertRaisesRegex(OSError, 'Could not find the TLS certificate file'):
                response = self.client.get('/v1/fhir/Patient', headers={'authorization': 'Bearer ' + bob_tkn.token})

        next_tkn = self._create_test_token(anna, anna_application)

        # Post Django 2.2:  An OSError exception is expected when trying to reach the
        #                   backend FHIR server and proves authentication worked.
        if os.getenv('RUNNING_IN_LOCAL_STACK', None) != 'true':
            with self.assertRaisesRegex(OSError, 'Could not find the TLS certificate file'):
                response = self.client.get(
                    '/v1/fhir/Patient',
                    headers={'authorization': 'Bearer ' + next_tkn.token},
                )

        # self.assertEqual(next_tkn.token, tkn.token)
        self.assertTrue(
            DataAccessGrant.objects.filter(
                beneficiary=anna,
                application=anna_application,
            ).exists()
        )

    def test_create_token_fail(self):
        self._create_user(self.test_username, '123456')

        # create a couple of capabilities
        capability_a = self._create_capability('token_management', [['POST', '/v1/o/tokens/']], default=False)
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability_a)
        response = self.client.post(
            reverse('token_management:token-list'),
            headers={
                'authorization': self._create_authorization_header(
                    application.client_id, application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        self.assertEqual(response.status_code, 405)

    def test_update_token_fail(self):
        anna = self._create_user(self.test_username, '123456')
        # create a couple of capabilities
        capability_a = self._create_capability('token_management', [['PUT', r'/v1/o/tokens/\d+/']], default=False)
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability_a)
        tkn = self._create_test_token(anna, application)
        response = self.client.put(
            reverse('token_management:token-detail', args=[tkn.pk]),
            headers={
                'authorization': self._create_authorization_header(
                    application.client_id, application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        self.assertEqual(response.status_code, 405)

    def test_unauthorized_fail(self):
        anna = self._create_user(self.test_username, '123456')
        # create a couple of capabilities
        self._create_capability('token_management', [['GET', '/v1/o/tokens/']], default=False)
        capability = self._create_capability('test', [], default=True)
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris='http://example.it',
        )
        application.scope.add(capability)
        self._create_test_token(anna, application)

        response = self.client.get(
            reverse('token_management:token-list'),
            headers={
                'authorization': self._create_authorization_header(
                    application.client_id, application.client_secret_plain
                ),
                'x-authentication': self._create_authentication_header(self.test_uuid),
            },
        )
        self.assertEqual(response.status_code, 403)
