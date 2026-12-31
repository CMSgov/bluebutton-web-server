from collections import namedtuple as NT

from voluptuous import (
    All,
    Coerce,
    Match,
    Range,
)

from apps.constants import FHIR_RES_TYPE_COVERAGE, FHIR_RES_TYPE_EOB, FHIR_RES_TYPE_PATIENT
from apps.versions import Versions

ALLOWED_RESOURCE_TYPES = [
    'Patient',
    'Coverage',
    'ExplanationOfBenefit',
    'Bundle',
    'AuditEvent',
    'CoverageEligibilityRequest',
]

MBI_URL = 'http://hl7.org/fhir/sid/us-mbi'
MAX_RETRIES = 3
DEFAULT_SLEEP = 5

C4BB_SYSTEM_TYPES = {
    'IDTYPE': 'http://hl7.org/fhir/us/carin-bb/CodeSystem/C4BBIdentifierType',
}

BAD_PARAMS_ACCEPTABLE_VERSIONS = [Versions.V1, Versions.V2]

READ_UPDATE_DELETE_PATIENT_URLS = {
    1: 'bb_oauth_fhir_patient_read_or_update_or_delete',
    2: 'bb_oauth_fhir_patient_read_or_update_or_delete_v2',
    3: 'bb_oauth_fhir_patient_read_or_update_or_delete_v3',
}

READ_UPDATE_DELETE_EOB_URLS = {
    1: 'bb_oauth_fhir_eob_read_or_update_or_delete',
    2: 'bb_oauth_fhir_eob_read_or_update_or_delete_v2',
    3: 'bb_oauth_fhir_eob_read_or_update_or_delete_v3',
}

READ_UPDATE_DELETE_COVERAGE_URLS = {
    1: 'bb_oauth_fhir_coverage_read_or_update_or_delete',
    2: 'bb_oauth_fhir_coverage_read_or_update_or_delete_v2',
    3: 'bb_oauth_fhir_coverage_read_or_update_or_delete_v3',
}

SEARCH_PATIENT_URLS = {
    1: 'bb_oauth_fhir_patient_search',
    2: 'bb_oauth_fhir_patient_search_v2',
    3: 'bb_oauth_fhir_patient_search_v3',
}

SEARCH_EOB_URLS = {1: 'bb_oauth_fhir_eob_search', 2: 'bb_oauth_fhir_eob_search_v2', 3: 'bb_oauth_fhir_eob_search_v3'}

SEARCH_COVERAGE_URLS = {
    1: 'bb_oauth_fhir_coverage_search',
    2: 'bb_oauth_fhir_coverage_search_v2',
    3: 'bb_oauth_fhir_coverage_search_v3',
}

USERINFO_URLS = {
    1: 'openid_connect_userinfo',
    2: 'openid_connect_userinfo_v2',
    3: 'openid_connect_userinfo_v3',
}

FHIR_CONFORMANCE_URLS = {
    1: 'fhir_conformance_metadata',
    2: 'fhir_conformance_metadata_v2',
    3: 'fhir_conformance_metadata_v3',
}

ACCEPTED_PATIENT_QUERY_PARAMS = {
    'startIndex': Coerce(int, msg=None),
    '_count': All(
        Coerce(int, msg=None), Range(min=0, max=50, min_included=True, max_included=True, msg=None), msg=None
    ),
    '_lastUpdated': [Match('^((lt)|(le)|(gt)|(ge)).+', msg='the _lastUpdated operator is not valid')],
    '_id': str,
    'identifier': str,
}
ACCEPTED_COVERAGE_QUERY_PARAMS = {
    'startIndex': Coerce(int, msg=None),
    '_count': All(
        Coerce(int, msg=None), Range(min=0, max=50, min_included=True, max_included=True, msg=None), msg=None
    ),
    '_lastUpdated': [Match('^((lt)|(le)|(gt)|(ge)).+', msg='the _lastUpdated operator is not valid')],
    'beneficiary': str,
}

# Introduced in bb2-4184
# Rudimentary tests to make sure endpoints exist and are returning
# basic responses that make sense. Not a deep test.
#
# PRECONDITION
# You must be on the VPN. Tested against TEST w.r.t. certs.

# Ensure that the status_code, version, and other attributes of the response are valid
Appropriate = NT('Status', 'url,version,status_code')
# Ensure the correct status_code is returned for a given endpoint
Status = NT('Status', 'url,status_code')
# These test cases ensure that certain fields are not present in the response for a given endpoint
MissingFields = NT('MissingFields', 'url,version,fields,status_code')

BASEURL = 'http://localhost:8000'
TESTS = [
    Appropriate('v1/connect/.well-known/openid-configuration', 'v1', 200),
    Appropriate('v2/connect/.well-known/openid-configuration', 'v2', 200),
    Appropriate('v3/connect/.well-known/openid-configuration', 'v3', 200),
    MissingFields('v3/fhir/.well-known/smart-configuration', 'v3', ['fhir_metadata_uri', 'userinfo_endpoint'], 200),
    Status('.well-known/openid-configuration', 200),
    Status('.well-known/openid-configuration-v2', 200),
]

PAGE_NOT_FOUND_TESTS = [
    Status('v3/connect/.well-known/openid-configuration', 404),
    Status('v3/fhir/.well-known/smart-configuration', 404),
    Status('v3/fhir/metadata', 404),
    Status('.well-known/openid-configuration-v3', 404),
]

ENFORCE_PARAM_VALIDATION = 'handling=strict'

"""
    (mbi, hicn, etc); the following are all valid values for Identifier, and all might represent the same resource:
        - `identifier=https://bluebutton.cms.gov/resources/identifier/hicn-hash|<your hicn hash>`
        - `identifier=https://bluebutton.cms.gov/resources/identifier/mbi-hash|<your mbi hash>`
        - `identifier=http://hl7.org/fhir/sid/us-mbi|<your mbi>`
    example: "http://hl7.org/fhir/sid/us-mbi|<your mbi>"
"""

FHIR_PATIENT_SEARCH_PARAM_IDENTIFIER_MBI = 'http://hl7.org/fhir/sid/us-mbi'

FHIR_POST_SEARCH_PARAM_IDENTIFIER_HICN_HASH = 'https://bluebutton.cms.gov/resources/identifier/hicn-hash'

FHIR_PARAM_FORMAT = 'json'

REQUEST_EOB_KEEP_ALIVE = 'timeout=120, max=10'

USER_ID_TYPE_CHOICES = (('H', 'HICN'), ('M', 'MBI'))

USER_ID_TYPE_DEFAULT = 'H'

IDI_MATCH_ENDPOINT = '$idi-match'

ENCODED_DEFAULT_EOB_SOURCE = '_source=NCH%2CDDPS'
COVERAGE_READ_SCOPES = [
    'patient/Coverage.read',
    'patient/Coverage.r',
    'patient/Coverage.rs',
]
COVERAGE_SEARCH_SCOPES = [
    'patient/Coverage.read',
    'patient/Coverage.s',
    'patient/Coverage.rs',
]
EOB_READ_SCOPES = [
    'patient/ExplanationOfBenefit.read',
    'patient/ExplanationOfBenefit.r',
    'patient/ExplanationOfBenefit.rs',
]
EOB_SEARCH_SCOPES = [
    'patient/ExplanationOfBenefit.read',
    'patient/ExplanationOfBenefit.s',
    'patient/ExplanationOfBenefit.rs',
]

PATIENT_READ_SCOPES = [
    'patient/Patient.read',
    'patient/Patient.r',
    'patient/Patient.rs',
]
PATIENT_SEARCH_SCOPES = [
    'patient/Patient.read',
    'patient/Patient.s',
    'patient/Patient.rs',
]
READ_SCOPE = 'read'
SEARCH_SCOPE = 'search'
BUNDLE_RESOURCE_TYPE = 'Bundle'

READ_SEARCH_SCOPE_LOOKUP = {
    FHIR_RES_TYPE_PATIENT: {READ_SCOPE: PATIENT_READ_SCOPES, SEARCH_SCOPE: PATIENT_SEARCH_SCOPES},
    FHIR_RES_TYPE_EOB: {READ_SCOPE: EOB_READ_SCOPES, SEARCH_SCOPE: EOB_SEARCH_SCOPES},
    FHIR_RES_TYPE_COVERAGE: {READ_SCOPE: COVERAGE_READ_SCOPES, SEARCH_SCOPE: COVERAGE_SEARCH_SCOPES},
    BUNDLE_RESOURCE_TYPE: {
        FHIR_RES_TYPE_PATIENT: {READ_SCOPE: PATIENT_READ_SCOPES},
        FHIR_RES_TYPE_COVERAGE: {SEARCH_SCOPE: COVERAGE_SEARCH_SCOPES},
    },
}
EXCLUDE_SAMHSA_PARAMETER_VALUE = '42CFRPart2'

HETS_ORG_NAME = 'CMS BLUE BUTTON'
ISA_15 = 'T'
ISA_13_SEQUENCE_NAME = 'hets_isa_control_seq'
# Value for the GS01 part of the x12 270 request
GS01 = 'HS'
# Value for the ST01 part of the x12 270 request
ST01 = '270'
# Value for ST02 and SE02 parts of x12 270 request
ST_SE_02 = '000000001'
X12_VERSION = '005010X279A1'
GE01_IEA01 = '1'
BHT01 = '0022'
BHT02 = '13'

ST_SEGMENT_VALUE = 'ST*270*000000001*005010X279A1~'

# Constants used at start of body of x12 270 request
HL_PAYER = 'HL*1**20*1~'
NM1_PAYER = 'NM1*PR*2*CMS*****PI*CMS~'
HL_PROVIDER = 'HL*2*1*21*1~'
HL_SUBSCRIBER = 'HL*3*2*22*0~'

NM101_PROVIDER = '1P'
NM101_SUBSCRIBER = 'IL'
NM101_PAYER = 'PR'
NM102_NON_PERSON_ENTITY = '2'
NM102_PERSON_ENTITY = '1'
NM108_ID_QUALIFIER_FOR_NPI = 'XX'
NM108_ID_QUALIFIER_FOR_PAYER = 'PI'
NM108_ID_QUALIFIER_FOR_MBI = 'MI'

TRN01 = '1'
TRN03 = 'BB2APIHETS'

# Date format qualifier, D8 means CCYYMMDD
DMG01 = 'D8'

# Date qualifier for DTP segment
DTP01 = '291'
DPT02_SINGLE_DATE_QUALIFIER = 'D8'
DTP02_DATE_RANGE_QUALIFIER = 'RD8'

# Certain parts of the x12 270 request must have specific lengths
LENGTH_OF_ISA_SEGMENT = 106
SUBMITTER_ID_CMS_STRING_PADDED_LENGTH = 15
CONTROL_NUM_PADDED_LENGTH = 9
