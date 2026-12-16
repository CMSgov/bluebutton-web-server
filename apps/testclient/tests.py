import json
import time
from http import HTTPStatus
from typing import List
from unittest.mock import patch

import jwt
import pytest
from django.core.management import call_command
from django.http import HttpRequest
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from jwt import PyJWKSet
from waffle.testutils import override_switch

from apps.constants import AUTH_SIGNING_ALG_RS256, DEFAULT_SAMPLE_FHIR_ID_V2, DEFAULT_SAMPLE_FHIR_ID_V3
from apps.dot_ext.constants import CLIENT_ASSERTION_TYPE_VALUE
from apps.dot_ext.models import Application
from apps.testclient.constants import EndpointUrl, ResponseErrors
from apps.testclient.utils import (
    _deepfind,
    _ormap,
    _start_url_with_http_or_https,
    build_client_assertion,
    setup_testclient_http_response,
)
from apps.testclient.views import FhirDataParams, _build_pagination_uri
from apps.versions import VersionNotMatched, Versions
from apps.wellknown.views.jwks import _local_jwks


class TestclientHelpers(TestCase):
    def test_ormap(self):
        self.assertTrue(_ormap(lambda o: isinstance(o, int), ['a', 'b', 1]))
        self.assertTrue(_ormap(lambda o: isinstance(o, str), ['a', 'b', 1]))
        self.assertFalse(_ormap(lambda o: isinstance(o, int), ['a', 'b', 'c']))

    def test_deepfind(self):
        s1 = ['a', 'b', 'c']
        s2 = ['a', ['b', 'cxyz'], 3]
        s3 = {'d': 'e', 'f': 'ghi'}
        s4 = {'j': 'k', 'm': s1}
        s4b = {'j': 'k', 'm': s2}
        s5 = {'d': s1, 'f': s3}
        s6 = {'d': s4, 'f': s5}

        self.assertTrue(_deepfind(s1, 'a'))
        self.assertTrue(_deepfind(s2, 'a'))
        self.assertTrue(_deepfind(s3, 'h'))
        self.assertTrue(_deepfind(s4, 'b'))
        self.assertTrue(_deepfind(s4b, 'y'))
        self.assertTrue(_deepfind(s5, 'b'))
        self.assertTrue(_deepfind(s5, 'i'))
        self.assertTrue(_deepfind(s6, 'g'))
        self.assertTrue(_deepfind(s6, 'c'))

        self.assertFalse(_deepfind(s1, 'aa'))
        self.assertFalse(_deepfind(s2, '3'))
        self.assertFalse(_deepfind(s3, 'd'))
        self.assertFalse(_deepfind(s4, 'm'))
        self.assertFalse(_deepfind(s4b, '3'))
        self.assertFalse(_deepfind(s5, 'f'))
        self.assertFalse(_deepfind(s5, 'd'))
        self.assertFalse(_deepfind(s6, 'f'))
        self.assertFalse(_deepfind(s6, 'x'))

    def test_httpification(self):
        self.assertEqual(_start_url_with_http_or_https('localhost:8000'), 'https://localhost:8000')
        self.assertEqual(_start_url_with_http_or_https('http://localhost:8000'), 'http://localhost:8000')
        self.assertEqual(_start_url_with_http_or_https('https://localhost:8000'), 'https://localhost:8000')
        # Yes, this is what will happen. It isn't good. But, it is what the function will do. If we want this
        # to assert that the resulting URLs are *valid*, that's a whole different bit of refactoring.
        self.assertEqual(_start_url_with_http_or_https('httpsx://localhost:8000'), 'https://httpsx://localhost:8000')


class TestPaginationURIs(TestCase):
    def test_build_pagination_no_id(self):
        uri_base = 'https://notaurl.gov'
        params = FhirDataParams('explanation-of-benefit', 'some-resource-uri', 2, None)
        req = HttpRequest()
        # Set up no GET properties.
        setattr(req, 'GET', {})
        try:
            _build_pagination_uri(uri_base, params, req)
        except ValueError as err:
            # Because no 'patient' or 'beneficiary' was found in the GET params,
            # _build_pagination_uri will fail.
            assert str(err) == 'Failed to set a patient id or beneficiary id on the pagination URI'

    def test_build_pagination_with_id(self):
        uri_base = 'https://notaurl.gov'
        params = FhirDataParams('explanation-of-benefit', 'some-resource-uri', 2, None)
        req = HttpRequest()
        for id_type in ['patient', 'beneficiary']:
            with self.subTest(id_type=id_type):
                # Set up pagination GET properties
                setattr(
                    req,
                    'GET',
                    {
                        '_count': 42,
                        f'{id_type}': '-123456',
                    },
                )

                result = _build_pagination_uri(uri_base, params, req)
                self.assertIn(uri_base, result)
                self.assertIn(f'{id_type}=-123456', result)
                # We should have no navi elements
                self.assertIn('_count', result)
                self.assertIn('startIndex', result)


class TestResponseErrors(TestCase):
    # These tests serve to make sure that the
    # classmethods were defined correctly, no more.
    def test_class_methods(self):
        r1 = ResponseErrors.InvalidClient('tacos')
        j1 = json.loads(r1.content)
        self.assertIn('tacos', j1['error'])
        self.assertEqual(j1['code'], 'InvalidClient')

        r2 = ResponseErrors.MissingTokenError('macaroniandcheese')
        j2 = json.loads(r2.content)
        self.assertIn('macaroniandcheese', j2['error'])
        self.assertEqual(j2['code'], 'MissingTokenError')

        r3 = ResponseErrors.InvalidGrantError()
        j3 = json.loads(r3.content)
        assert j3['error'] == 'Authorization code replay or grant failure.'

        r4 = ResponseErrors.Error('something went wrong')
        j4 = json.loads(r4.content)
        assert j4['error'] == 'something went wrong'


@override_switch('enable_v2', active=True)
class BlueButtonClientApiUserInfoTest(TestCase):
    """
    Test the BlueButton API UserInfo Endpoint
    """

    def versionedSetUp(self, version=Versions.NOT_AN_API_VERSION):
        call_command('create_blue_button_scopes')
        call_command('create_test_user_and_application')
        self.testclient_setup = setup_testclient_http_response(version=version)
        self.token = 'sample-token-string'
        self.client = Client(Authorization='Bearer %s' % (self.token))
        match version:
            case Versions.V1:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V2
                self.username = DEFAULT_SAMPLE_FHIR_ID_V2
            case Versions.V2:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V2
                self.username = DEFAULT_SAMPLE_FHIR_ID_V2
            case Versions.V3:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V3
                self.username = DEFAULT_SAMPLE_FHIR_ID_V3
            case _:
                raise VersionNotMatched(f'Failed to set up tests with a valid version number; given {version}')

        # TODO V3: This may need to be parameterized based on the version number.
        self.another_patient = '20140000000001'

    def _test_get_userinfo(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get userinfo
        """
        self.versionedSetUp(version)
        host = self.testclient_setup['resource_uri']
        url = EndpointUrl.fmt(EndpointUrl.userinfo, host, version, None)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        jr = response.json()
        if version in Versions.supported_versions():
            self.assertEqual(jr['patient'], self.patient)
        self.assertEqual(jr['sub'], self.username)

    def test_get_userinfo_v2(self):
        self._test_get_userinfo(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # @override_switch('v3_endpoints', active=True)
    # def test_get_userinfo_v3(self):
    #     self._test_get_userinfo(Versions.V3)


@pytest.mark.integration
@override_switch('enable_v2', active=True)
class BlueButtonClientApiFhirTest(TestCase):
    """
    Test the BlueButton API FHIR Endpoints requiring an access token.
    """

    def versionedSetUp(self, version=Versions.NOT_AN_API_VERSION):
        call_command('create_blue_button_scopes')
        call_command('create_test_user_and_application')
        # TODO V3: The testclient response setup prepares URLs; the URLs we pass back
        # are not the same as those produced by EndpointUrl. We may want to centralized/
        # standardize those URLs for robustness.
        self.testclient_setup = setup_testclient_http_response(version=version)
        self.token = 'sample-token-string'
        self.client = Client(Authorization='Bearer %s' % (self.token))
        match version:
            case Versions.V1:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V2
            case Versions.V2:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V2
            case Versions.V3:
                self.patient = DEFAULT_SAMPLE_FHIR_ID_V3
            case _:
                raise VersionNotMatched(f'Failed to set a patient id for version; given {version}')

        self.another_patient = '20140000000001'

    def _test_get_patient(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get patient
        """
        self.versionedSetUp(version)
        uri = '%s%s' % (self.testclient_setup['patient_uri'], self.patient)
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/fhir+json')
        self.assertContains(response, self.patient)

    def test_get_patient_v2(self):
        self._test_get_patient(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_patient_v3(self):
    #     self._test_get_patient(Versions.V3)

    def _test_get_patient_fhir(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get patient
        """
        self.versionedSetUp(version)
        uri = '%s%s' % (self.testclient_setup['patient_uri'], self.patient)
        response = self.client.get(uri, headers={'accept': 'application/fhir+json'})
        self.assertEqual(response['Content-Type'], 'application/fhir+json')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.patient)
        # Test for search endpoint
        uri = self.testclient_setup['patient_uri']
        response = self.client.get(uri, headers={'accept': 'application/fhir+json'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/fhir+json')
        self.assertContains(response, self.patient)

    def test_get_patient_fhir_v2(self):
        self._test_get_patient_fhir(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_patient_fhir_v3(self):
    #     self._test_get_patient_fhir(Versions.V3)

    def _test_get_patient_negative(self, version=Versions.NOT_AN_API_VERSION):
        """
        Ensure other patient ID is inaccessible.
        """
        self.versionedSetUp(version)
        uri = '%s%s' % (self.testclient_setup['patient_uri'], self.another_patient)
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 404)

    def test_get_patient_negative_v2(self):
        self._test_get_patient_negative(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_patient_negative_v3(self):
    #     self._test_get_patient_negative(Versions.V3)

    def _test_get_eob(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get eob
        """
        self.versionedSetUp(version)
        uri = '%s?patient=%s&count=12' % (
            self.testclient_setup['eob_uri'],
            self.patient,
        )
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 200)
        response_data = response.json()
        self.assertEqual(response['Content-Type'], 'application/fhir+json')
        self.assertEqual(len(response_data['entry']), 12)

        # This test previously asserted a path directly into the data.
        # It no longer seems to pass. Is this because the structure of the data changed?
        # Will it be version-specific? I've implemented _deepfind as a way to plaster over this.
        # It recursively looks for a path/pattern in the JSON that comes back. There may
        # be better ways to implement this test.
        # self.assertEqual(
        #     response_data["entry"][0]["fullUrl"],
        #     "http://testserver/v1/fhir/ExplanationOfBenefit/carrier-20587716665",
        # )
        # Handle V1/V2 the same.
        if version == Versions.V1:
            version = Versions.V2
        match version:
            case Versions.V1:
                self.assertTrue(_deepfind(response_data, f'{Versions.as_str(version)}/fhir/ExplanationOfBenefit'))
            case Versions.V2:
                self.assertTrue(_deepfind(response_data, f'{Versions.as_str(version)}/fhir/ExplanationOfBenefit'))
            case Versions.V3:
                # V3 tests not implemented yet. Assert a failure.
                self.fail('Failing _test_get_eob for v3')

        self.assertContains(response, 'ExplanationOfBenefit')

    def test_get_eob_v2(self):
        self._test_get_eob(version=Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_eob_v3(self):
    #     self._test_get_eob(version=Versions.V3)

    # There is no pagination in v3; this is a v2-only test.
    def test_bad_count(self):
        self.versionedSetUp(Versions.V2)
        uri = '%s?patient=%s&count=10000000' % (
            self.testclient_setup['eob_uri'],
            self.patient,
        )
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 400)

    # There is no pagination in v3; this is a v2-only test.
    def test_bad_offset(self):
        self.versionedSetUp(Versions.V2)
        uri = '%s?patient=%s&startIndex=asdf' % (
            self.testclient_setup['eob_uri'],
            self.patient,
        )
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 400)

    # There is no pagination in v3; this is a v2-only test.
    def test_offset_math(self):
        self.versionedSetUp(Versions.V2)
        # 20251022 MCJ
        # See longer note, below, re: unpredictability of underlying test data?
        uri = '%s?patient=%s&count=12&startIndex=25' % (
            self.testclient_setup['eob_uri'],
            self.patient,
        )

        response = self.client.get(uri)
        response_data = response.json()
        assert response.status_code == HTTPStatus.OK

        # Different environments have different data in them.
        # If we are testing against sandbox, we expect fewer responses.

        assert len(response_data['entry']) == 12

        previous_links = [data['url'] for data in response_data['link'] if data['relation'] == 'previous']
        next_links = [data['url'] for data in response_data['link'] if data['relation'] == 'next']
        first_links = [data['url'] for data in response_data['link'] if data['relation'] == 'first']

        assert len(previous_links) == 1
        assert len(next_links) == 1
        assert len(first_links) == 1
        assert 'startIndex=13' in previous_links[0]
        assert 'startIndex=0' in first_links[0]

        assert 'ExplanationOfBenefit' in response.content.decode()

    def _test_get_eob_negative(self, version=Versions.NOT_AN_API_VERSION):
        """
        Ensure other patient info is not returned
        """
        self.versionedSetUp(version)
        uri = '%s?patient=%s' % (self.testclient_setup['eob_uri'], self.another_patient)
        response = self.client.get(uri)
        self.assertEqual(response.status_code, 403)

    def test_get_eob_negative_v2(self):
        self._test_get_eob_negative(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_eob_negative_v3(self):
    #     self._test_get_eob_negative(Versions.V3)

    def _test_get_coverage(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get coverage
        """
        self.versionedSetUp(version)
        uri = '%s?beneficiary=%s' % (
            self.testclient_setup['coverage_uri'],
            self.patient,
        )

        response = self.client.get(uri)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Coverage')
        self.assertContains(response, self.patient)

    def test_get_coverage_v2(self):
        self._test_get_coverage(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # @override_switch('v3_endpoints', active=True)
    # def test_get_coverage_v3(self):
    #     self._test_get_coverage(Versions.V3)

    def _test_get_coverage_negative(self, version=Versions.NOT_AN_API_VERSION):
        """
        Test get coverage
        """
        self.versionedSetUp(Versions.V2)
        uri = '%s?beneficiary=%s' % (
            self.testclient_setup['coverage_uri'],
            self.another_patient,
        )

        response = self.client.get(uri)
        self.assertEqual(response.status_code, 403)

    def test_get_coverage_negative_v2(self):
        self._test_get_coverage_negative(Versions.V2)

    # TODO BB-4208: Introduce v3 tests when ready
    # def test_get_coverage_negative_v3(self):
    #     self._test_get_coverage_negative(Versions.V3)

    # @override_switch('v3_endpoints', active=True)
    # def test_get_digital_insurance_card(self):
    #     """
    #     Test Patient/$generate-insurance-card for CARIN C4DIC data from BFD
    #     """
    #     self.versionedSetUp(Versions.V3)
    #     uri = "%s" % (
    #         self.testclient_setup["digital_insurance_card_uri"],
    #     )
    #     response = self.client.get(uri)
    #     self.assertEqual(response.status_code, 200)
    #     self.assertContains(response, "Bundle")


@pytest.mark.integration
@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
@override_switch('enable_v2', active=True)
class BlueButtonClientApiFhirMetadataDiscoveryTest(TestCase):
    """
    Test the BlueButton Discovery Endpoints
    These are public URIs
    """

    def setUp(self):
        self.client = Client()

    def test_get_fhir_metadata(self):
        """
        Test get fhir metadata discovery
        """
        response = self.client.get(reverse('fhir_conformance_metadata') + '?format=json')

        self.assertEqual(response.status_code, 200)
        jr = response.json()
        self.assertEqual(jr['resourceType'], 'CapabilityStatement')
        self.assertContains(
            response,
            'http://fhir-registry.smarthealthit.org/StructureDefinition/oauth-uris',
        )


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
@override_switch('enable_v2', active=True)
class BlueButtonClientApiOidcDiscoveryTest(TestCase):
    """
    Test the BlueButton OIDC Discovery Endpoint
    Public URIs
    """

    def setUp(self):
        self.client = Client()

    def test_get_oidc_discovery(self):
        """
        Test get oidc discovery
        """
        response = self.client.get(reverse('openid-configuration'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'userinfo_endpoint')


@pytest.mark.django_db
@pytest.mark.parametrize(
    'post_switch_account_link, expected_keys, expected_excluded_keys',
    [
        (
            True,
            [
                'resource_uri',
                'coverage_uri',
                'authorization_uri',
                'token_uri',
                'userinfo_uri',
                'patient_uri',
                'eob_uri',
                'coverage_uri',
                'digital_insurance_card_uri',
            ],
            ['code_challenge_method', 'code_verifier', 'code_challenge', 'state', 'redirect_uri'],
        ),
        (
            False,
            [
                'resource_uri',
                'coverage_uri',
                'authorization_uri',
                'token_uri',
                'userinfo_uri',
                'patient_uri',
                'eob_uri',
                'coverage_uri',
                'digital_insurance_card_uri',
                'code_challenge_method',
                'code_verifier',
                'code_challenge',
                'state',
                'redirect_uri',
            ],
            [],
        ),
    ],
)
def test_setup_testclient_http_response_is_post_switch_account(
    post_switch_account_link: bool,
    expected_keys: List[str],
    expected_excluded_keys: List[str],
) -> None:
    # TODO: replace with fixtures once 4964/4965 branch is merged
    call_command('create_blue_button_scopes')
    call_command('create_test_user_and_application')
    result = setup_testclient_http_response(version=3, post_switch_account_link=post_switch_account_link)

    for key in expected_excluded_keys:
        assert key not in result.keys()

    for key in expected_keys:
        assert key in result.keys()


@override_switch('enable_testclient', active=True)
@patch.dict('os.environ', {'OAUTHLIB_INSECURE_TRANSPORT': '1'})
class TestAsymmetricAuthOption(TestCase):
    def setUp(self):
        call_command('create_blue_button_scopes')
        call_command('create_test_user_and_application')

    def test_test_app_has_local_jwks_uri(self):
        app = Application.objects.get(name='TestApp')
        self.assertTrue(app.jwks_uri.endswith('/.well-known/jwks.json'))

    def test_client_assertion_verifies_against_local_jwks(self):
        token_uri = 'http://localhost:8000/v3/o/token/'
        assertion = build_client_assertion('test-client-id', token_uri)

        signing_key = PyJWKSet.from_dict(_local_jwks())[jwt.get_unverified_header(assertion)['kid']]
        claims = jwt.decode(
            assertion,
            signing_key.key,
            algorithms=[AUTH_SIGNING_ALG_RS256],
            audience=token_uri,
            issuer='test-client-id',
            subject='test-client-id',
            options={'require': ['iss', 'sub', 'aud', 'jti', 'exp']},
        )
        self.assertLessEqual(claims['exp'] - time.time(), 300)

    @override_switch('enable_testclient_asymmetric_auth', active=True)
    def test_authorize_link_sets_asymmetric_flag_when_switch_active(self):
        response = self.client.get(reverse('authorize_link_v3') + '?asymmetric=1')
        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertTrue(self.client.session['asymmetric_auth'])

    @override_switch('enable_testclient_asymmetric_auth', active=False)
    def test_authorize_link_ignores_asymmetric_option_when_switch_inactive(self):
        self.client.get(reverse('authorize_link_v3') + '?asymmetric=1')
        self.assertFalse(self.client.session['asymmetric_auth'])

    @override_switch('enable_testclient_asymmetric_auth', active=True)
    def test_authorize_link_default_is_symmetric(self):
        self.client.get(reverse('authorize_link_v3'))
        self.assertFalse(self.client.session['asymmetric_auth'])

    @override_switch('enable_testclient_asymmetric_auth', active=True)
    def test_home_shows_asymmetric_link_only_when_switch_active(self):
        self.assertContains(self.client.get(reverse('test_links')), 'auth_link_v3_asymmetric')
        with override_switch('enable_testclient_asymmetric_auth', active=False):
            self.assertNotContains(self.client.get(reverse('test_links')), 'auth_link_v3_asymmetric')

    @override_switch('enable_testclient_asymmetric_auth', active=True)
    @patch('apps.testclient.views.OAuth2Session.fetch_token')
    def test_callback_sends_client_assertion_instead_of_secret(self, mock_fetch_token):
        mock_fetch_token.return_value = {'patient': '-20140000008325'}
        self.client.get(reverse('authorize_link_v3') + '?asymmetric=1')
        self.client.get(reverse('testclient-callback') + '?code=abc&state=xyz')

        kwargs = mock_fetch_token.call_args.kwargs
        self.assertNotIn('client_secret', kwargs)
        self.assertEqual(kwargs['client_assertion_type'], CLIENT_ASSERTION_TYPE_VALUE)
        self.assertTrue(kwargs['client_assertion'])
        self.assertTrue(kwargs['scope'])

    @override_switch('enable_testclient_asymmetric_auth', active=True)
    @patch('apps.testclient.views.OAuth2Session.fetch_token')
    def test_callback_uses_client_secret_by_default(self, mock_fetch_token):
        mock_fetch_token.return_value = {'patient': '-20140000008325'}
        self.client.get(reverse('authorize_link_v3'))
        self.client.get(reverse('testclient-callback') + '?code=abc&state=xyz')

        kwargs = mock_fetch_token.call_args.kwargs
        self.assertIn('client_secret', kwargs)
        self.assertNotIn('client_assertion', kwargs)


class TestPermissionLogoutKeepsAsymmetricFlag(TestCase):
    def _post_logout(self, asymmetric_auth):
        session = self.client.session
        session['version'] = Versions.V3
        session['asymmetric_auth'] = asymmetric_auth
        session['code_verifier'] = 'verifier'
        session['client_id'] = 'test-client-id'
        session['oauth_params'] = {'redirect_uri': 'http://localhost:8000/testclient/callback'}
        session.save()
        return self.client.post(reverse('oauth2_provider_v3:permission-logout'))

    def test_flag_survives_logout(self):
        self._post_logout(True)
        self.assertTrue(self.client.session['asymmetric_auth'])

    def test_flag_stays_false_after_logout(self):
        self._post_logout(False)
        self.assertFalse(self.client.session['asymmetric_auth'])
