import base64
import json
import uuid
from datetime import datetime
from http import HTTPStatus
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
import pytz
from dateutil.relativedelta import relativedelta
from django.db.models import Q
from django.http import HttpRequest
from django.test import Client
from django.urls import reverse
from oauth2_provider.models import get_access_token_model, get_refresh_token_model
from oauthlib.oauth2.rfc6749.errors import AccessDeniedError as AccessDeniedTokenCustomError
from waffle.testutils import override_switch

from apps.authorization.models import ArchivedDataAccessGrant, DataAccessGrant
from apps.constants import (
    CODE_CHALLENGE_METHOD_S256,
    EOB_SCOPE,
    PATIENT_SCOPE,
    TEST_APP_CLIENT_ID,
    TEST_APP_CLIENT_SECRET,
)
from apps.dot_ext.constants import (
    APPLICATION_HAS_CLIENT_CREDENTIALS_ENABLED_NON_CLIENT_CREDENTIALS_AUTH_CALL_MADE,
    AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
    CLIENT_CREDENTIALS_TYPE,
)
from apps.dot_ext.models import Application, ArchivedToken
from apps.dot_ext.utils import create_authorization_header, tkn_checksum
from apps.dot_ext.views import AuthorizationView, TokenView
from apps.fhir.bluebutton.models import Crosswalk
from apps.fhir.server.authentication import MatchFhirIdErrorType, MatchFhirIdLookupType, MatchFhirIdResult
from apps.mymedicare_cb.tests.test_models import search_fhir_id_by_identifier_side_effect
from apps.test import BaseApiTest
from apps.versions import Versions

AccessToken = get_access_token_model()
RefreshToken = get_refresh_token_model()


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestAuthorizationView(BaseApiTest):
    def _create_authorization_header(self, client_id, client_secret):
        return 'Basic {0}'.format(
            base64.b64encode('{0}:{1}'.format(client_id, client_secret).encode('utf-8')).decode('utf-8')
        )

    def _add_pkce_defaults(self, payload):
        auth_payload = dict(payload)
        auth_payload.setdefault('state', '0123456789abcdef')
        auth_payload.setdefault('code_challenge', 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo')
        auth_payload.setdefault('code_challenge_method', CODE_CHALLENGE_METHOD_S256)
        return auth_payload

    def test_post_with_valid_non_standard_scheme_granttype_authcode_clienttype_public(self):
        # Test with application setup as grant_type=authorization_code and client_type=public
        redirect_uri = 'com.custom.bluebutton://example.it'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_PUBLIC,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'

        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.get('/v1/o/authorize', data=self._add_pkce_defaults(payload))
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.post(response['Location'], data=payload)

        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        # Test that using a BAD code_verifier has a bad request response
        token_request_data.update({'code_verifier': 'test1234567bad9verifier23456789123456789123456789'})
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 400)

        # Test that using a GOOD code_verifier is successful
        token_request_data.update({'code_verifier': 'test123456789123456789123456789123456789123456789'})
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 200)

        # Test 2nd access token request is unauthorized
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 400)

    def test_post_with_invalid_non_standard_scheme_granttype_authcode_clienttype_public(self):
        redirect_uri = 'com.custom.bluebutton://example.it'
        bad_redirect_uri = 'com.custom.bad://example.it'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_PUBLIC,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': bad_redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.assertEqual(response.status_code, 400)

    def test_post_with_valid_non_standard_scheme_granttype_authcode_clienttype_confidential(self):
        # Test with application setup as grant_type=authorization_code and client_type=confidential
        redirect_uri = 'com.custom.bluebutton://example.it'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'

        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.get('/v1/o/authorize', data=self._add_pkce_defaults(payload))
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.post(response['Location'], data=payload)

        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        # Test that request is bad request WITH OUT the client_secret.
        token_request_data.update({'code_verifier': 'test123456789123456789123456789123456789123456789'})
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

        # Setup application's client_secret
        token_request_data.update({'client_secret': application.client_secret_plain})

        # Test that using a BAD code_verifier has a bad request response
        token_request_data.update({'code_verifier': 'test1234567bad9verifier23456789123456789123456789'})
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 400)

        # Test that request is successful WITH the client_secret and GOOD code_verifier
        token_request_data.update({'code_verifier': 'test123456789123456789123456789123456789123456789'})
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 200)

        # Test 2nd access token request is unauthorized
        response = self.client.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 400)

    def test_post_with_invalid_non_standard_scheme_granttype_authcode_clienttype_confidential(self):
        # Test with application setup as grant_type=authorization_code and client_type=confidential
        redirect_uri = 'com.custom.bluebutton://example.it'
        bad_redirect_uri = 'com.custom.bad://example.it'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': bad_redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.assertEqual(response.status_code, 400)

    @override_switch('v3_endpoints', active=True)
    def test_refresh_token(self):
        redirect_uri = 'http://localhost'
        # create a user
        user = self._create_user('anna', '123456')
        crosswalk = Crosswalk.objects.get(user=user)

        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post(f'/v{Versions.V2}/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        body = urlencode(refresh_request_data)

        # BB2-4294: Null out fhir_id_v2, then run a refresh token call, make sure fhir_id_v2 is then populated
        # Update fhir_id_v3 to a random value to make sure it is updated
        crosswalk.fhir_id_v2 = None
        crosswalk.fhir_id_v3 = 'randomvalue'
        crosswalk.save()

        with patch(
            'apps.fhir.server.authentication.search_fhir_id_by_identifier',
            side_effect=search_fhir_id_by_identifier_side_effect,
        ):
            response = self.client.post(
                reverse('oauth2_provider:token'), data=body, content_type='application/x-www-form-urlencoded'
            )

        # refresh crosswalk to see if it was properly updated
        crosswalk.refresh_from_db()

        self.assertEqual(crosswalk.fhir_id_v2, '-20140000008325')
        self.assertEqual(crosswalk.fhir_id_v3, '-30250000008325')
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.json()['access_token'], tkn)

    def test_refresh_with_expired_token(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']
        at = AccessToken.objects.get(token_checksum=tkn_checksum(tkn))
        at.delete()
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        self.assertEqual(response.status_code, 400)

    def test_refresh_13_month_with_expired_grant(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']
        at = AccessToken.objects.get(token_checksum=tkn_checksum(tkn))
        dag = DataAccessGrant.objects.get(beneficiary=at.user, application=application)
        dag.expiration_date = datetime.now().replace(tzinfo=pytz.UTC) + relativedelta(months=-1)
        dag.save()
        at.delete()
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        self.assertEqual(response.status_code, HTTPStatus.UNAUTHORIZED)

    def test_refresh_with_one_time_access_retrieve_app_using_refresh_token(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']
        at = AccessToken.objects.get(token_checksum=tkn_checksum(tkn))
        at.delete()
        # request refresh token without passing client_id
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        self.assertEqual(response.status_code, 401)

    def test_refresh_with_one_time_access_retrieve_app_from_auth_header(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']
        at = AccessToken.objects.get(token_checksum=tkn_checksum(tkn))
        at.delete()
        # request refresh token without passing client_id
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
        }
        auth = self._create_authorization_header(application.client_id, application.client_secret_plain)
        response = self.client.post(
            reverse('oauth2_provider:token'),
            data=refresh_request_data,
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(response.status_code, 400)

    @override_switch('v3_endpoints', active=True)
    def test_refresh_token_with_scope_parameter_valid_request(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')

        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with two scopes selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a capability-b'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        # Add the scope parameter to the token request to only request a subset of the originally authorized scopes
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post(f'/v{Versions.V2}/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        refresh_tkn = response.json()['refresh_token']
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'scope': 'capability-a',
        }
        body = urlencode(refresh_request_data)

        with patch(
            'apps.fhir.server.authentication.search_fhir_id_by_identifier',
            side_effect=search_fhir_id_by_identifier_side_effect,
        ):
            response = self.client.post(
                reverse('oauth2_provider:token'), data=body, content_type='application/x-www-form-urlencoded'
            )

        assert response.status_code == HTTPStatus.OK
        assert response.json()['scope'] == 'capability-a'

    @override_switch('v3_endpoints', active=True)
    def test_refresh_token_with_scope_parameter_invalid_request(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')

        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with two scopes selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a', 'capability-b'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        # Add the scope parameter to the token request to only request a subset of the originally authorized scopes
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post(f'/v{Versions.V2}/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, HTTPStatus.OK)

        refresh_tkn = response.json()['refresh_token']
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'scope': 'capability-c',
        }
        body = urlencode(refresh_request_data)

        with patch(
            'apps.fhir.server.authentication.search_fhir_id_by_identifier',
            side_effect=search_fhir_id_by_identifier_side_effect,
        ):
            response = self.client.post(
                reverse('oauth2_provider:token'), data=body, content_type='application/x-www-form-urlencoded'
            )

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json()['error'] == 'invalid_scope'

    def test_dag_expiration_exists(self):
        redirect_uri = 'http://localhost'

        # create a user
        user = self._create_user('anna', '123456')

        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
            data_access_type='THIRTEEN_MONTH',
        )
        capability_a = self._create_capability('Capability A', [])
        application.scope.add(capability_a)

        # create a data access grant
        expiration_date = datetime.now() + relativedelta(months=+13)
        dag = DataAccessGrant(beneficiary=user, application=application, expiration_date=expiration_date)
        dag.save()

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()

        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        tkn = response.json()
        dag.refresh_from_db()
        token_expiration = datetime.strptime(tkn['access_grant_expiration'], '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=pytz.UTC
        )
        dag_expiration = dag.expiration_date
        if dag_expiration.tzinfo is None:
            dag_expiration = dag_expiration.replace(tzinfo=pytz.UTC)
        else:
            dag_expiration = dag_expiration.astimezone(pytz.UTC)
        self.assertLessEqual(
            abs((token_expiration - dag_expiration).total_seconds()),
            60,
        )

    def test_revoke_endpoint(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # extract token and use it to make a revoke request
        tkn = response.json()['access_token']
        revoke_request_data = (
            f'token={tkn}&client_id={application.client_id}&client_secret={application.client_secret_plain}'
        )
        content_type = 'application/x-www-form-urlencoded'
        c = Client()
        rev_response = c.post('/v1/o/revoke/', data=revoke_request_data, content_type=content_type)
        self.assertEqual(rev_response.status_code, 200)
        # check DAG deletion
        dags_count = DataAccessGrant.objects.count()
        self.assertEqual(dags_count, 0)
        # check token deletion
        tkn_count = AccessToken.objects.filter(token=tkn).count()
        self.assertEqual(tkn_count, 0)

    def test_refresh_with_revoked_token(self):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        revoke_request_data = {
            'token': tkn,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        rev_response = c.post('/v1/o/revoke_token/', data=revoke_request_data)
        self.assertEqual(rev_response.status_code, 200)
        archived_token = ArchivedToken.objects.get(token=tkn)
        self.assertEqual(application.id, archived_token.application.id)
        self.assertEqual(tkn, archived_token.token)
        refresh_tkn = response.json()['refresh_token']
        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        response = self.client.post(reverse('oauth2_provider:token'), data=refresh_request_data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.content, b'{"error": "invalid_grant"}')

    def test_application_delete_after_auth(self):
        # Test that there are no errors with cascading deletes
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']

        # Test for cascading constraint errors.
        application_pk = application.pk
        application.delete()
        # Test related objects are deleted
        self.assertFalse(AccessToken.objects.filter(token=tkn).exists())
        self.assertTrue(ArchivedToken.objects.filter(token=tkn).exists())
        self.assertFalse(RefreshToken.objects.filter(token=refresh_tkn).exists())
        self.assertFalse(DataAccessGrant.objects.filter(application__pk=application_pk).exists())
        self.assertTrue(ArchivedDataAccessGrant.objects.filter(application__pk=application_pk).exists())

    def test_user_delete_after_auth(self):
        # Test that there are no errors with cascading deletes
        redirect_uri = 'http://localhost'
        # create a user
        user = self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        refresh_tkn = response.json()['refresh_token']

        # Test for cascading constraint errors.
        user_pk = user.pk
        user.delete()
        # Test related objects are deleted
        self.assertFalse(AccessToken.objects.filter(token=tkn).exists())
        self.assertTrue(ArchivedToken.objects.filter(token=tkn).exists())
        self.assertFalse(RefreshToken.objects.filter(token=refresh_tkn).exists())
        self.assertFalse(DataAccessGrant.objects.filter(beneficiary__pk=user_pk).exists())
        self.assertTrue(ArchivedDataAccessGrant.objects.filter(beneficiary__pk=user_pk).exists())

    def test_revoked_token_on_inactive_app(self):
        """
        BB2-149:
        adapted from existing token revoke test
        to test revoke on an inactive app
        """
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        revoke_request_data = {
            'token': tkn,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        # set app to inactive before revoke
        application.active = False
        application.save()

        msg_expected = 'Application is not active or does not exist.'
        response = c.post('/v1/o/revoke_token/', data=revoke_request_data)
        # assert FORBIDDEN and content json is expected message
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        content = json.loads(response.content.decode('utf-8'))
        self.assertEqual(content['description'], msg_expected)

        # revert app to active in case not to impact other tests
        application.active = True
        application.save()

    def test_introspect_token_on_inactive_app(self):
        """
        BB2-149:
        adapted from token auth test but test token introspect on a inactive app,
        403 customized permission denied message expected.
        """
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        capability_introspect = self._create_capability('introspection', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b, capability_introspect)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a', 'capability-b', 'introspection'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post('/v1/o/token/', data=token_request_data)
        self.assertEqual(response.status_code, 200)
        # Now we have a token and refresh token
        tkn = response.json()['access_token']
        introspect_request_data = {
            'token': tkn,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }

        auth_headers = {'Authorization': 'Bearer %s' % tkn}

        # set app to inactive before introspect
        application.active = False
        application.save()

        msg_expected = 'invalid_client'
        response = c.post('/v1/o/introspect/', data=introspect_request_data, **auth_headers)
        self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
        content = json.loads(response.content.decode('utf-8'))
        self.assertEqual(content['error'], msg_expected)

        # revert app to active in case not to impact other tests
        application.active = True
        application.save()

    def test_v1_token_endpoint_with_trailing_slash(self):
        self._execute_token_endpoint('/v1/o/token/')

    def test_v1_token_endpoint_without_trailing_slash(self):
        self._execute_token_endpoint('/v1/o/token')

    def test_v2_token_endpoint_with_trailing_slash(self):
        self._execute_token_endpoint('/v2/o/token/')

    def test_v2_token_endpoint_without_trailing_slash(self):
        self._execute_token_endpoint('/v2/o/token')

    @override_switch('v3_endpoints', active=True)
    def test_v3_token_endpoint_with_trailing_slash(self):
        self._execute_token_endpoint('/v3/o/token/')

    @override_switch('v3_endpoints', active=True)
    def test_v3_token_endpoint_without_trailing_slash(self):
        self._execute_token_endpoint('/v3/o/token')

    def _execute_token_endpoint(self, token_path):
        redirect_uri = 'http://localhost'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.client.logout()
        self.assertEqual(response.status_code, 302)
        # now extract the authorization code and use it to request an access_token
        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()
        response = c.post(token_path, data=token_request_data)
        self.assertEqual(response.status_code, 200)

    @patch('apps.dot_ext.views.authorization.get_user_model')
    @patch('apps.dot_ext.views.authorization.get_application_model')
    @patch('apps.dot_ext.views.authorization.get_waffle_flag_model')
    def test_permission_denied_raised_for_authorize_app_not_in_flag(
        self, mock_get_flag_model, mock_get_application_model, mock_get_user_model
    ):
        # Unit test to show that we will raise an AccessDeniedTokenCustomError
        # when the validate_v3_authorization_request of AuthorizationView function is called
        # when the v3_early_adopter flag is not active for an application_user
        # set up a fake request
        # TODO: When we enable v3 endpoints for all applications, remove this test
        query_params = urlencode({'client_id': 'FAKE_CLIENT_ID'})
        request = HttpRequest()
        request.META['QUERY_STRING'] = query_params

        # Mock the required objects/queries around flag/application/user
        fake_flag = MagicMock()
        fake_flag.id = 123
        fake_flag.name = 'v3_early_adopter'
        fake_flag.is_active_for_user.return_value = False
        mock_get_flag_model.return_value.get.return_value = fake_flag

        fake_application = MagicMock()
        fake_application.id = 42
        fake_application.user_id = 999
        fake_application.name = 'TestApp'
        mock_manager_app = MagicMock()
        mock_manager_app.get.return_value = fake_application
        mock_get_application_model.return_value.objects = mock_manager_app

        fake_user = MagicMock()
        fake_user.id = 999
        mock_manager_user = MagicMock()
        mock_manager_user.get.return_value = fake_user
        mock_get_user_model.return_value.objects = mock_manager_user

        # Create an instance of the view
        view_instance = AuthorizationView()
        view_instance.request = request
        view_instance.application = fake_application

        with self.assertRaises(AccessDeniedTokenCustomError):
            view_instance.validate_v3_authorization_request()

    @patch('apps.dot_ext.views.authorization.get_user_model')
    @patch('apps.dot_ext.views.authorization.get_application_model')
    @patch('apps.dot_ext.views.authorization.get_refresh_token_model')
    @patch('apps.dot_ext.views.authorization.get_waffle_flag_model')
    def test_permission_denied_raised_for_refresh_token_app_not_in_flag(
        self, mock_get_flag_model, mock_get_refresh_token_model, mock_get_application_model, mock_get_user_model
    ):
        # BB2-4250Unit test to show that we will raise an PermissionDenied
        # when the validate_v3_token_call of TokenView function is called
        # when the v3_early_adopter flag is not active for an application_user
        # TODO: When we enable v3 endpoints for all applications, remove this test
        token_value = 'FAKE_REFRESH_TOKEN'
        body = urlencode({'refresh_token': token_value}).encode('utf-8')
        request = HttpRequest()
        request._body = body

        # Mock the required objects/queries around flag/refresh_token/application/user
        fake_flag = MagicMock()
        fake_flag.id = 123
        fake_flag.name = 'v3_early_adopter'
        fake_flag.is_active_for_user.return_value = False
        mock_get_flag_model.return_value.get.return_value = fake_flag

        fake_refresh_token = MagicMock()
        fake_refresh_token.token = token_value
        fake_refresh_token.application_id = 42
        mock_manager_refresh = MagicMock()
        mock_manager_refresh.get.return_value = fake_refresh_token
        mock_get_refresh_token_model.return_value.objects = mock_manager_refresh

        fake_application = MagicMock()
        fake_application.id = 42
        fake_application.user_id = 999
        fake_application.name = 'TestApp'
        mock_manager_app = MagicMock()
        mock_manager_app.get.return_value = fake_application
        mock_get_application_model.return_value.objects = mock_manager_app

        fake_user = MagicMock()
        fake_user.id = 999
        mock_manager_user = MagicMock()
        mock_manager_user.get.return_value = fake_user
        mock_get_user_model.return_value.objects = mock_manager_user

        # Create an instance of the view
        view_instance = TokenView()

        with self.assertRaises(AccessDeniedTokenCustomError):
            view_instance._validate_v3_token_call(request)

    def test_cancel_button_clicked_flow_thirteen_month_data_access_type(self):
        """
        BB2-4270:
        Ensure that when the cancel button is clicked on the authorization page (sets allow = False)
        That we do not delete the associated data_access_grant, access_token, and refresh_token
        """
        redirect_uri = 'http://localhost'
        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'
        # create a user
        self._create_user('anna', '123456')
        capability_patient = self._create_capability('patient/Patient.rs', [])
        capability_profile = self._create_capability('profile', [])
        capability_eob = self._create_capability('patient/ExplanationOfBenefit.rs', [])
        capability_coverage = self._create_capability('profile', [])

        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )

        application.scope.add(capability_patient, capability_profile, capability_eob, capability_coverage)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            # 'scope': ['patient/Patient.rs', 'profile', 'patient/Coverage.rs', 'patient/ExplanationOfBenefit.rs'],
            'scope': ['patient/Patient.rs profile patient/Coverage.rs patient/ExplanationOfBenefit.rs'],
            'expires_in': 86400,
            'allow': False,
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.assertEqual(response.status_code, 302)

        query_dict = parse_qs(urlparse(response['Location']).query)

        assert query_dict.get('error')[0] == 'access_denied'
        # Ensure that the function that deletes data_access_grant and tokens was not called
        # even though the allow parameter is false
        with patch('apps.dot_ext.utils.remove_application_user_pair_tokens_data_access') as mock_remove_dag_and_tokens:
            assert not mock_remove_dag_and_tokens.called

    def test_cancel_button_clicked_flow_one_time_data_access_type(self):
        """
        BB2-4270:
        Ensure that when the cancel button is clicked on the authorization page (sets allow = False)
        That we do not delete the associated data_access_grant, access_token, and refresh_token
        """
        redirect_uri = 'http://localhost'
        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'
        # create a user
        self._create_user('anna', '123456')
        capability_patient = self._create_capability('patient/Patient.rs', [])
        capability_profile = self._create_capability('profile', [])
        capability_eob = self._create_capability('patient/ExplanationOfBenefit.rs', [])
        capability_coverage = self._create_capability('profile', [])

        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            data_access_type='ONE_TIME',
            redirect_uris=redirect_uri,
        )

        application.scope.add(capability_patient, capability_profile, capability_eob, capability_coverage)
        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            # 'scope': ['patient/Patient.rs', 'profile', 'patient/Coverage.rs', 'patient/ExplanationOfBenefit.rs'],
            'scope': ['profile patient/Coverage.rs patient/ExplanationOfBenefit.rs'],
            'expires_in': 86400,
            'allow': False,
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.post(reverse('oauth2_provider:authorize'), data=self._add_pkce_defaults(payload))
        self.assertEqual(response.status_code, 302)

        query_dict = parse_qs(urlparse(response['Location']).query)

        assert query_dict.get('error')[0] == 'access_denied'
        # Ensure that the function that deletes data_access_grant and tokens was not called
        # even though the allow parameter is false
        with patch('apps.dot_ext.utils.remove_application_user_pair_tokens_data_access') as mock_remove_dag_and_tokens:
            assert not mock_remove_dag_and_tokens.called

    def test_invalid_uuid_authorize_call(self):
        """BB2-4326: Ensure a 404 is thrown if a non-UUID is passed to an authorize endpoint"""
        auth_uri_v1 = reverse('oauth2_provider:authorize-instance', args=['jolokia'])
        auth_uri_v2 = reverse('oauth2_provider_v2:authorize-instance-v2', args=['jolokia'])
        auth_uri_v3 = reverse('oauth2_provider_v3:authorize-instance-v3', args=['jolokia'])

        response_v1 = self.client.get(auth_uri_v1)
        response_v2 = self.client.get(auth_uri_v2)
        response_v3 = self.client.get(auth_uri_v3)

        assert response_v1.status_code == HTTPStatus.NOT_FOUND
        assert response_v2.status_code == HTTPStatus.NOT_FOUND
        assert response_v3.status_code == HTTPStatus.NOT_FOUND

    @override_switch('v3_endpoints', active=True)
    def test_valid_uuid_authorize_call(self):
        """BB2-4326: Ensure a 302 is thrown if a valid UUID is passed to an authorize endpoint"""
        app = self._create_application('an app')
        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'
        query_data = {
            'client_id': app.client_id,
            'response_type': 'code',
            'redirect_uri': 'http://localhost',
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
            'scope': 'patient/Patient.read',
        }
        auth_uri_v1 = reverse('oauth2_provider:authorize-instance', args=[uuid.uuid4()])
        auth_uri_v2 = reverse('oauth2_provider_v2:authorize-instance-v2', args=[uuid.uuid4()])
        auth_uri_v3 = reverse('oauth2_provider_v3:authorize-instance-v3', args=[uuid.uuid4()])

        response_v1 = self.client.get(auth_uri_v1, data=query_data)
        response_v2 = self.client.get(auth_uri_v2, data=query_data)
        response_v3 = self.client.get(auth_uri_v3, data=query_data)

        assert response_v1.status_code == HTTPStatus.FOUND
        assert response_v2.status_code == HTTPStatus.FOUND
        assert response_v3.status_code == HTTPStatus.FOUND

    @override_switch('v3_endpoints', active=True)
    def test_missing_code_challenge_returns_400(self):
        """Ensure a 400 is returned when code_challenge is missing from the authorize request."""
        app = self._create_application('an app')
        for version in Versions.latest_versions():
            auth_uri = f'/v{version}/o/authorize/'
            response = self.client.get(
                auth_uri,
                data={
                    'client_id': app.client_id,
                    'response_type': 'code',
                    'redirect_uri': 'http://localhost',
                    'state': '0123456789abcdef',
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                },
            )
            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
            self.assertIn('code_challenge', response.json()['message'])

    @override_switch('v3_endpoints', active=True)
    def test_missing_code_challenge_method_returns_400(self):
        """Ensure a 400 is returned when code_challenge_method is missing from the authorize request."""
        app = self._create_application('an app')
        for version in Versions.latest_versions():
            auth_uri = f'/v{version}/o/authorize/'
            response = self.client.get(
                auth_uri,
                data={
                    'client_id': app.client_id,
                    'response_type': 'code',
                    'redirect_uri': 'http://localhost',
                    'state': '0123456789abcdef',
                    'code_challenge': 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo',
                },
            )
            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
            self.assertIn('code_challenge_method', response.json()['message'])

    @override_switch('v3_endpoints', active=True)
    def test_invalid_code_challenge_method_returns_400(self):
        """Ensure a 400 is returned when code_challenge_method is not S256."""
        app = self._create_application('an app')
        for version in Versions.latest_versions():
            auth_uri = f'/v{version}/o/authorize/'
            response = self.client.get(
                auth_uri,
                data={
                    'client_id': app.client_id,
                    'response_type': 'code',
                    'redirect_uri': 'http://localhost',
                    'state': '0123456789abcdef',
                    'code_challenge': 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo',
                    'code_challenge_method': 'plain',
                },
            )
            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
            self.assertIn('must be S256', response.json()['error_description'])

    @override_switch('v3_endpoints', active=True)
    def test_missing_state_returns_400(self):
        """Ensure a 400 is returned when state is missing from the authorize request."""
        app = self._create_application('an app')
        for version in Versions.latest_versions():
            auth_uri = f'/v{version}/o/authorize/'
            response = self.client.get(
                auth_uri,
                data={
                    'client_id': app.client_id,
                    'response_type': 'code',
                    'redirect_uri': 'http://localhost',
                    'code_challenge': 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo',
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                },
            )
            self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
            self.assertIn('state', response.json()['message'])

    @patch(
        'apps.mymedicare_cb.models.match_fhir_id',
        return_value=(
            MatchFhirIdResult(
                error='Failure', error_type=MatchFhirIdErrorType.UPSTREAM, lookup_type=MatchFhirIdLookupType.MBI
            )
        ),
    )
    def test_failure_response_v1_refresh_token_flow_match_fhir_id_failure(self, mock_match_fhir):
        """During v1 refresh token flow, if we fail to retrieve the fhir_id for v2 from match_fhir_id,
        a 500 error should be thrown with a message of 'Failed to retrieve data from data source.'
        """
        # Test with application setup as grant_type=authorization_code and client_type=public
        redirect_uri = 'com.custom.bluebutton://example.it'
        # create a user
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        capability_b = self._create_capability('Capability B', [])
        # create an application and add capabilities
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_PUBLIC,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a, capability_b)

        # user logs in
        request = HttpRequest()
        self.client.login(request=request, username='anna', password='123456')

        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'

        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.get('/v1/o/authorize', data=self._add_pkce_defaults(payload))
        # post the authorization form with only one scope selected
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': ['capability-a'],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': code_challenge,
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }
        response = self.client.post(response['Location'], data=payload)

        self.assertEqual(response.status_code, 302)

        query_dict = parse_qs(urlparse(response['Location']).query)
        authorization_code = query_dict.pop('code')
        token_request_data = {
            'grant_type': 'authorization_code',
            'code': authorization_code,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
            'code_verifier': 'test123456789123456789123456789123456789123456789',
        }
        c = Client()

        response = c.post(reverse('oauth2_provider:token'), data=token_request_data)
        self.assertEqual(response.status_code, 200)

        # Now we have a token and refresh token
        refresh_tkn = response.json()['refresh_token']

        refresh_request_data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_tkn,
            'redirect_uri': redirect_uri,
            'client_id': application.client_id,
            'client_secret': application.client_secret_plain,
        }
        body = urlencode(refresh_request_data)

        # the below block is to ensure the request.session.version comes through as v1 in __get_and_update_user
        # version was coming through as v2 in this test even though the url contains v1
        session = self.client.session
        session['version'] = Versions.V1
        session.save()

        response = self.client.post(
            reverse('oauth2_provider:token'), data=body, content_type='application/x-www-form-urlencoded'
        )

        self.assertEqual(response.status_code, HTTPStatus.BAD_GATEWAY)
        self.assertEqual(response.json()['message'], 'Failed to retrieve data from data source.')

    @patch('apps.dot_ext.views.authorization.ProtectedCapability')
    def test_v3_sets_scopes_in_kwargs(self, mock_pc):
        """Ensure that for a AuthorizationView initialized for v3, that scopes are
        set correctly on the context when get_context_data is called, and that the
        ProtectedCapability query is called with the correct application filter.
        """
        scope_list = [PATIENT_SCOPE]
        mock_pc.objects.filter.return_value.values_list.return_value.distinct.return_value = scope_list

        requested_scopes = scope_list

        view = AuthorizationView(version=Versions.V3)
        mock_application = MagicMock()
        request = HttpRequest()
        request.session = {}
        request.beneficiary_name = 'Test A User'
        view.request = request
        view.application = mock_application

        mock_form = MagicMock()
        mock_form.initial = {}

        def mock_super_get_context_data(**kwargs):
            result = {'form': mock_form, 'scopes': requested_scopes}
            result.update(kwargs)
            return result

        with patch.object(
            AuthorizationView.__bases__[0],
            'get_context_data',
            side_effect=mock_super_get_context_data,
        ):
            context = view.get_context_data(scopes=requested_scopes)

        mock_pc.objects.filter.assert_called_once_with(Q(application=mock_application))
        assert context['scopes'] == scope_list
        assert context['beneficiary_name'] == 'Test A User'

    @patch('apps.dot_ext.views.authorization.ProtectedCapability')
    def test_v2_does_not_scopes_in_kwargs(self, mock_pc):
        """Ensure that for a AuthorizationView initialized for v2, that we do not run
        a query on ProtectedCapability
        """
        scope_list = [PATIENT_SCOPE]
        mock_pc.objects.filter.return_value.values_list.return_value.distinct.return_value = scope_list

        view = AuthorizationView(version=Versions.V2)
        mock_application = MagicMock()
        request = HttpRequest()
        request.session = {}
        view.request = request
        view.application = mock_application

        with patch.object(
            AuthorizationView.__bases__[0],
            'get_context_data',
            return_value={'form': MagicMock()},
        ):
            view.get_context_data()

        mock_pc.objects.filter.assert_not_called()

    @patch('apps.dot_ext.views.authorization.ProtectedCapability')
    def test_v3_form_scopes_are_intersection_of_app_and_requested(self, mock_pc):
        """Ensure that for a AuthorizationView initialized for v3, the scopes set on
        the form's initial data are the intersection of the application's scopes in
        the DB and the scopes requested by the OAuth client.
        """
        app_scopes_in_db = ['patient/Patient.rs', 'patient/Observation.rs', 'openid']

        requested_scopes = ['patient/Patient.rs', 'launch/patient', 'openid']

        # Expected intersection
        expected_scopes = set(app_scopes_in_db) & set(requested_scopes)
        # {'patient/Patient.rs', 'openid'}

        mock_pc.objects.filter.return_value.values_list.return_value.distinct.return_value = app_scopes_in_db

        view = AuthorizationView(version=Versions.V3)
        mock_application = MagicMock()
        request = HttpRequest()
        request.session = {}
        request.beneficiary_name = 'Test A User'
        view.request = request
        view.application = mock_application

        mock_form = MagicMock()
        mock_form.initial = {}

        def mock_super_get_context_data(**kwargs):
            result = {'form': mock_form, 'scopes': requested_scopes}
            result.update(kwargs)
            return result

        with patch.object(
            AuthorizationView.__bases__[0],
            'get_context_data',
            side_effect=mock_super_get_context_data,
        ):
            context = view.get_context_data(scopes=requested_scopes)

        mock_pc.objects.filter.assert_called_once_with(Q(application=mock_application))

        # Context scopes should be the intersection, not the full DB or requested list
        assert set(context['scopes']) == expected_scopes
        assert context['beneficiary_name'] == 'Test A User'

        # Form initial scope string should only contain intersected scopes
        form_scopes = set(context['form'].initial['scope'].split())
        assert form_scopes == expected_scopes

    @override_switch('v3_endpoints', active=True)
    def test_authorization_endpoint_across_versions_and_methods(self):
        """
        Ensure the authorize endpoint works across versions and methods.
        """
        redirect_uri = 'com.custom.bluebutton://example.it'
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.scope.add(capability_a)
        application.save()

        # TODO this doesn't seem to be necessary, but its in the other tests. why?
        # Seems to be that without being logged in, we get a redirect to
        # /mymedicare/login, which would I think then go to the medicare.gov login
        # screen. But why does the user being logged in to bluebutton bypass this?
        # TODO check that this is in fact the behavior and I didn't do anything else
        # to change the behavior
        # request = HttpRequest()
        # self.client.login(request=request, username='anna', password='123456')

        # TODO move to constant?
        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'

        # TODO pytest.mark.parameterize
        for method in ['get', 'post']:
            for version in Versions.supported_versions():
                payload = {
                    'client_id': application.client_id,
                    'response_type': 'code',
                    'redirect_uri': redirect_uri,
                    'code_challenge': code_challenge,
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                }
                # TODO this first request might not be necessary?
                response = (getattr(self.client, method))(f'/v{version}/o/authorize', data=payload)
                payload = {
                    'client_id': application.client_id,
                    'response_type': 'code',
                    'redirect_uri': redirect_uri,
                    'scope': ['capability-a'],
                    'expires_in': 86400,
                    'allow': True,
                    'state': '0123456789abcdef',
                    'code_challenge': code_challenge,
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                }
                response = (getattr(self.client, method))(response['Location'], data=payload)

                self.assertEqual(response.status_code, HTTPStatus.FOUND)
                self.assertTrue(response.url.startswith('/mymedicare/login'))

    @override_switch('v3_endpoints', active=True)
    def test_fail_when_app_only_allowed_client_credentials(self):
        """
        The authorization view should fail when an app is only allowed to use the
        client credentials flow.

        This means that a user going through an authorization code flow when the
        app is not allowed it will get an error before being shown the medicare.gov login page.
        """
        redirect_uri = 'com.custom.bluebutton://example.it'
        self._create_user('anna', '123456')
        capability_a = self._create_capability('Capability A', [])
        application = self._create_application(
            'an app',
            grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_type=Application.CLIENT_CONFIDENTIAL,
            redirect_uris=redirect_uri,
        )
        application.allowed_auth_type = CLIENT_CREDENTIALS_TYPE
        application.jwks_uri = 'https://example.it'
        application.scope.add(capability_a)
        application.save()

        # TODO same as above, is this necessary?
        # request = HttpRequest()
        # self.client.login(request=request, username='anna', password='123456')

        # TODO move to constant?
        code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'

        # TODO pytest.mark.parameterize
        for method in ['get', 'post']:
            for version in Versions.supported_versions():
                payload = {
                    'client_id': application.client_id,
                    'response_type': 'code',
                    'redirect_uri': redirect_uri,
                    'code_challenge': code_challenge,
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                }
                # TODO same as above, first request might not be necessary
                response = (getattr(self.client, method))(f'/v{version}/o/authorize', data=payload)
                payload = {
                    'client_id': application.client_id,
                    'response_type': 'code',
                    'redirect_uri': redirect_uri,
                    'scope': ['capability-a'],
                    'expires_in': 86400,
                    'allow': True,
                    'state': '0123456789abcdef',
                    'code_challenge': code_challenge,
                    'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
                }
                response = (getattr(self.client, method))(response['Location'], data=payload)

                self.assertEqual(response.status_code, HTTPStatus.FORBIDDEN)
                self.assertJSONEqual(
                    response.content,
                    {
                        'status_code': 403,
                        'message': APPLICATION_HAS_CLIENT_CREDENTIALS_ENABLED_NON_CLIENT_CREDENTIALS_AUTH_CALL_MADE.format(
                            application.name
                        ),
                    },
                )


@pytest.mark.parametrize(
    'scope, auth_url, enable_auditevents_switch_active, expected_message',
    [
        (
            'patient/Patient.rs patient/AuditEvent.rs',
            'oauth2_provider:authorize',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        ('patient/Patient.rs patient/AuditEvent.s', 'oauth2_provider:authorize', True, AUDIT_EVENT_SCOPE_ERROR_MESSAGE),
        ('patient/Patient.rs patient/AuditEvent.r', 'oauth2_provider:authorize', True, AUDIT_EVENT_SCOPE_ERROR_MESSAGE),
        (
            'patient/Patient.rs patient/AuditEvent.rs',
            'oauth2_provider_v2:authorize-v2',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        (
            'patient/Patient.rs patient/AuditEvent.s',
            'oauth2_provider_v2:authorize-v2',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        (
            'patient/Patient.rs patient/AuditEvent.r',
            'oauth2_provider_v2:authorize-v2',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        (
            'patient/Patient.rs patient/AuditEvent.rs',
            'oauth2_provider_v3:authorize-v3',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        (
            'patient/Patient.rs patient/AuditEvent.s',
            'oauth2_provider_v3:authorize-v3',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        (
            'patient/Patient.rs patient/AuditEvent.r',
            'oauth2_provider_v3:authorize-v3',
            True,
            AUDIT_EVENT_SCOPE_ERROR_MESSAGE,
        ),
        ('patient/Patient.rs patient/AuditEvent.rs', 'oauth2_provider:authorize', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.s', 'oauth2_provider:authorize', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.r', 'oauth2_provider:authorize', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.rs', 'oauth2_provider_v2:authorize-v2', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.s', 'oauth2_provider_v2:authorize-v2', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.r', 'oauth2_provider_v2:authorize-v2', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.rs', 'oauth2_provider_v3:authorize-v3', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.s', 'oauth2_provider_v3:authorize-v3', False, 'Invalid scopes.'),
        ('patient/Patient.rs patient/AuditEvent.r', 'oauth2_provider_v3:authorize-v3', False, 'Invalid scopes.'),
    ],
)
@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
@override_switch('v3_endpoints', active=True)
def test_failure_on_authorize_non_v3_with_audit_event_scope(
    create_application, scope, auth_url, enable_auditevents_switch_active, expected_message
):
    """Ensure a bad request 400 error, with message equal to Invalid scopes is raised
    when there is a v1, 2, or 3 auth request that includes any AuditEvent scope in the scopes param
    and regardless of if the enable_auditevents switch is true or false
    """
    with override_switch('enable_auditevents', active=enable_auditevents_switch_active):
        redirect_uri = 'http://localhost'

        # create an application via fixture
        application = create_application('an app')
        payload = {
            'client_id': application.client_id,
            'response_type': 'code',
            'redirect_uri': redirect_uri,
            'scope': [scope],
            'expires_in': 86400,
            'allow': True,
            'state': '0123456789abcdef',
            'code_challenge': 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo',
            'code_challenge_method': CODE_CHALLENGE_METHOD_S256,
        }

        response = Client().post(reverse(auth_url), data=payload)

        assert response.status_code == HTTPStatus.BAD_REQUEST
        assert response.json()['message'] == expected_message


@pytest.mark.integration
@pytest.mark.parametrize(
    'post_data, header, app_config, expected_result',
    [
        (  # Empty post body client secret + no header + empty DB client secret returns bad request
            {'client_secret': ''},
            '',
            # app configuration saving as an empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': '',
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        # Empty client secret in Basic header + no client secret in post body + empty DB client secret returns 400
        (
            {},
            create_authorization_header(TEST_APP_CLIENT_ID, ''),
            # app configuration saving as an empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': '',
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        # No post body client secret + no header + empty DB secret returns 400
        (
            {},
            '',
            # app configuration saving as an empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': '',
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        (  # Empty post body client secret + no header + non-empty DB client secret returns 400
            {'client_secret': ''},
            '',
            # app configuration saving as a non-empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        # Empty client secret in Basic header + no client secret in post body + non-empty DB client secret returns 400
        (
            {},
            create_authorization_header(TEST_APP_CLIENT_ID, ''),
            # app configuration saving as a non-empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        # No post body client secret + no header + empty DB secret returns 400
        (
            {},
            '',
            # app configuration saving as a non-empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret is empty or missing.',
            },
        ),
        # Valid client secret in post body + no header + non empty/valid DB secret returns 200
        (
            {'client_secret': TEST_APP_CLIENT_SECRET},
            '',
            # app configuration saving as a non-empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect passing
            {
                'status_code': HTTPStatus.OK,
                'message': 'access_token',
            },
        ),
        # No client secret in post body + valid header + non-empty/valid DB client secret returns 200
        (
            {},
            create_authorization_header(TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET),
            # app configuration saving as non empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect passing
            {
                'status_code': HTTPStatus.OK,
                'message': 'access_token',
            },
        ),
        # Valid header client secret + invalid client secret + non-empty/valid DB client secret in body produces a 400
        (
            {'client_secret': 'invalid-secret'},
            create_authorization_header(TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET),
            # app configuration saving as a non-empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret in Authorization header and POST body do not match.',
            },
        ),
        # Invalid header client secret + valid client secret + non-empty/valid DB client secret in body produces a 400
        (
            {'client_secret': TEST_APP_CLIENT_SECRET},
            create_authorization_header(TEST_APP_CLIENT_ID, 'invalid-secret'),
            # app configuration saving as non empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect a bad request
            {
                'status_code': HTTPStatus.BAD_REQUEST,
                'message': 'The client secret in Authorization header and POST body do not match.',
            },
        ),
        # No header + invalid client secret body + non-empty/valid DB client secret in body produces a 401
        (
            {'client_secret': 'invalid-secret'},
            '',
            # app configuration saving as non empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect unauthorized
            {
                'status_code': HTTPStatus.UNAUTHORIZED,
                'message': 'invalid_client',
            },
        ),
        # No post body client secret + invalid client secret header + non-empty DB client secret in body produces a 401
        (
            {},
            create_authorization_header(TEST_APP_CLIENT_ID, 'invalid-secret'),
            # app configuration saving as non empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect unauthorized
            {
                'status_code': HTTPStatus.UNAUTHORIZED,
                'message': 'invalid_client',
            },
        ),
        # Valid secret in BOTH header and body and valid db secret returns 200
        (
            {'client_secret': 'test-client-secret'},
            create_authorization_header(TEST_APP_CLIENT_ID, TEST_APP_CLIENT_SECRET),
            # app configuration saving as non empty client secret
            {
                'client_type': Application.CLIENT_CONFIDENTIAL,
                'client_secret': TEST_APP_CLIENT_SECRET,
            },
            # Expect passing
            {
                'status_code': HTTPStatus.OK,
                'message': 'access_token',
            },
        ),
        # No credentials and empty db client_secret but for public app produces 200
        (
            {},
            '',
            # app configuration saving as empty client secret
            {
                'client_type': Application.CLIENT_PUBLIC,
                'client_secret': '',
            },
            # Expect passing
            {
                'status_code': HTTPStatus.OK,
                'message': 'access_token',
            },
        ),
    ],
)
@override_switch('v3_endpoints', active=True)
def test_validate_symmetric_auth_client_secret(
    post_data, header, app_config, expected_result, create_auth_code, client
):
    """
    Ensure validate_symmetric_auth_client_secret function works properly by blocking empty or
    mismatched client_secrets
    """
    # Assign constants for the test
    redirect_uri = 'com.custom.bluebutton://example.it'
    client_id = TEST_APP_CLIENT_ID
    scope_name = EOB_SCOPE
    code_challenge = 'sZrievZsrYqxdnu2NVD603EiYBM18CuzZpwB-pOSZjo'
    code_verifier = 'test123456789123456789123456789123456789123456789'
    grant_type = 'authorization_code'
    auth_code = create_auth_code(
        client_secret=app_config['client_secret'],
        client_type=app_config['client_type'],
        redirect_uri=redirect_uri,
        client_id=client_id,
        scope_name=scope_name,
        code_challenge=code_challenge,
        grant_type=grant_type,
    )

    token_request_data = {
        'grant_type': grant_type,
        'code': auth_code,
        'redirect_uri': redirect_uri,
        'code_verifier': code_verifier,
        'scope': scope_name,
        'client_id': client_id,
    }
    token_request_data.update(post_data)
    response = client.post('/v3/o/token', data=token_request_data, HTTP_AUTHORIZATION=header)
    assert response.status_code == expected_result['status_code']
    assert expected_result['message'] in response.content.decode()
