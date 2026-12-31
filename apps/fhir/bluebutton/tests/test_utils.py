import json
import os
import uuid
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase
from fhir.resources.bundle import Bundle
from voluptuous import (
    All,
    Coerce,
    Match,
    Range,
)

from apps.accounts.models import UserProfile
from apps.constants import OPERATION_OUTCOME, SAMPLE_CAN_USER_FHIR_ID_V3, USER_TYPE_DEV
from apps.fhir.bluebutton.models import Crosswalk
from apps.fhir.bluebutton.utils import (
    FhirServerAuth,
    _extract_patient_from_response,
    build_bht_segment,
    build_dmg_segment,
    build_dtp_segment,
    build_ge_segment,
    build_gs_segment,
    build_iea_segment,
    build_isa_segment,
    build_nm1_segment,
    build_oauth_resource,
    build_se_segment,
    build_st_segment,
    build_trn_segment,
    crosswalk_patient_id,
    determine_eob_search_parameter_to_add,
    dt_patient_reference,
    extract_fhir_id_from_patient,
    extract_mbi_from_patient,
    format_patient_name,
    get_date_of_birth_from_patient_response,
    get_host_url,
    get_matching_patients,
    get_next_isa_control_number,
    get_patient_first_and_last_name,
    get_patient_match_response_json,
    is_operation_outcome,
    mask_with_this_url,
    notNone,
    parse_fhir_date,
    prepend_q,
    valid_patient_read_or_search_call,
    validate_query_parameters,
)
from apps.fhir.constants import (
    ACCEPTED_COVERAGE_QUERY_PARAMS,
    ACCEPTED_PATIENT_QUERY_PARAMS,
    IDI_MATCH_ENDPOINT,
    LENGTH_OF_ISA_SEGMENT,
    NM101_PAYER,
    NM101_PROVIDER,
    NM101_SUBSCRIBER,
    NM102_NON_PERSON_ENTITY,
    NM102_PERSON_ENTITY,
    NM108_ID_QUALIFIER_FOR_MBI,
    NM108_ID_QUALIFIER_FOR_NPI,
    ST_SEGMENT_VALUE,
)
from apps.fhir.server.settings import fhir_settings
from apps.test import BaseApiTest
from apps.versions import Versions

# Leaving this here to avoid a circular import issue
ACCEPTED_EOB_QUERY_PARAMS = {
    'startIndex': Coerce(int, msg=None),
    '_count': All(
        Coerce(int, msg=None), Range(min=0, max=50, min_included=True, max_included=True, msg=None), msg=None
    ),
    '_lastUpdated': [Match('^((lt)|(le)|(gt)|(ge)).+', msg='the _lastUpdated operator is not valid')],
    'type': Match(
        '(?i)^(((carrier)|(pde)|(dme)|(hha)|(hospice)|(inpatient)|(outpatient)|(snf)|(https://bluebutton.cms.gov/'
        'resources/codesystem/eob-type\\|)|(https://bluebutton.cms.gov/resources/codesystem/eob-type\\|carrier)|('
        'https://bluebutton.cms.gov/resources/codesystem/eob-type\\|pde)|(https://bluebutton.cms.gov/resources/co'
        'desystem/eob-type\\|dme)|(https://bluebutton.cms.gov/resources/codesystem/eob-type\\|hha)|(https://blueb'
        'utton.cms.gov/resources/codesystem/eob-type\\|hospice)|(https://bluebutton.cms.gov/resources/codesystem/'
        'eob-type\\|inpatient)|(https://bluebutton.cms.gov/resources/codesystem/eob-type\\|outpatient)|(https://b'
        'luebutton.cms.gov/resources/codesystem/eob-type\\|snf))\\s*,*\\s*)+$',
        msg='the type parameter value is not valid',
    ),
    'service-date': [Match('^((lt)|(le)|(gt)|(ge)).+', msg='the service-date operator is not valid')],
    'patient': str,
}


class BluebuttonUtilsSimpleTestCase(BaseApiTest):
    # Load fixtures
    fixtures = ['fhir_bluebutton_test_rt.json', 'fhir_bluebutton_new_testdata.json']

    def test_notNone(self):
        """Test notNone return values"""

        response = notNone('MATCH', 'MATCH')
        self.assertEqual(response, 'MATCH')

        # Empty is not NONE
        response = notNone('', 'MATCH')
        self.assertNotEqual(response, 'MATCH')

        # None returns "Default"
        response = notNone(None, 'Default')
        self.assertEqual(response, 'Default')

        # No values
        response = notNone()
        self.assertEqual(response, None)

        # No Default supplied - None Returns None
        response = notNone(None)
        self.assertEqual(response, None)

        # No Default supplied - Match Returns Match
        response = notNone('Match')
        self.assertEqual(response, 'Match')

        # 1 returns 1
        value = 1
        response = notNone(value, 'number')
        self.assertEqual(response, 1)

        # undefined returns default
        undefinedvalue = None
        response = notNone(undefinedvalue, 'default')
        self.assertEqual(response, 'default')

        # List returns list
        listing = [1, 2, 3]
        response = notNone(listing, 'number')
        self.assertEqual(response, listing)

    def test_valid_patient_read_or_search_call_valid_read_calls(self):
        result = valid_patient_read_or_search_call('PatientId:-20140000008329', '-20140000008329', '')
        assert result is True

        result = valid_patient_read_or_search_call('PatientId:-99140000008329', '-99140000008329', '')
        assert result is True

    def test_valid_patient_read_or_search_call_invalid_read_calls(self):
        result = valid_patient_read_or_search_call('PatientId:-20140000008329', '-99140000008329', '')
        assert result is False

        result = valid_patient_read_or_search_call('PatientId:-99140000008329', '-20140000008329', '')
        assert result is False

    def test_valid_patient_read_or_search_call_valid_search_calls(self):
        result = valid_patient_read_or_search_call('PatientId:-20140000008329', None, '_id=-20140000008329')
        assert result is True

        result = valid_patient_read_or_search_call(
            'PatientId:-99140000008329', None, '_lastUpdated=lt2024-06-15&startIndex=0&cursor=0&_id=-99140000008329'
        )
        assert result is True

        result = valid_patient_read_or_search_call(
            'PatientId:-99140000008329', None, '_id=-99140000008329&_lastUpdated=lt2024-06-15&startIndex=0&cursor=0'
        )
        assert result is True

    def test_valid_patient_read_or_search_call_invalid_search_calls(self):
        result = valid_patient_read_or_search_call('PatientId:-20140000008329', None, '_id=-99140000008329')
        assert result is False

        result = valid_patient_read_or_search_call(
            'PatientId:-99140000008329', None, '_lastUpdated=lt2024-06-15&startIndex=0&cursor=0&_id=-20140000008329'
        )
        assert result is False

    def test_validate_query_parameters_valid_calls(self):
        """Ensure validate_query_parameters returns the expected result with given parameters"""
        patient_query_param = '_id=-425664833&count=5&_format=application/fhir+json'
        result = validate_query_parameters(ACCEPTED_PATIENT_QUERY_PARAMS, patient_query_param)
        assert result.valid
        assert not result.invalid_params

        coverage_query_param = 'beneficiary=-425664833&count=5&_format=application/fhir+json'
        result = validate_query_parameters(ACCEPTED_COVERAGE_QUERY_PARAMS, coverage_query_param)
        assert result.valid
        assert not result.invalid_params

        eob_query_param = 'patient=-425664833&count=5&_format=application/fhir+json'
        result = validate_query_parameters(ACCEPTED_EOB_QUERY_PARAMS, eob_query_param)
        assert result.valid
        assert not result.invalid_params

    def test_validate_query_parameters_invalid_calls(self):
        """Ensure validate_query_parameters returns the expected result with given parameters"""
        query_param = 'hello=world'

        result = validate_query_parameters(ACCEPTED_PATIENT_QUERY_PARAMS, query_param)
        assert not result.valid
        assert 'hello' in result.invalid_params

        result = validate_query_parameters(ACCEPTED_COVERAGE_QUERY_PARAMS, query_param)
        assert not result.valid
        assert 'hello' in result.invalid_params

        result = validate_query_parameters(ACCEPTED_EOB_QUERY_PARAMS, query_param)
        assert not result.valid
        assert 'hello' in result.invalid_params

    def test_is_operation_outcome(self):
        result = is_operation_outcome({'resourceType': OPERATION_OUTCOME})
        assert result

        result = is_operation_outcome({'resourceType': 'patient'})
        assert not result

    def test_format_patient_name_search_result(self):
        patient_result = {
            'resourceType': 'Bundle',
            'entry': [
                {
                    'resource': {
                        'resourceType': 'Patient',
                        'id': '-444444444',
                        'name': [{'family': 'User', 'given': ['Test', 'A']}],
                    }
                }
            ],
        }
        result = format_patient_name(patient_result)
        assert result == 'Test A User'

    def test_format_patient_name_read_result(self):
        patient_result = {
            'resourceType': 'Patient',
            'id': '-444444444',
            'name': [{'family': 'User', 'given': ['Test', 'A']}],
        }
        result = format_patient_name(patient_result)
        assert result == 'Test A User'

    def test_format_patient_name_unknown_result(self):
        result = format_patient_name({})
        assert result == 'Unknown'

    def test_format_patient_name_unknown_result_bundle(self):
        patient_result = {
            'resourceType': 'Bundle',
            'name': [{'family': 'User', 'given': ['Test', 'A']}],
        }
        result = format_patient_name(patient_result)
        assert result == 'Unknown'


class BlueButtonUtilSupportedResourceTypeControlTestCase(TestCase):
    fixtures = ['fhir_bluebutton_new_testdata.json']

    def test_FhirServerAuth(self):
        """Check FHIR Server ClientAuth settings"""

        """ Test 1: pass nothing"""

        expected = {}
        expected['client_auth'] = fhir_settings.client_auth
        expected['cert_file'] = os.path.join(settings.FHIR_CLIENT_CERTSTORE, fhir_settings.cert_file)
        expected['key_file'] = os.path.join(settings.FHIR_CLIENT_CERTSTORE, fhir_settings.key_file)

        response = FhirServerAuth()

        self.assertDictEqual(response, expected)

    def test_prepend_q_yes(self):
        """Check that ? is added to front of parameters if required"""

        pass_params = 'test=one&test=2&test=3'
        response = prepend_q(pass_params)

        expected = '?' + pass_params

        self.assertEqual(response, expected)

    def test_prepend_q_no(self):
        """Check that ? is not added to front of parameters if required"""

        pass_params = '?test=one&test=2&test=3'
        response = prepend_q(pass_params)

        expected = pass_params

        self.assertEqual(response, expected)


class BlueButtonUtilRequestTest(TestCase):
    fixtures = ['fhir_bluebutton_test_rt.json']

    def setUp(self):
        # Setup the RequestFactory
        self.factory = RequestFactory()

    def test_mask_with_this_url(self):
        """Replace one url with another in a text string"""

        """ Test 1: No text to replace. No changes """

        input_text = 'dddd anything http://www.example.com:8000 will get replaced'
        request = self.factory.get('/cmsblue/fhir/v1/Patient')
        response = mask_with_this_url(
            request, host_path='http://www.replaced.com', in_text='', find_url='http://www.example.com:8000'
        )

        expected = ''

        self.assertEqual(response, expected)

        """ Test 2: No text to replace with. No changes """

        input_text = 'dddd anything http://www.example.com:8000 will get replaced'
        request = self.factory.get('/cmsblue/fhir/v1/Patient')
        response = mask_with_this_url(request, host_path='http://www.replaced.com', in_text=input_text, find_url='')

        expected = input_text

        self.assertEqual(response, expected)

        """ Test 3: Replace text removing slash from end of replaced text """

        input_text = 'dddd anything http://www.example.com:8000 will get replaced'
        request = self.factory.get('/cmsblue/fhir/v1/Patient')
        response = mask_with_this_url(
            request, host_path='http://www.replaced.com/', in_text=input_text, find_url='http://www.example.com:8000'
        )

        expected = 'dddd anything http://www.replaced.com will get replaced'

        self.assertEqual(response, expected)

        """ Test 4: Replace text """

        input_text = 'dddd anything http://www.example.com:8000 will get replaced'
        request = self.factory.get('/cmsblue/fhir/v1/Patient')
        response = mask_with_this_url(
            request, host_path='http://www.replaced.com', in_text=input_text, find_url='http://www.example.com:8000'
        )

        expected = 'dddd anything http://www.replaced.com will get replaced'

        self.assertEqual(response, expected)

    def test_get_host_url_good(self):
        """
        Get the host url and split on resource_type
        """

        request = self.factory.get('/cmsblue/fhir/v1/Patient')
        response = get_host_url(request, 'Patient')
        expected = 'http://testserver/cmsblue/fhir/v1/'

        self.assertEqual(response, expected)

    def test_get_host_ur_no_rt(self):
        """
        Get the host url and split on empty resource_type
        """
        request = self.factory.get('/cmsblue/fhir/v1/Patient')

        response = get_host_url(request)
        expected = 'http://testserver/cmsblue/fhir/v1/Patient'

        self.assertEqual(response, expected)


class Patient_Resource_Test(BaseApiTest):
    """Testing for Patient/id DT resource from Crosswalk"""

    def setUp(self):
        # Setup the RequestFactory
        # I could probably update this to use a Mock()
        self.factory = RequestFactory()
        self.user = User.objects.create_user(username='fred4', email='fred4@...', password='top_secret')

        xwalk = Crosswalk()
        xwalk.user = self.user
        xwalk.set_fhir_id('Patient/12345', 2)
        xwalk.user_hicn_hash = uuid.uuid4()
        xwalk.user_mbi = '1SA0A00AA00'
        xwalk.save()

    def test_crosswalk_fhir_id(self):
        """Get the Crosswalk FHIR_Id"""

        for version in Versions.latest_versions():
            u = User.objects.create_user(
                username=f'billybob-{version}',
                first_name='Billybob',
                last_name='Button',
                email=f'billybob-{version}@example.com',
                password='foobar',
            )
            UserProfile.objects.create(user=u, user_type=USER_TYPE_DEV, create_applications=True)
            x = Crosswalk()
            x.user = u
            x.set_fhir_id('Patient/23456', version)
            x.user_hicn_hash = uuid.uuid4()
            x.save()
            result = crosswalk_patient_id(u, version)
            self.assertEqual(x.fhir_id(version), result)
            # Test the dt_reference for Patient
            result = dt_patient_reference(u, version)
            expect = {'reference': x.fhir_id(version)}
            self.assertEqual(result, expect)

    def test_crosswalk_not_fhir_id(self):
        """Get no Crosswalk id"""
        for version in Versions.latest_versions():
            u = User.objects.create_user(
                username=f'bobnobob-{version}',
                first_name='bob',
                last_name='Button',
                email=f'billybob-{version}@example.com',
                password='foobar',
            )
            result = crosswalk_patient_id(u, version)
            self.assertEqual(result, None)
            # Test the dt_reference for Patient returning None
            result = dt_patient_reference(u, version)
            self.assertEqual(result, None)


class Security_Metadata_test(BaseApiTest):
    """
    Testing for security content addition
    """

    def setUp(self):
        # Setup the RequestFactory
        self.factory = RequestFactory()

    def test_oauth_resource_empty(self):
        """
        Test build_oauth_resource with no parameters
        """
        request = self.factory.get('/cmsblue/fhir/v1/metadata')

        result = build_oauth_resource(request, version=Versions.V1)

        expected = True

        self.assertEqual(result['cors'], expected)

    def test_oauth_resource_json(self):
        """
        Test build_oauth_resource with json
        """
        request = self.factory.get('/cmsblue/fhir/v1/metadata')

        result = build_oauth_resource(request, Versions.V1, 'json')

        expected = True

        self.assertEqual(result['cors'], expected)

    def test_oauth_resource_xml(self):
        """
        Test build_oauth_resource with xml
        """
        request = self.factory.get('/cmsblue/fhir/v1/metadata')

        result = build_oauth_resource(request, Versions.V1, 'xml')

        expected = '<cors>true</cors>'

        self.assertEqual(result[16:33], expected)


class PatientMatchResponseJsonTestCase(BaseApiTest):
    """
    Test cases for get_patient_match_response_json function that is used to make the patient match call to BFD in the
    patient match flow in the authorization process
    """

    def test_get_patient_match_response_json_raise_for_status(self):
        """
        Test handling of an unsuccessful response from BFD for the patient match call in the patient match flow in the
        authorization process, such as a 500 error or a response that does not contain the expected fields
        """
        url = f'http://this_endpoint_should_fail.com/{IDI_MATCH_ENDPOINT}'
        with open('apps/fhir/bluebutton/tests/sample_requests/patient_match_all_request.json') as f:
            json_payload = json.load(f)

        headers = {'X-CLIENT-ID': 'test-client-id', 'X-CLIENT-NAME': 'test-client-name', 'X-CLIENT-IP': '127.0.0.1'}
        # Simulate an unsuccessful response from BFD by mocking the get_patient_match_response_json function to return a
        # response with a 500 status code or missing fields
        with pytest.raises(Exception):
            get_patient_match_response_json(url=url, json=json_payload, headers=headers, method='POST')

    def _make_mock_session(self, response_json=None):
        """Helper to build a mock requests.Session that returns a successful response."""
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = response_json or {}
        mock_session = MagicMock()
        mock_session.send.return_value = mock_response
        return mock_session

    @patch('apps.fhir.bluebutton.utils.requests.Session')
    @patch('apps.fhir.bluebutton.utils.FhirServerAuth')
    def test_http_scheme_allowed_on_local_env(self, mock_auth, mock_session_cls):
        """http is permitted when TARGET_ENV == 'local'."""
        mock_auth.return_value = {'cert_file': '', 'key_file': ''}
        mock_session_cls.return_value = self._make_mock_session()

        fhir_v3_host = settings.MOCK_FHIR_V3_ENDPOINT_HOSTNAME
        url = f'http://{fhir_v3_host}/v3/fhir/Patient/$match'

        with patch.dict(os.environ, {'TARGET_ENV': 'local'}):
            # Should not raise — http is acceptable locally
            result = get_patient_match_response_json(url=url, json={}, headers={}, method='POST')
        self.assertEqual(result, {})

    @patch('apps.fhir.bluebutton.utils.requests.Session')
    @patch('apps.fhir.bluebutton.utils.FhirServerAuth')
    def test_http_scheme_allowed_when_target_env_unset(self, mock_auth, mock_session_cls):
        """http is permitted when TARGET_ENV is not set (treated as local)."""
        mock_auth.return_value = {'cert_file': '', 'key_file': ''}
        mock_session_cls.return_value = self._make_mock_session()

        fhir_v3_host = settings.MOCK_FHIR_V3_ENDPOINT_HOSTNAME
        url = f'http://{fhir_v3_host}/v3/fhir/Patient/$match'

        env_without_target = {k: v for k, v in os.environ.items() if k != 'TARGET_ENV'}
        with patch.dict(os.environ, env_without_target, clear=True):
            result = get_patient_match_response_json(url=url, json={}, headers={}, method='POST')
        self.assertEqual(result, {})

    @patch('apps.fhir.bluebutton.utils.requests.Session')
    @patch('apps.fhir.bluebutton.utils.FhirServerAuth')
    def test_https_scheme_allowed_on_non_local_env(self, mock_auth, mock_session_cls):
        """https is always permitted regardless of TARGET_ENV."""
        mock_auth.return_value = {'cert_file': '', 'key_file': ''}
        mock_session_cls.return_value = self._make_mock_session()

        fhir_v3_host = settings.MOCK_FHIR_V3_ENDPOINT_HOSTNAME
        url = f'https://{fhir_v3_host}/v3/fhir/Patient/$match'

        with patch.dict(os.environ, {'TARGET_ENV': 'test'}):
            result = get_patient_match_response_json(url=url, json={}, headers={}, method='POST')
        self.assertEqual(result, {})


@pytest.mark.parametrize(
    'url,target_env',
    [
        ('http://malicious.example.com/v3/fhir/Patient/$match', 'local'),
        ('https://malicious.example.com/v3/fhir/Patient/$match', 'test'),
        (f'http://{settings.MOCK_FHIR_V3_ENDPOINT_HOSTNAME}/v3/fhir/Patient/$match', 'test'),
        (f'http://{settings.MOCK_FHIR_V3_ENDPOINT_HOSTNAME}/v3/fhir/Patient/$match', 'prod'),
    ],
    ids=['wrong_netloc_local', 'wrong_netloc_non_local', 'http_scheme_test', 'http_scheme_prod'],
)
@patch('apps.fhir.bluebutton.utils.FhirServerAuth')
def test_invalid_url_rejected(mock_auth, url, target_env):
    """URLs with wrong netloc or http scheme on non-local envs are rejected."""
    mock_auth.return_value = {'cert_file': '', 'key_file': ''}

    with patch.dict(os.environ, {'TARGET_ENV': target_env}):
        with pytest.raises(ValueError, match='URL does not match the configured FHIR server'):
            get_patient_match_response_json(url=url, json={}, headers={}, method='POST')


class ExtractMBITestCase(BaseApiTest):
    """
    Test cases for extract_mbi function that is used to extract the mbi from the patient bundle returned
    from BFD in the patient match flow in the authorization process. Should only need to test a successful
    case since get_matching_patients should be used to determine if a patient match was found and thus
    whether it's appropriate to call extract_mbi.
    """

    def test_extract_mbi_successful(self):
        """
        Test successfully extracting the mbi from the patient bundle
        """
        with open('apps/fhir/bluebutton/tests/sample_responses/one_patient_match_found_response.json') as f:
            patient_bundle = json.load(f)

        bundle = Bundle.model_validate(patient_bundle)
        patient = bundle.entry[1].resource
        result = extract_mbi_from_patient(patient)
        assert result == '1S00E00AG54'

    def test_extract_mbi_unsuccessful(self):
        """
        Test handling of a patient bundle that does not contain an identifier with the MBI system url,
        which results in extract_mbi returning None
        """
        patient = None
        result = extract_mbi_from_patient(patient)
        assert result is None


class ExtractFHIRIdTestCase(BaseApiTest):
    """
    Test cases for extract_fhir_id function that is used to extract the FHIR ID from the patient bundle
    returned from BFD in the patient match flow in the authorization process
    """

    def test_extract_fhir_id_successful(self):
        """
        Test successfully extracting the FHIR ID from the patient bundle
        """
        with open('apps/fhir/bluebutton/tests/sample_responses/one_patient_match_found_response.json') as f:
            patient_bundle = json.load(f)
        bundle = Bundle.model_validate(patient_bundle)
        patient = bundle.entry[1].resource

        result = extract_fhir_id_from_patient(patient)
        assert result == SAMPLE_CAN_USER_FHIR_ID_V3

    def test_extract_fhir_id_unsuccessful(self):
        """
        Test handling of a patient bundle that does not contain a patient resource,
        which results in extract_fhir_id returning None
        """
        patient = None
        result = extract_fhir_id_from_patient(patient)
        assert result is None


@pytest.mark.parametrize(
    'query_param,part_d_eob_only,expected',
    [
        ('', True, 'DDPS'),
        ('_source=NCH', True, 'DDPS'),
        ('_tag=https://bluebutton.cms.gov/fhir/CodeSystem/System-Type|NationalClaimsHistory', True, 'DDPS'),
        ('_source=NCH&_tag=https://bluebutton.cms.gov/fhir/CodeSystem/System-Type|NationalClaimsHistory', True, 'DDPS'),
        ('', False, 'NCH,DDPS'),
        ('_source=NCH', False, None),
    ],
)
def test_determine_eob_search_parameter_to_add(query_param, part_d_eob_only, expected):
    result = determine_eob_search_parameter_to_add(query_param, part_d_eob_only)
    assert result == expected


@pytest.mark.parametrize(
    'patient_response, expected_dob',
    [
        # Happy path, retrieve DOB as it is a Bundle with a Patient resourceType
        (
            {
                'resourceType': 'Bundle',
                'type': 'searchset',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'use': 'usual', 'family': 'Hermann103', 'given': ['Carol737', 'M']}],
                            'gender': 'female',
                            'birthDate': '1987-11-16',
                            'deceasedBoolean': False,
                        }
                    }
                ],
            },
            '1987-11-16',
        ),
        # Another happy path, retrieve the DOB correctly as it is a Patient resourceType
        (
            {
                'resourceType': 'Patient',
                'name': [{'family': 'Hermann103', 'given': ['Carol737', 'M']}],
                'gender': 'female',
                'birthDate': '1967-01-09',
            },
            '1967-01-09',
        ),
        # Patient resource, but birthDate is None
        (
            {
                'resource': {
                    'resourceType': 'Patient',
                    'name': [{'family': 'Hermann103', 'given': ['Carol737', 'M']}],
                    'gender': 'female',
                    'birthDate': None,
                },
            },
            None,
        ),
        # Patient resource, but no birthDate attribute
        (
            {
                'resource': {
                    'resourceType': 'Patient',
                    'name': [{'family': 'Hermann103', 'given': ['Carol737', 'M']}],
                    'gender': 'female',
                },
            },
            None,
        ),
        # There is no entry value in the Bundle, so None is expected here
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [],
            },
            None,
        ),
        # Given the patient_response is a blank dictionary, return None
        (
            {},
            None,
        ),
        # Return None as there is no resourceType attribute in the patient_response and the _extract_patient_from_response
        # will return None because of that
        (
            {'birthDate': '1950-01-01'},
            None,
        ),
    ],
)
def test_get_date_of_birth_from_patient_response(patient_response, expected_dob) -> None:
    """Test for the get_date_of_birth_from_patient_response utility function. Confirm we retrieve
    date_of_birth, or return None, depending on a given patient response

    Args:
        patient_response: A sample patient response, stripped of a lot of attributes, from BFD
        expected_dob: The expected date of birth value given the patient response
    """
    date_of_birth = get_date_of_birth_from_patient_response(patient_response)
    assert date_of_birth == expected_dob


@pytest.mark.parametrize(
    'patient_response, expected_first_name, expected_last_name',
    [
        # Confirm we can retrieve the name from a Bundle
        (
            {
                'resourceType': 'Bundle',
                'type': 'searchset',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'use': 'usual', 'family': 'Hermann', 'given': ['Carol', 'M']}],
                            'gender': 'female',
                            'birthDate': '1987-11-16',
                            'deceasedBoolean': False,
                        }
                    }
                ],
            },
            'Carol',
            'Hermann',
        ),
        # Confirm we retrieve the name correctly when there is a space in the family attribute
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                            'gender': 'female',
                            'birthDate': '1967-01-09',
                        }
                    }
                ],
            },
            'Ludwig',
            'van Beethoven',
        ),
        # Confirm we retrieve the name correctly when there are multiple spaces in the family attribute
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'family': 'van der Berg', 'given': ['Ludwig', 'Jordan']}],
                            'gender': 'female',
                            'birthDate': '1967-01-09',
                        }
                    }
                ],
            },
            'Ludwig',
            'van der Berg',
        ),
        # Confirm we retrieve the name correctly when there is a special character in the given and family names
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'family': 'Carreño Quiñones', 'given': ['John']}],
                            'gender': 'female',
                            'birthDate': '1967-01-09',
                        }
                    }
                ],
            },
            'John',
            'Carreño Quiñones',
        ),
        # Confirm we can retrieve the name from a Patient resource
        (
            {
                'resourceType': 'Patient',
                'name': [{'use': 'usual', 'family': 'Hermann', 'given': ['Carol', 'M']}],
                'gender': 'female',
                'birthDate': '1987-11-16',
                'deceasedBoolean': False,
            },
            'Carol',
            'Hermann',
        ),
        # Confirm we can retrieve the name from a Patient resource with multiple spaces in the
        # family name and a special character
        (
            {
                'resourceType': 'Patient',
                'name': [{'use': 'usual', 'family': 'vañ der Berg', 'given': ['Carol', 'M']}],
                'gender': 'female',
                'birthDate': '1987-11-16',
                'deceasedBoolean': False,
            },
            'Carol',
            'vañ der Berg',
        ),
        # Confirm we can retrieve the first_name correctly and last_name is None if there is no 'family' attribute
        # in the name element
        (
            {
                'resourceType': 'Patient',
                'name': [{'use': 'usual', 'given': ['Carol', 'M']}],
                'gender': 'female',
                'birthDate': '1987-11-16',
                'deceasedBoolean': False,
            },
            'Carol',
            '',
        ),
        # Confirm we can return None for first and last name if there is no resource attribute within the entry
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resourceType': 'Patient',
                        'name': {'family': 'Allen', 'given': ['John', 'Jordan', 'Jack']},
                        'gender': 'female',
                        'birthDate': '1967-01-09',
                    }
                ],
            },
            None,
            None,
        ),
        # Confirm we can return None for first and last name if it is a blank dict
        (
            {},
            None,
            None,
        ),
        # Confirm we can return None for first and last name if it is a blank dict
        (
            None,
            None,
            None,
        ),
    ],
)
def test_get_patient_first_and_last_name(patient_response, expected_first_name, expected_last_name) -> None:
    """Tests for the utility function get_patient_first_and_last_name. Confirm that we get the expected
    first and last name valeus from a given BFD response. We want to return the first given name value
    and the family name value as well. Those values should be in entry[0] -> name[0] -> given[0] for firstname
    and entry[0] -> name[0] -> family for last name,

    Args:
        patient_response: A sample patient response, stripped of a lot of attributes, from BFD
        expected_first_name: The expected first name value given the patient response
        expected_last_name: The expected last name value given the patient response
    """
    first_name, last_name = get_patient_first_and_last_name(patient_response)
    assert first_name == expected_first_name
    assert last_name == expected_last_name


@pytest.mark.parametrize(
    'response_data, expected_result',
    [
        # Return the resource attribute of the 0-index element of the entry attribute if it is a bundle
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Patient',
                            'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                            'gender': 'female',
                            'birthDate': '1967-01-09',
                        }
                    }
                ],
            },
            {
                'resourceType': 'Patient',
                'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                'gender': 'female',
                'birthDate': '1967-01-09',
            },
        ),
        # Return the response_data exactly if the response_data is not a bundle and is a dictionary
        (
            {
                'resourceType': 'Patient',
                'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                'gender': 'female',
                'birthDate': '1967-01-09',
            },
            {
                'resourceType': 'Patient',
                'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                'gender': 'female',
                'birthDate': '1967-01-09',
            },
        ),
        # Return None if response_data is a blank dict
        (
            {},
            None,
        ),
        # Return None if response_data is None
        (
            None,
            None,
        ),
        (
            {
                'resourceType': 'Bundle',
                'total': 1,
                'entry': [
                    {
                        'resource': {
                            'resourceType': 'Practitioner',
                            'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                            'gender': 'female',
                            'birthDate': '1967-01-09',
                        }
                    }
                ],
            },
            None,
        ),
        (
            {
                'resourceType': 'Practitioner',
                'name': [{'family': 'van Beethoven', 'given': ['Ludwig', 'Jordan']}],
                'gender': 'female',
                'birthDate': '1967-01-09',
            },
            None,
        ),
    ],
)
def test_extract_patient_from_response(response_data, expected_result) -> None:
    """Ensure we return the expected output from _extract_patient_from_response based on given inputs.
    Specifically want to ensure we only return a non-None response if it is a Patient resource

    Args:
        response_data: The response data from BFD
        expected_result: Result we expect to see given the input
    """
    result = _extract_patient_from_response(response_data)
    assert result == expected_result


@pytest.mark.django_db
@pytest.mark.parametrize(
    'patient_bundle_file, allow_multiple_patients, expected_patient_ids',
    [
        # Zero patient resources returns empty for any value of allow_multiple_patients
        ('no_patient_match_found_response.json', False, []),
        ('no_patient_match_found_response.json', True, []),
        # Single patient match returns patient for any value of allow_multiple_patients
        ('one_patient_match_found_response.json', False, ['-502120048']),
        ('one_patient_match_found_response.json', True, ['-502120048']),
        # Multiple patient matches returns empty list when allow_multiple_patients is False
        ('multiple_patient_matches_found_response.json', False, []),
        # Multiple patient matches found returns multiple matches when allow_multiple_patients is True
        (
            'multiple_patient_matches_found_response.json',
            True,
            ['-502120048', '12345'],
        ),
    ],
)
def test_get_matching_patients(patient_bundle_file, allow_multiple_patients, expected_patient_ids):
    """
    Test handling of different patient match response scenarios from BFD in the
    get_matching_patients function in the authorization process. Note we are just checking
    that the returned patient IDs match the expected ones for different scenarios (not the full patient resource).
    """
    with open(f'apps/fhir/bluebutton/tests/sample_responses/{patient_bundle_file}') as f:
        patient_bundle = json.load(f)

    patients = get_matching_patients(patient_bundle, allow_multiple_patients)

    assert [patient.id for patient in patients] == expected_patient_ids


@pytest.mark.parametrize(
    'control_num, datetime_of_request, expected_result',
    [
        # Demonstrating that the function returns with the expected result and length with a control number of length = 1
        (
            1,
            datetime(2026, 12, 30, 12, 0, 0),
            'ISA*00*          *00*          *ZZ*TESTSUBMIT     *ZZ*CMS            *261230*1200*^*00501*000000001*1*T*|~',
        ),
        # Demonstrating that the function returns with the expected result and length with a control number of length = 6
        (
            999999,
            datetime(2026, 12, 30, 12, 0, 0),
            'ISA*00*          *00*          *ZZ*TESTSUBMIT     *ZZ*CMS            *261230*1200*^*00501*000999999*1*T*|~',
        ),
    ],
)
def test_build_isa_segment(control_num: int, datetime_of_request: datetime, expected_result: str) -> None:
    result = build_isa_segment(control_num, datetime_of_request)
    assert result == expected_result
    assert len(result) == LENGTH_OF_ISA_SEGMENT
    assert result[-1] == '~'
    assert result[-2] == '|'


@pytest.mark.parametrize(
    'control_num, datetime_of_request, expected_result',
    [
        # Case where control num is 1, no padding here
        (1, datetime(2026, 12, 30, 12, 0, 0), 'GS*HS*TESTSUBMIT*CMS*20261230*120000*1*X*005010X279A1~'),
        # Case where control num is 999999, no padding here
        (999999, datetime(2026, 12, 30, 12, 0, 0), 'GS*HS*TESTSUBMIT*CMS*20261230*120000*999999*X*005010X279A1~'),
    ],
)
def test_build_gs_segment(control_num: int, datetime_of_request: datetime, expected_result: str) -> None:
    result = build_gs_segment(control_num, datetime_of_request)
    assert result == expected_result
    assert result[-1] == '~'


def test_build_st_segment() -> None:
    """The build_st_segment should return the same value every time. We could possibly just use a constant
    instead
    """
    result = build_st_segment()
    assert result == ST_SEGMENT_VALUE


@pytest.mark.parametrize(
    'number_of_segments, expected_result',
    [
        (12, 'SE*12*000000001~'),
        (30, 'SE*30*000000001~'),
        (112, 'SE*112*000000001~'),
    ],
)
def test_build_se_segment(number_of_segments, expected_result) -> None:
    result = build_se_segment(number_of_segments)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'control_num, datetime_of_request, expected_result',
    [
        # Case where control num is 1, will be padded to a length of 9
        (1, datetime(2026, 12, 30, 12, 0, 0), 'BHT*0022*13*000000001*20261230*120000~'),
        # Case where control num is 999999, will be padded to a length of 9
        (999999, datetime(2026, 12, 30, 12, 0, 0), 'BHT*0022*13*000999999*20261230*120000~'),
    ],
)
def test_build_bht_segment(control_num: int, datetime_of_request: datetime, expected_result: str) -> None:
    result = build_bht_segment(control_num, datetime_of_request)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'control_num, expected_result',
    [
        # Case where control num is 1, no padding in this segment
        (1, 'GE*1*1~'),
        # Case where control num is 999999, no padding in this segment
        (999999, 'GE*1*999999~'),
    ],
)
def test_build_ge_segment(control_num: int, expected_result: str) -> None:
    result = build_ge_segment(control_num)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'control_num, expected_result',
    [
        # Case where control num is 1, should be padded to length of 9
        (1, 'IEA*1*000000001~'),
        # Case where control num is 999999, should be padded to length of 9
        (999999, 'IEA*1*000999999~'),
    ],
)
def test_build_iea_segment(control_num: int, expected_result: str) -> None:
    result = build_iea_segment(control_num)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'entity_identifier_code, entity_type, last_name, first_name, id_qualifier, id_value, expected_result',
    [
        # Test case for Provider
        (
            NM101_PROVIDER,
            NM102_NON_PERSON_ENTITY,
            'BB',
            '',
            NM108_ID_QUALIFIER_FOR_NPI,
            '1234567890',
            'NM1*1P*2*BB*****XX*1234567890~',
        ),
        # Test case for Subscriber with first and last name
        (
            NM101_SUBSCRIBER,
            NM102_PERSON_ENTITY,
            'Doe',
            'John',
            NM108_ID_QUALIFIER_FOR_MBI,
            '1SA0A00AA00',
            'NM1*IL*1*Doe*John****MI*1SA0A00AA00~',
        ),
        # Test case for Subscriber with only last name
        (
            NM101_SUBSCRIBER,
            NM102_PERSON_ENTITY,
            'Doe',
            '',
            NM108_ID_QUALIFIER_FOR_MBI,
            '1SA0A00AA00',
            'NM1*IL*1*Doe*****MI*1SA0A00AA00~',
        ),
        # Test case for Payer
        (
            NM101_PAYER,
            NM102_NON_PERSON_ENTITY,
            'MEDOFFICE',
            '',
            NM108_ID_QUALIFIER_FOR_NPI,
            '1234567890',
            'NM1*PR*2*MEDOFFICE*****XX*1234567890~',
        ),
    ],
)
def test_build_nm1_segment(
    entity_identifier_code: str,
    entity_type: str,
    last_name: str,
    first_name: str,
    id_qualifier: str,
    id_value: str,
    expected_result: str,
) -> None:
    result = build_nm1_segment(entity_identifier_code, entity_type, last_name, first_name, id_qualifier, id_value)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'control_num, expected_result',
    [
        # Case where control num is 1, should be padded to length of 9
        (1, 'TRN*1*000000001*BB2APIHETS~'),
        # Case where control num is 999999, should be padded to length of 9
        (999999, 'TRN*1*000999999*BB2APIHETS~'),
    ],
)
def test_build_trn_segment(control_num: int, expected_result: str) -> None:
    result = build_trn_segment(control_num)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'date_of_birth, expected_result',
    [
        # Confirm happy path with just a date
        (date(1961, 12, 30), 'DMG*D8*19611230~'),
        # Confirm function works with datetime
        (datetime(1961, 12, 30, 0, 0, 0), 'DMG*D8*19611230~'),
    ],
)
def test_build_dmg_segment(date_of_birth: date, expected_result: str) -> None:
    result = build_dmg_segment(date_of_birth)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'start_date, end_date, expected_result',
    [
        # Case when only start_date is provided
        (date(2023, 12, 30), None, 'DTP*291*D8*20231230~'),
        # Case when start_date and end_date is provided
        (date(2023, 12, 30), date(2027, 1, 30), 'DTP*291*RD8*20231230-20270130~'),
    ],
)
def test_build_dtp_segment(start_date: date, end_date: date, expected_result: str) -> None:
    result = build_dtp_segment(start_date, end_date)
    assert result == expected_result
    assert result[-1] == '~'


@pytest.mark.parametrize(
    'fhir_date_string, expected_result',
    [
        # Case with date and time info
        ('2026-12-31T00:00:00', date(2026, 12, 31)),
        # Case with just date
        ('2026-12-31', date(2026, 12, 31)),
        # Case with date, time, and timezone info
        ('2026-12-31T16:28:00.123456+00:00', date(2026, 12, 31)),
    ],
)
def test_parse_fhir_date_succesful_cases(fhir_date_string: str, expected_result: datetime.date) -> None:
    """Confirm we get a date object back when a valid date string is passed to parse_fhir_date

    Args:
        fhir_date_string (str): The fhir_date_string we are parsing
        expected_result (datetime.date): The expected date result
    """
    result = parse_fhir_date(fhir_date_string)
    assert result == expected_result


@pytest.mark.parametrize(
    'fhir_date_string',
    [
        # Case with date and time info, but separated by a space, not T
        ('2026-12-31 00:00:00'),
        # Case with year and month
        ('2026-12'),
        # Case with just year
        ('2026'),
        # Non string input - list
        (['2026-12-31']),
        # Non string input - dictionary
        ({'date': '2026-12-31'}),
        # Non string input - int
        (2026),
        # Non string input - None
        (None),
    ],
)
def test_parse_fhir_date_unsuccesful_cases(fhir_date_string) -> None:
    """Ensure a ValueError is raised from parse_fhir_date when an invalid input is passed

    Args:
        fhir_date_string (_type_): Test date values that should raise a ValueError
    """
    with pytest.raises(ValueError):
        parse_fhir_date(fhir_date_string)


def test_get_next_isa_control_number() -> None:
    """Confirm the sqlite portion of get_next_isa_control_number will return incremented numbers.
    Not actually used in production, that will be the postgres path of the function.
    """
    assert get_next_isa_control_number() == 1
    assert get_next_isa_control_number() == 2
