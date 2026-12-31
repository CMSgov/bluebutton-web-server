import json
from http import HTTPStatus
from unittest import mock

# from oauth2_provider.compat import parse_qs, urlparse
from urllib.parse import parse_qs, urlparse

from django.core.management import call_command
from django.http import HttpRequest
from django.urls import reverse
from oauth2_provider.models import AccessToken, RefreshToken
from rest_framework.test import APIClient
from waffle.testutils import override_switch

from apps.authorization.models import ArchivedDataAccessGrant, DataAccessGrant
from apps.dot_ext.models import Application, ArchivedToken
from apps.dot_ext.utils import tkn_checksum
from apps.test import BaseApiTest


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestBeneficiaryDemographicScopesChanges(BaseApiTest):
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

        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)

        response.status_code
        content = json.loads(response.content.decode('utf-8'))
        token = AccessToken.objects.get(token_checksum=tkn_checksum(content['access_token']))
        refresh_token = content['refresh_token']
        response_scopes = sorted(content['scope'].split())
        access_token_scopes = sorted(token.scope.split())

        return token, refresh_token, response.status_code, response_scopes, access_token_scopes

    def _assertScopeResponse(self, scope, scopes_granted_access_token, response, content):
        # Assert expected response and content for scope vs. what is granted.
        if scope in scopes_granted_access_token:
            # Path is allowed by scopes.
            self.assertEqual(response.status_code, 200)
        else:
            # Path is NOT allowed by scopes.
            self.assertEqual(response.status_code, 403)

    @override_switch('require-scopes', active=True)
    @mock.patch('apps.dot_ext.views.authorization.get_and_update_from_refresh')
    def test_bene_demo_scopes_change(self, mock_get_and_update):
        """
        Test authorization related to different, beneficiary "share_demographic_scopes"
        choices made on subsequent authorizations.

        Test that previous access/refresh tokens are updated related to the
        beneficiary's sharing choice. Tokens should be deleted when the choices is to
        NOT share demographic scopes.
        """

        # Configure mocks
        mock_get_and_update.return_value = None

        call_command('create_blue_button_scopes')
        # create a user
        self._create_user('anna', '123456')

        # create an application and add some extra capabilities
        application = self._create_application(
            'an app', grant_type=Application.GRANT_AUTHORIZATION_CODE, redirect_uris='http://example.it'
        )

        # Give the app some additional scopes.
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        application.scope.add(capability_a, capability_b)

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        # Scopes lists for testing
        APPLICATION_SCOPES_FULL = [
            'patient/Patient.read',
            'profile',
            'patient/ExplanationOfBenefit.read',
            'patient/Coverage.read',
            'capability-a',
            'capability-b',
        ]
        APPLICATION_SCOPES_NON_DEMOGRAPHIC = [
            'patient/ExplanationOfBenefit.read',
            'patient/Coverage.read',
            'capability-a',
            'capability-b',
        ]

        # Setup request parameters for test case
        request_scopes = APPLICATION_SCOPES_FULL

        # Init API client for request calls
        client = APIClient()

        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': 'http://example.it',
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo',
            'code_challenge_method': 'S256',
        }

        request_scopes = APPLICATION_SCOPES_FULL
        # Scopes to be requested in the authorization request
        payload['scope'] = ' '.join(request_scopes)

        # ------ TEST #1: 1st authorization: Beneficiary authorizes to share demographic data. ------
        payload['share_demographic_scopes'] = True

        # Perform authorization request
        token_1, refresh_token_1, status_code, response_scopes, access_token_scopes = self._authorize_and_request_token(
            payload, application
        )

        # Assert auth request was successful
        self.assertEqual(status_code, HTTPStatus.OK)

        # Assert scope in response content
        self.assertEqual(response_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert scope in access token instance
        self.assertEqual(access_token_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_1.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # ------ TEST #2:  Test refresh of token_1
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_token_1,
            'redirect_uri': 'http://example.it',
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        content = json.loads(response.content.decode('utf-8'))

        # Assert successful
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Assert response scopes
        response_scopes = sorted(content['scope'].split())
        self.assertEqual(response_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert token scopes
        token = AccessToken.objects.get(token_checksum=tkn_checksum(content['access_token']))
        access_token_scopes = sorted(token.scope.split())
        self.assertEqual(access_token_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 2)
        self.assertEqual(ArchivedToken.objects.count(), 1)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 0)

        # ------ TEST #3:  3nd authorization: Beneficiary authorizes NOT to share demographic data. ------
        payload['share_demographic_scopes'] = False

        # Perform authorization request
        token_3, refresh_token_3, status_code, response_scopes, access_token_scopes = self._authorize_and_request_token(
            payload, application
        )

        # Assert auth request was successful
        self.assertEqual(status_code, 200)

        # Assert scope in response content
        self.assertEqual(response_scopes, sorted(APPLICATION_SCOPES_NON_DEMOGRAPHIC))

        # Assert scope in access token instance
        self.assertEqual(access_token_scopes, sorted(APPLICATION_SCOPES_NON_DEMOGRAPHIC))

        # Assert NO access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_3.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 1)
        self.assertEqual(ArchivedToken.objects.count(), 2)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 1)

        # ------ TEST #4:  Test token_1 from TEST #1 access to userinfo? Does it still have access? ------
        # Setup token in APIClient
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_1.token)

        # Test access to userinfo end point? NO ACCESS!
        response = client.get('/v1/connect/userinfo')
        content = json.loads(response.content)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(content.get('detail', None), 'Authentication credentials were not provided.')

        # ------ TEST #5:  Test token_1 from TEST #1 token refresh? NO ACCESS!
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_token_1,
            'redirect_uri': 'http://example.it',
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        content = json.loads(response.content)

        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertEqual(content.get('error', None), 'invalid_request')

        # ------ TEST #6: Beneficiary authorizes to share FULL demographic data again.. ------
        payload['share_demographic_scopes'] = True

        # Perform authorization request
        token_6, refresh_token_6, status_code, response_scopes, access_token_scopes = self._authorize_and_request_token(
            payload, application
        )

        # Assert auth request was successful
        self.assertEqual(status_code, HTTPStatus.OK)

        # Assert scope in response content
        self.assertEqual(response_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert scope in access token instance
        self.assertEqual(access_token_scopes, sorted(APPLICATION_SCOPES_FULL))

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_6.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # ------ TEST #7: Test token_3 from TEST #3 again. It should still have access, but no permission with status=403.

        # Setup token_3 in APIClient from previous step.
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_3.token)

        # Test access to userinfo end point?
        response = client.get('/v1/connect/userinfo')
        content = json.loads(response.content)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(content.get('detail', None), 'Authentication credentials were not provided.')

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 1)
        self.assertEqual(ArchivedToken.objects.count(), 3)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 1)

        # ------ TEST #8:  Beneficiary authorizes NOT to share demographic data, but application
        #                  does not exchange code for access_token. Test that token_3 has been removed.
        payload['share_demographic_scopes'] = False

        # Perform partial authorization request, with out application getting an access token.
        response = self.client.post(reverse('oauth2_provider:authorize'), data=payload)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        # Setup token_3 in APIClient from previous step. It should be removed now?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_3.token)

        # Test access to userinfo end point?
        response = client.get('/v1/connect/userinfo')
        content = json.loads(response.content)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(content.get('detail', None), 'Authentication credentials were not provided.')

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 0)
        self.assertEqual(RefreshToken.objects.count(), 0)
        self.assertEqual(ArchivedToken.objects.count(), 4)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 2)

        # ------ TEST #9: Beneficiary authorizes to share FULL demographic data, then chooses DENY on consent page ------
        payload['share_demographic_scopes'] = True

        # Perform authorization request
        token_9, refresh_token_9, status_code, response_scopes, access_token_scopes = self._authorize_and_request_token(
            payload, application
        )

        # Assert auth request was successful
        self.assertEqual(status_code, HTTPStatus.OK)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 1)
        self.assertEqual(ArchivedToken.objects.count(), 4)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 2)

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_9.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Beneficiary chooses the DENY button choice on consent page
        payload['allow'] = False

        # Perform partial authorization request, with out application getting an access token.
        response = self.client.post(reverse('oauth2_provider:authorize'), data=payload)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 1)
        self.assertEqual(ArchivedToken.objects.count(), 4)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 2)

        # Assert access to userinfo end point?
        # after BB2-4270, this will now work as the DAG/tokens are now not deleted
        # when the allow parameter is false
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_9.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # BB2-4270: Remove prior active tokens so tests below are not looking for multiple active tokens
        # which is an impossible state
        AccessToken.objects.filter(token=token_9).delete()
        RefreshToken.objects.filter(token=refresh_token_9).delete()

        # ------ TEST #10: Beneficiary shares FULL and application REQUIRES. Then APPLICATION changes to NOT required ------
        payload['share_demographic_scopes'] = True

        # Beneficiary chooses the ALLOW button choice on consent page
        payload['allow'] = True

        # Perform authorization request
        token_10, refresh_token_10, status_code, response_scopes, access_token_scopes = (
            self._authorize_and_request_token(payload, application)
        )

        # Assert auth request was successful
        self.assertEqual(status_code, HTTPStatus.OK)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 1)
        self.assertEqual(RefreshToken.objects.count(), 1)
        self.assertEqual(ArchivedToken.objects.count(), 5)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 2)

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_10.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.OK)

        # Application changes choice to require demographic scopes
        application.require_demographic_scopes = False
        application.save()

        # Perform partial authorization request, with out application getting an access token.
        response = self.client.post(reverse('oauth2_provider:authorize'), data=payload)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 0)
        self.assertEqual(RefreshToken.objects.count(), 0)
        self.assertEqual(ArchivedToken.objects.count(), 6)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 3)

        # Perform partial authorization request, with out application getting an access token.
        response = self.client.post(reverse('oauth2_provider:authorize'), data=payload)
        self.assertEqual(response.status_code, HTTPStatus.FOUND)

        # Verify token counts expected.
        self.assertEqual(AccessToken.objects.count(), 0)
        self.assertEqual(RefreshToken.objects.count(), 0)
        self.assertEqual(ArchivedToken.objects.count(), 6)

        # Verify grant counts expected.
        self.assertEqual(DataAccessGrant.objects.count(), 1)
        self.assertEqual(ArchivedDataAccessGrant.objects.count(), 4)

        # Assert access to userinfo end point?
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token_10.token)
        response = client.get('/v1/connect/userinfo')
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)
        self.assertEqual(content.get('detail', None), 'Authentication credentials were not provided.')
