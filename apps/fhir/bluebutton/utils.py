import itertools
import logging
import os
import uuid
from collections import OrderedDict
from datetime import date, datetime
from typing import Any, Dict, List, NamedTuple, Optional
from urllib.parse import parse_qs, urlparse

import pytz
import requests
from django.conf import settings
from django.contrib import messages
from django.db import connection
from fhir.resources.bundle import Bundle
from fhir.resources.patient import Patient
from oauth2_provider.models import AccessToken
from pytz import timezone

import apps.logging.request_logger as bb2logging
from apps.constants import FHIR_RES_TYPE_PATIENT, HHS_SERVER_LOGNAME_FMT, OPERATION_OUTCOME
from apps.dot_ext.utils import get_api_version_number_from_url, tkn_checksum
from apps.fhir.bluebutton.models import Crosswalk, Fhir_Response
from apps.fhir.constants import (
    BHT01,
    BHT02,
    BUNDLE_RESOURCE_TYPE,
    CONTROL_NUM_PADDED_LENGTH,
    DMG01,
    DPT02_SINGLE_DATE_QUALIFIER,
    DTP01,
    DTP02_DATE_RANGE_QUALIFIER,
    FHIR_PARAM_FORMAT,
    GE01_IEA01,
    GS01,
    ISA_13_SEQUENCE_NAME,
    ISA_15,
    MBI_URL,
    REQUEST_EOB_KEEP_ALIVE,
    ST01,
    ST_SE_02,
    SUBMITTER_ID_CMS_STRING_PADDED_LENGTH,
    TRN01,
    TRN03,
    X12_VERSION,
)
from apps.fhir.server.settings import fhir_settings
from apps.versions import Versions
from apps.wellknown.views import base_issuer, build_endpoint_info

logger = logging.getLogger(HHS_SERVER_LOGNAME_FMT.format(__name__))
# Counter for unit tests for generating the ISA 13 portion of x12 270 request
SQLITE_ISA_13_SEQUENCE = itertools.count(1)


class ValidateSearchParams(NamedTuple):
    invalid_params: List[str]
    valid: bool


def get_user_from_request(request):
    """Returns a user or None with login or OAuth2 API"""
    user = None
    if hasattr(request, 'resource_owner'):
        user = request.resource_owner
    if hasattr(request, 'user'):
        if not request.user.is_anonymous:
            user = request.user
    return user


def get_ip_from_request(request):
    """Returns the IP of the request, accounting for the possibility of being
    behind a proxy.
    """
    ip = request.headers.get('x-forwarded-for', None)
    if ip:
        # X_FORWARDED_FOR returns client1, proxy1, proxy2,...
        ip = ip.split(', ')[0]
    else:
        ip = request.META.get('REMOTE_ADDR', '')
    return ip


def get_access_token_from_request(request):
    """Returns a user or None with login or OAuth2 API"""
    token = ''
    if 'authorization' in request.headers:
        auth_list = request.headers['authorization'].split(' ')
    elif 'Authorization' in request.META:
        auth_list = request.META['Authorization'].split(' ')
    else:
        auth_list = []

    # Get bearer token from str split list
    if len(auth_list) == 2:
        token = auth_list[1]

    return token


def get_fhir_now(my_now=None):
    """Format a json datetime in xs:datetime format

    .now(): 2012-02-17 09:52:35.033232
    datetime.datetime.now(pytz.utc).isoformat()
    '2012-02-17T11:58:44.789024+00:00'

    """
    if my_now:
        now_is = my_now
    else:
        now_is = datetime.now(timezone(settings.TIME_ZONE))

    format_now = now_is.isoformat()

    return format_now


def get_timestamp(request):
    """hhs_oauth_server.request_logging.RequestTimeLoggingMiddleware
    adds request._logging_start_dt

    we grab it or set a timestamp and return it.

    """

    if not hasattr(request, '_logging_start_dt'):
        return datetime.now(pytz.utc).isoformat()

    else:
        return request._logging_start_dt


def get_query_id(request):
    """hhs_oauth_server.request_logging.RequestTimeLoggingMiddleware
    adds request._logging_uuid

    we grab it or set a uuid and return it.

    """
    if not hasattr(request, '_logging_uuid'):
        return uuid.uuid1()

    else:
        return request._logging_uuid


def get_query_counter(request):
    """hhs_oauth_server.request_logging.RequestTimeLoggingMiddleware
    adds request._logging_pass

    we grab it or set a counter and return it.

    """
    if not hasattr(request, '_logging_pass'):
        return 1

    else:
        return request._logging_pass


def generate_info_headers(request, version: int = Versions.NOT_AN_API_VERSION):
    """Returns a dict of headers to be sent to the backend"""
    result = {}
    # BB2-279 support BFD header "includeAddressFields" and always set to False
    # NOT TO include address info in Patient resource (refer BFD-379)
    result['includeAddressFields'] = 'False'
    # get timestamp from request via Middleware, or get current time
    result['BlueButton-OriginalQueryTimestamp'] = str(get_timestamp(request))

    # get uuid or set one
    result['BlueButton-OriginalQueryId'] = str(get_query_id(request))

    # get query counter or set to 1
    result['BlueButton-OriginalQueryCounter'] = str(get_query_counter(request))

    # Return resource_owner or user
    user = get_user_from_request(request)
    crosswalk = get_crosswalk(user)

    if version == Versions.NOT_AN_API_VERSION:
        version = get_api_version_number_from_url(request.path)

    if crosswalk:
        # TODO: Can the hicnHash case ever be reached? Should refactor this!
        # TODO: As we move to v2/v3, v3 does not use the hicnHash. We will want to refactor.
        if crosswalk.fhir_id(version) != '':
            result['BlueButton-BeneficiaryId'] = 'patientId:' + crosswalk.fhir_id(version)
        else:
            result['BlueButton-BeneficiaryId'] = 'hicnHash:' + str(crosswalk.user_hicn_hash)
    else:
        # Set to empty
        result['BlueButton-BeneficiaryId'] = ''

    if user:
        result['BlueButton-UserId'] = str(user.id)
        result['BlueButton-User'] = str(user)
        checksum = tkn_checksum(get_access_token_from_request(request))
        if AccessToken.objects.filter(token_checksum=checksum).exists():
            at = AccessToken.objects.get(token_checksum=checksum)
            result['BlueButton-Application'] = str(at.application.name)
            result['BlueButton-ApplicationId'] = str(at.application.id)
            # BB2-2011 update logging w.r.t new fields application data_access_type
            result['BlueButton-ApplicationDataAccessType'] = str(at.application.data_access_type)
            result['BlueButton-DeveloperId'] = str(at.application.user.id)
            result['BlueButton-Developer'] = str(at.application.user)
        else:
            result['BlueButton-Application'] = ''
            result['BlueButton-ApplicationId'] = ''
            # BB2-2011 update logging w.r.t new fields application data_access_type
            result['BlueButton-ApplicationDataAccessType'] = ''
            result['BlueButton-ApplicationEndDate'] = ''
            result['BlueButton-DeveloperId'] = ''
            result['BlueButton-Developer'] = ''

    return result


def set_default_header(request, header=None):
    """
    Set default values in header for call to back-end
    :param request:
    :param header:
    :return: header
    """

    if header is None:
        header = {}

    header['keep-alive'] = REQUEST_EOB_KEEP_ALIVE
    if request.is_secure():
        header['X-Forwarded-Proto'] = 'https'
    else:
        header['X-Forwarded-Proto'] = 'http'

    header['X-Forwarded-Host'] = request.get_host()

    originating_ip = get_ip_from_request(request)
    if originating_ip:
        header['X-Forwarded-For'] = originating_ip
    else:
        header['X-Forwarded-For'] = ''

    return header


def request_call(request, call_url, crosswalk=None, timeout=None, get_parameters={}):
    """call to request or redirect on fail
    call_url = target server URL and search parameters to be sent
    crosswalk = Crosswalk record. The crosswalk is keyed off Request.user
    timeout allows a timeout in seconds to be set.
    """

    logger_perf = bb2logging.getLogger(bb2logging.PERFORMANCE_LOGGER, request)

    # Updated to receive crosswalk (Crosswalk entry for user)
    # call FhirServer_Auth(crosswalk) to get authentication
    auth_state = FhirServerAuth()

    verify_state = fhir_settings.verify_server
    if auth_state['client_auth']:
        # cert puts cert and key file together
        # (cert_file_path, key_file_path)
        # Cert_file_path and key_file_ath are fully defined paths to
        # files on the appserver.
        # NOTE: debug below commented to resolve CodeQL rule: py/clear-text-logging-sensitive-data
        # logger.debug(
        #    "Cert:%s , Key:%s" % (auth_state["cert_file"], auth_state["key_file"])
        # )
        cert = (auth_state['cert_file'], auth_state['key_file'])
    else:
        cert = ()

    header_info = generate_info_headers(request)

    header_info = set_default_header(request, header_info)

    header_detail = header_info
    header_detail['BlueButton-OriginalUrl'] = request.path
    header_detail['BlueButton-OriginalQuery'] = request.META['QUERY_STRING']
    header_detail['BlueButton-BackendCall'] = call_url

    logger_perf.info(header_detail)

    try:
        if timeout:
            r = requests.get(
                call_url,
                cert=cert,
                params=get_parameters,
                timeout=timeout,
                headers=header_info,
                verify=verify_state,
            )
        else:
            r = requests.get(
                call_url,
                cert=cert,
                params=get_parameters,
                headers=header_info,
                verify=verify_state,
            )

        logger.debug('Request.get:%s' % call_url)
        logger.debug('Status of Request:%s' % r.status_code)

        header_detail['BlueButton-BackendResponse'] = r.status_code

        logger_perf.info(header_detail)

        fhir_response = build_fhir_response(request, call_url, crosswalk, r=r, e=None)

        logger.debug('Leaving request_call with fhir_Response: %s' % fhir_response)

    except requests.exceptions.Timeout as e:
        logger.debug('Gateway timeout talking to back-end server')
        fhir_response = build_fhir_response(request, call_url, crosswalk, r=None, e=e)

    except requests.ConnectionError as e:
        logger.debug('Request.GET:%s' % request.GET)

        fhir_response = build_fhir_response(request, call_url, crosswalk, r=None, e=e)

    except requests.exceptions.HTTPError as e:
        r_err = requests.exceptions.RequestException
        logger.debug('Problem connecting to FHIR Server: %s' % call_url)
        logger.debug('Exception: %s' % r_err)
        handle_http_error(e)

        fhir_response = build_fhir_response(request, call_url, crosswalk, r=None, e=e)

        messages.error(request, 'Problem connecting to FHIR Server.')

        logger.debug('HTTPError Status_code:%s' % requests.exceptions.HTTPError)

    return fhir_response


def notNone(value=None, default=None):
    """
    Test value. Return Default if None
    http://stackoverflow.com/questions/4978738/
    is-there-a-python-equivalent-of-the-c-sharp-null-coalescing-operator
    """
    if value is None:
        return default
    else:
        return value


def FhirServerAuth() -> dict:
    """Helper class to modify cert paths if client_auth is true
    TODO - this can probably be refactored or removed, rolled into the FHIRServerSettings class, all it does is a conditional
           settings check

    Returns:
        dict: A dictionary with the following:
            - client_auth (bool): if client authentication is required
            - cert_file (str): path to cert file
            - key_file (str): path to key file
    """

    auth_settings = {}
    auth_settings['client_auth'] = fhir_settings.client_auth
    auth_settings['cert_file'] = fhir_settings.cert_file
    auth_settings['key_file'] = fhir_settings.key_file

    if auth_settings['client_auth']:
        # join settings.FHIR_CLIENT_CERTSTORE to cert_file and key_file
        cert_file_path = os.path.join(settings.FHIR_CLIENT_CERTSTORE, auth_settings['cert_file'])
        key_file_path = os.path.join(settings.FHIR_CLIENT_CERTSTORE, auth_settings['key_file'])
        auth_settings['cert_file'] = cert_file_path
        auth_settings['key_file'] = key_file_path

    return auth_settings


def mask_with_this_url(request, host_path='', in_text='', find_url=''):
    """find_url in in_text and replace with url for this server"""

    if in_text == '':
        # No text to evaluate
        return in_text

    if find_url == '':
        # no string to find
        return in_text

    # Now we have something to do
    # Get the host name
    # replace_text = request.get_host()
    if host_path.endswith('/'):
        host_path = host_path[:-1]
    if type(in_text) is str:
        out_text = in_text.replace(find_url, host_path)

        logger.debug('Replacing: [%s] with [%s]' % (find_url, host_path))
    else:
        out_text = in_text

        logger.debug('Passing [%s] to [%s]' % (in_text, 'out_text'))

    return out_text


def get_host_url(request, resource_type=''):
    """get the full url and split on resource_type"""

    if request.is_secure():
        http_mode = 'https://'
    else:
        http_mode = 'http://'

    full_url = http_mode + request.get_host() + request.get_full_path()
    if resource_type == '':
        return full_url
    else:
        full_url_list = full_url.split(resource_type)

    return full_url_list[0]


def prepend_q(pass_params):
    """Add ? to parameters if needed"""
    if len(pass_params) > 0:
        if pass_params.startswith('?'):
            pass
        else:
            pass_params = '?' + pass_params
    return pass_params


def dt_patient_reference(user, version):
    """Get Patient Reference from Crosswalk for user"""

    if user:
        patient = crosswalk_patient_id(user, version)
        if patient:
            return {'reference': patient}

    return None


def crosswalk_patient_id(user, version):
    """Get patient/id from Crosswalk for user"""

    logger.debug('\ncrosswalk_patient_id User:%s' % user)
    try:
        patient = Crosswalk.objects.get(user=user)
        if patient.fhir_id(version):
            return patient.fhir_id(version)

    except Crosswalk.DoesNotExist:
        pass

    return None


def get_crosswalk(user):
    """Receive Request.user and use as lookup in Crosswalk
    Return Crosswalk or None
    """

    if user is None or user.is_anonymous:
        return None

    try:
        patient = Crosswalk.objects.get(user=user)
        return patient
    except Crosswalk.DoesNotExist:
        pass

    return None


def handle_http_error(e):
    """Handle http error from request_call

    This function is under development

    """
    logger.debug('In handle http_error - e:%s' % e)

    return e


def build_fhir_response(request, call_url, crosswalk, r=None, e=None):
    """
    setup a response object to return up the chain with consistent content
    if requests hits an error fields like text or json don't get created.
    So the purpose of fhir_response is to create a predictable object that
    can be handled further up the stack.

    :return:
    """

    if r is None:
        r_dir = []
    else:
        r_dir = dir(r)

    if e is None:
        e_dir = []
    else:
        e_dir = dir(e)

    fhir_response = Fhir_Response(r)

    fhir_response.call_url = call_url
    fhir_response.crosswalk = crosswalk

    if len(r_dir) > 0:
        if 'status_code' in r_dir:
            fhir_response._status_code = r.status_code
        else:
            fhir_response._status_code = '000'

        if 'text' in r_dir:
            fhir_response._text = r.text
        else:
            fhir_response._text = 'No Text returned'

        if 'json' in r_dir:
            fhir_response._json = r.json
        else:
            fhir_response._json = {}

        if 'user' in request:
            fhir_response._owner = request.user + ':'
        else:
            fhir_response._owner = ':'

        if 'resource_owner' in request:
            fhir_response._owner = request.resource_owner
        else:
            fhir_response._owner += ''

    elif len(e_dir) > 0:
        fhir_response.status_code = 504
        fhir_response._status_code = fhir_response.status_code
        fhir_response._json = {
            'errors': ['The gateway has timed out', 'Failed to reach FHIR Database.'],
            'code': fhir_response.status_code,
            'status_code': fhir_response.status_code,
            'text': 'The gateway has timed out',
        }
        fhir_response._text = fhir_response._json
        fhir_response._content = fhir_response._json
    else:
        fhir_response.status_code = '000'
        fhir_response._status_code = '000'
        fhir_response._text = 'No Text returned'
        fhir_response._json = {}

        if 'user' in request:
            fhir_response._owner = request.user + ':'
        else:
            fhir_response._owner = ':'
        if 'resource_owner' in request:
            fhir_response._owner += request.resource_owner
        else:
            fhir_response._owner += ''

    if e:
        logger.debug('\ne_response:START\n')
        e_dir = dir(e)
        for k in e_dir:
            if k == 'characters_written':
                pass
            elif k == 'arg':
                for i in e.arg:
                    logger.debug('arg:%s' % i)
            else:
                logger.debug('%s:%s' % (k, e.__getattribute__(k)))

        logger.debug('\ne_response:END\n')

    return fhir_response


def get_response_text(fhir_response=None):
    """
    fhir_response: Fhir_Response class returned from request call
    Receive the fhir_response and get the text element
    text is in response.text or response._text

    :param fhir_response:
    :return:
    """

    text_in = ''

    if not fhir_response:
        return ''

    try:
        text_in = fhir_response.text
        if len(text_in) > 0:
            return text_in
    except Exception:
        pass

    try:
        text_in = fhir_response._response.text
        if len(text_in) > 0:
            return text_in
    except Exception:
        pass

    try:
        text_in = fhir_response._text
        if len(text_in) > 0:
            return text_in

    except Exception:
        logger.debug('Nothing in ._text')
        logger.debug('giving up...')
        text_in = ''
        return text_in


def build_oauth_resource(request, version=Versions.NOT_AN_API_VERSION, format_type='json') -> dict | str:
    """
    Create a resource entry for oauth endpoint(s) for insertion
    into the conformance/capabilityStatement

    :return: security
    """
    endpoints = build_endpoint_info(OrderedDict(), issuer=base_issuer(request))
    if version == Versions.V3:
        endpoints['token_endpoint'] = endpoints['token_endpoint'].replace('v2', 'v3')
        endpoints['authorization_endpoint'] = endpoints['authorization_endpoint'].replace('v2', 'v3')
        endpoints['revocation_endpoint'] = endpoints['revocation_endpoint'].replace('v2', 'v3')

    if format_type.lower() == 'xml':
        security = """
<security>
    <cors>true</cors>
    <service>
        <text>OAuth</text>
        <coding>
            <system url="http://hl7.org/fhir/restful-security-service">
            <code>OAuth</code>
            <display>OAuth</display>
        </coding>
    </service>
    <service>
        <text>SMART-on-FHIR</text>
        <coding>
            <system url="http://hl7.org/fhir/restful-security-service">
            <code>SMART-on-FHIR</code>
            <display>SMART-on-FHIR</display>
        </coding>
    </service>
    <extension url="http://fhir-registry.smarthealthit.org/StructureDefinition/oauth-uris">
        <extension url="token">
            <valueUri>%s</valueUri>
        </extension>
        <extension url="authorize">
            <valueUri>%s</valueUri>
        </extension>
        <extension url="revoke">
            <valueUri>%s</valueUri>
        </extension>
    </extension>

</security>
        """ % (
            endpoints['token_endpoint'],
            endpoints['authorization_endpoint'],
            endpoints['revocation_endpoint'],
        )

    else:  # json
        security = {}

        security['cors'] = True
        security['service'] = [
            {
                'text': 'OAuth',
                'coding': [
                    {
                        'system': 'http://hl7.org/fhir/restful-security-service',
                        'code': 'OAuth',
                        'display': 'OAuth',
                    }
                ],
            },
            {
                'text': 'OAuth2 using SMART-on-FHIR profile (see http://docs.smarthealthit.org)',
                'coding': [
                    {
                        'system': 'http://hl7.org/fhir/restful-security-service',
                        'code': 'SMART-on-FHIR',
                        'display': 'SMART-on-FHIR',
                    }
                ],
            },
        ]
        security['extension'] = [
            {
                'url': 'http://fhir-registry.smarthealthit.org/StructureDefinition/oauth-uris',
                'extension': [
                    {'url': 'token', 'valueUri': endpoints['token_endpoint']},
                    {
                        'url': 'authorize',
                        'valueUri': endpoints['authorization_endpoint'],
                    },
                    {'url': 'revoke', 'valueUri': endpoints['revocation_endpoint']},
                ],
            }
        ]

    return security


def get_v2_patient_by_id(id, request):
    """
    a helper adapted to just get patient given an id out of band of auth flow
    or normal data flow, use by tools such as BB2-Tools admin viewers
    """
    auth_settings = FhirServerAuth()
    certs = (auth_settings['cert_file'], auth_settings['key_file'])

    headers = generate_info_headers(request)
    headers['BlueButton-Application'] = 'BB2-Tools'
    headers['includeIdentifiers'] = 'true'
    # for now this will only work for v1/v2 patients, but we'll need to be able to
    # determine if the user is V3 and use those endpoints later
    url = f'{fhir_settings.fhir_url}/v2/fhir/Patient/{id}?_format={FHIR_PARAM_FORMAT}'
    s = requests.Session()
    req = requests.Request('GET', url, headers=headers)
    prepped = req.prepare()
    response = s.send(prepped, cert=certs, verify=False)
    response.raise_for_status()
    return response.json()


# TODO - tied to BB2-4193, remove these references to user_mbi_hash as part
# of the ticket to remove the user_mbi_hash column from the crosswalk table
# We can remove this entire function at that point
def get_patient_by_mbi_hash(mbi_hash, request):
    auth_settings = FhirServerAuth()
    certs = (auth_settings['cert_file'], auth_settings['key_file'])
    headers = generate_info_headers(request)
    headers['BlueButton-Application'] = 'BB2-Tools'
    headers['includeIdentifiers'] = 'true'

    search_identifier = f'https://bluebutton.cms.gov/resources/identifier/mbi-hash|{mbi_hash}'
    payload = {'identifier': search_identifier}
    url = f'{fhir_settings.fhir_url}/v2/fhir/Patient/_search'

    s = requests.Session()
    req = requests.Request('POST', url, headers=headers, data=payload)
    prepped = req.prepare()
    response = s.send(prepped, cert=certs, verify=False)

    response.raise_for_status()
    return response.json()


def valid_patient_read_or_search_call(beneficiary_id: str, resource_id: Optional[str], query_param: str) -> bool:
    """Determine if a read or search Patient call is valid, based on what was passed for the resource_id (read call)
    or the query_parameter (search call)

    Args:
        beneficiary_id (str): This comes from the BlueButton-OriginalQuery attribute of the headers for the API call.
        Has the format, patientId:{{patientId}}, where patientId comes from the bluebutton_crosswalk table
        resource_id (Optional[str]): This will only be populated for read calls, and it is the id being passed to BFD
        query_param (str): String for the query parameter being passed for search calls. For read calls this is a blank string

    Returns:
        bool: Whether or not the call is valid
    """
    bene_split = beneficiary_id.split(':', 1)
    beneficiary_id = bene_split[1] if len(bene_split) > 1 else None
    # Handles the case where it is a read call, but what is passed does not match the beneficiary_id
    # which is constructed using the patient id for the current session in generate_info_headers.
    if resource_id and beneficiary_id and resource_id != beneficiary_id:
        return False

    # Handles the case where it is a search call, but what is passed does not match the beneficiary_id
    # so a 404 Not found will be thrown before reaching out to BFD
    query_dict = parse_qs(query_param)
    passed_identifier = query_dict.get('_id', [None])
    if passed_identifier[0] and passed_identifier[0] != beneficiary_id:
        return False

    return True


def validate_query_parameters(accepted_query_params: Dict[str, Any], api_query_params: str) -> ValidateSearchParams:
    """Determine if search parameters for a given call are valid or not.
    If they are not valid, return a list of the invalid parameters

    Args:
        accepted_query_parameters (Dict[str, Any]): The query params that are accepted for a given resource search
        api_query_params (str): The query params passed for a given API call

    Returns:
        ValidateSearchParams: A NamedTuple with the following fields:
            valid: Whether or not the search params are valid
            invalid_params: If not valid, the list of params that are not valid (for error output)
    """
    query_dict = parse_qs(api_query_params)
    valid = True
    invalid_params = []
    for key in query_dict.keys():
        # Note: We do not invalidate for count, as that is a valid query parameter,
        # that is transformed to _count before making the call to BFD. We do not manipulate the
        # actual query parameter string to be _count instead of count though, so we do not fail
        # a request if it includes count
        if key not in accepted_query_params.keys() and key != 'count' and key != '_format':
            valid = False
            invalid_params.append(key)
    return ValidateSearchParams(valid=valid, invalid_params=invalid_params)


def is_operation_outcome(response_json: Dict[str, Any]) -> bool:
    if response_json.get('resourceType') == OPERATION_OUTCOME:
        return True
    return False


def format_patient_name(patient_data: dict) -> str:
    """
    Extracts and formats the patient's name from a FHIR Bundle or Patient resource.
    Handles one or multiple given names.

    Args:
        patient_data: A FHIR Bundle dict or a Patient resource dict.

    Returns:
        A formatted full name string, or 'Unknown' if no name is found.
    """

    patient_data = _extract_patient_from_response(patient_data)
    if not patient_data:
        return 'Unknown'

    names = patient_data.get('name', [])
    if not names:
        return 'Unknown'

    try:
        given_names = names[0].get('given', [])
        family_name = names[0].get('family', '')

        # Join all given names (handles 1 or more)
        given_str = ' '.join(given_names)

        parts = [p for p in [given_str, family_name] if p]
        return ' '.join(parts) if parts else 'Unknown'
    except IndexError:
        return 'Unknown'


def get_matching_patients(response_json: Dict[str, Any], accept_multiple_patients: bool) -> list[Patient]:
    """
    This is a utility function to retrieve matching patients from a FHIR Bundle response.

    Args:
        response_json: The response from BFD as a json/dict object, should include an organization and a patient resource
        accept_multiple_patients: Boolean indicating if multiple patient matches are acceptable

    Returns:
        list[Patient]: A list of patient resources (empty if no match is found,
        or if multiple matches are found when accept_multiple_patients is False).
    """
    bundle = Bundle.model_validate(response_json)

    patients = []
    for entry in bundle.entry or []:
        if isinstance(entry.resource, Patient):
            patients.append(entry.resource)

    # If multiple patients are not acceptable, there should be at most one matching patient
    if not accept_multiple_patients and len(patients) > 1:
        return []

    return patients


def get_patient_match_response_json(url: str, json: str, headers: Dict[str, str], method: str) -> Dict[str, Any]:
    """
    This is a utility function to get the patient match json response from a call to BFD.

    Args:
        url: The URL for the endpoint on BFD
        json: The json payload to be sent in the body of the request
        headers: The headers for the request
        method: The HTTP method for the request (e.g. 'GET', 'POST', etc.)
    Returns:
        dict: The response from BFD as a json/dict object
    """
    auth_settings = FhirServerAuth()
    certs = (auth_settings['cert_file'], auth_settings['key_file'])

    # Validate the URL against the configured FHIR server base URL
    parsed_url = urlparse(url)
    allowed_base = urlparse(fhir_settings.fhir_url_v3)
    env = os.environ.get('TARGET_ENV')
    if env is None or env == 'local':
        allowed_schemes = ['https', 'http']
    else:
        allowed_schemes = ['https']
    if parsed_url.scheme not in allowed_schemes or parsed_url.netloc != allowed_base.netloc:
        raise ValueError(f'URL does not match the configured FHIR server: {allowed_base.netloc}')

    # We could just do a requests.post but this way is useful for debugging and testing,
    # to be able to see the prepared request and manipulate if needed before sending,
    # and to use the same pattern for certs and headers as other calls to BFD
    s = requests.Session()
    req = requests.Request(url=url, json=json, headers=headers, method=method)
    prepped = req.prepare()
    response = s.send(prepped, cert=certs, verify=False)

    response.raise_for_status()
    return response.json()


def extract_mbi_from_patient(patient: Patient) -> Optional[str]:
    """
    Extracts the MBI from a patient entry in a FHIR Bundle.

    Args:
        patient: A patient entry from a FHIR Bundle as a Patient object

    Returns:
        str: The MBI if found, None otherwise
    """
    if not patient:
        return None

    # Look for the identifier with the MBI system and return the value
    # (returns None if 'identifier' key is missing or if no identifier with the MBI system is found)
    identifiers = patient.identifier or []
    for ident in identifiers:
        if ident.system == MBI_URL:
            return ident.value

    return None


def extract_fhir_id_from_patient(patient: Patient) -> Optional[str]:
    """
    Extracts the FHIR ID from a patient entry in a FHIR Bundle.

    Args:
        patient: A patient entry from a FHIR Bundle as a Patient object

    Returns:
        str: The FHIR ID if found, None otherwise
    """
    if not patient:
        return None

    return patient.id


def determine_eob_search_parameter_to_add(query_param: str, part_d_eob_only: bool) -> Optional[str]:
    """For v3 EOB search calls, if it is a request associated with an acccess_token_extension that has
    part_d_eob_only = True, we will add a _source=DDPS query parameter, to ensure only Part D claims data is returned.
    If part_d_eob_only is False, and no other _source and _tag parameters are present in the call, we will return NCH,
    as we want to return National Claim History data by default

    Args:
        query_param (str): The query parameter(s) associated with the v3 EOB search call
        part_d_eob_only (bool): The part_d_eob_only from the accesstoken_extension DB record associated with the call

    Returns:
        Optional[str]: What _source value to add to the v3 EOB searcg call. It is optional because there are cases
        (part_d_eob_only is false, and a _source or _tag param is present), where we do not want to specify a
        _source value
    """

    if part_d_eob_only:
        return 'DDPS'
    if '_tag' not in query_param and '_source' not in query_param:
        return 'NCH,DDPS'

    return None


def get_date_of_birth_from_patient_response(patient_data: dict) -> Optional[str]:
    """Utility function to extract the date of birth from a patient response from BFD

    Args:
        patient_data (dict): Patient data response from BFD

    Returns:
        Optional[str]: The date of birth of the patient
    """
    try:
        patient_data = _extract_patient_from_response(patient_data)
        if not patient_data:
            return None

        patient_birth_date = patient_data.get('birthDate')
        return patient_birth_date
    except IndexError:
        return None


def get_patient_first_and_last_name(patient_data: dict) -> tuple[Optional[str], Optional[str]]:
    """
    Extracts and formats the patient's first and last name values from a FHIR Bundle or Patient resource.
    Returns the first given name as the first name. Does not currently prefer any name type

    Args:
        patient_data: A FHIR Bundle dict or a Patient resource dict.

    Returns:
        A tuple of two optional strings
    """
    patient_data = _extract_patient_from_response(patient_data)
    if not patient_data:
        return None, None

    names = patient_data.get('name', [])
    if not names:
        return None, None

    try:
        first_name = names[0].get('given', [])
        last_name = names[0].get('family', '')

        return first_name[0], last_name
    except IndexError:
        return None, None


def _extract_patient_from_response(response_data: dict) -> dict:
    """Utility function to extract patient data from a bundle response from BFD or to just return
    response_data if the top-level resourceType attribute is equal to 'Patient'. Return None if resourceType
    does not equal 'Patient'.

    Args:
        response_data (dict): A FHIR resource response from BFD

    Returns:
        dict: Either the 'resource' attribute of the 0-index entry element, the response_data itself, or None
    """
    entry = None
    if response_data and response_data.get('resourceType') == BUNDLE_RESOURCE_TYPE:
        entries = response_data.get('entry', [])
        try:
            entry = entries[0].get('resource', {})
        except IndexError:
            return None

        if not entries or entry.get('resourceType') != FHIR_RES_TYPE_PATIENT:
            return None
    elif response_data and response_data.get('resourceType') == FHIR_RES_TYPE_PATIENT:
        entry = response_data
    return entry


def _join_hets_segment_fields(segment_fields: list) -> str:
    """Helper function to format x12 270 request segments with the delimeter between fields, *, and
    an ending ~.

    Args:
        segment_fields (list): The list of segments fields that will be joined and returned as a string

    Returns:
        str: The formatted x12 270 request segment
    """
    return '*'.join(segment_fields) + '~'


def parse_fhir_date(fhir_date: str) -> date:
    if not isinstance(fhir_date, str):
        raise ValueError('Date must be a string')
    fhir_date = fhir_date.strip()
    if len(fhir_date) == 10:
        return date.fromisoformat(fhir_date)
    if 'T' in fhir_date:
        return datetime.fromisoformat(fhir_date.replace('Z', '+00:00')).date()
    raise ValueError(f'Unsupported date format: {fhir_date}')


def get_next_isa_control_number() -> int:
    """Helper function to retrieve the next sequence value for our HETS requests, in the request, this sequence
    will serve as the control number. The control number must be unique for each request.

    Returns:
        int: The control number that will be used in several of the x12 270 request segments.
    """

    if connection.vendor == 'postgresql':
        with connection.cursor() as cur:
            cur.execute('SELECT nextval(%s)', [ISA_13_SEQUENCE_NAME])
            control_num = cur.fetchone()[0]
    else:
        control_num = next(SQLITE_ISA_13_SEQUENCE)

    return control_num


def build_isa_segment(control_num: int, datetime_of_request: datetime) -> str:
    """Construct the ISA segment of the x12 270 request for HETS. The segment 'Opens the interchange', see HETS
    connectivity guide for more details. The entire segment must be eactly 106 characters and end in a ~. The
    submitter_id must be exactly 15 characters, we include the ISA_15 value, which is T for test and P for production.
    Part of the segment also includes a ISA_13 value, which must be unique for each request and is pulled from a DB
    sequence, hets_isa_control_seq.

    Parameters:
        control_num (int): The ISA 13 control number, must be unique for each request and is used in different
        segments of x12 270 request
        datetime_of_request (datetime): The datetime.now() of the request, passed in as a parameter
        so all the different segment constructors have the same value

    Returns:
        str: The ISA segment of the x12 270 request
    """
    submitter_id = settings.HETS_SUBMITTER_ID
    # The submitter ID must be exactly 15 characters, add padding to ensure it is
    # TODO: Make 15 a constant
    # TODO: Probably need error handling if submitter_id is none for any reason, would raise AttributeError
    submitter_id = submitter_id.ljust(SUBMITTER_ID_CMS_STRING_PADDED_LENGTH)
    # CMS portion must also be exactly 15 characters, add padding to ensure it is
    cms_portion = 'CMS'.ljust(SUBMITTER_ID_CMS_STRING_PADDED_LENGTH)

    # Must be in YYMMDD format
    request_date = datetime_of_request.strftime('%y%m%d')
    # Must be in HHMM format
    request_time = datetime_of_request.strftime('%H%M')

    control_num = str(control_num).rjust(CONTROL_NUM_PADDED_LENGTH, '0')

    isa_fields = [
        # Starts the interchange envelope
        'ISA',
        # ISA01 - Authorization information qualifier
        '00',
        # ISA02 - Authorization info, unused but spaces are required
        ' ' * 10,
        # ISA03 - Security information qualifier
        '00',
        # ISA04 - Security information, unused but spaces are required
        ' ' * 10,
        # ISA05 - Sender ID qualifier
        'ZZ',
        # ISA06 - Sender ID, padded to length of 15
        submitter_id,
        # ISA07 - Receiver ID qualifier
        'ZZ',
        # ISA08 - Receiver ID, CMS padded to length of 15
        cms_portion,
        # ISA09 - Request date as YYMMDD
        request_date,
        # ISA10 - Request time as HHMM
        request_time,
        # ISA11 - Repetition separator
        '^',
        # ISA12 - Interchange version, this means X12 5010
        '00501',
        # ISA13 - Interchange control number, comes from DB sequence, must be unique for each request, and
        # have length == 9
        control_num,
        # ISA14 - Acknowledgement requested
        '1',
        # ISA15 - Usage indicator
        ISA_15,
        # ISA16 - component separator. Must be 105th character of string
        '|',
    ]

    return _join_hets_segment_fields(isa_fields)


def build_gs_segment(control_num: int, datetime_of_request: datetime) -> str:
    """Construct the GS segment of the request. The role of this segment is to 'Open the functional group'.
    See the HETS connectivity guide for more details.

    Args:
        control_num (int): The ISA 13 control number, must be unique for each request and is used in different
        segments of x12 270 request
        datetime_of_request (datetime): The datetime.now() of the request, passed in as a parameter
        so all the different segment constructors have the same value

    Returns:
        str: The GS segment of the x12 270 request
    """
    request_date = datetime_of_request.strftime('%Y%m%d')
    request_time = datetime_of_request.strftime('%H%M%S')
    gs_fields = [
        # Opening portion of the GS segment
        'GS',
        # GS01 - Functional identifier code
        GS01,
        # GS02 - Submitter ID, no padding needed in this segment
        settings.HETS_SUBMITTER_ID,
        # GS03 - HETS receiver code, no padding needed in this segment
        'CMS',
        # GS04 - Request date as CCYYMMDD
        request_date,
        # GS05 - Request time as HHMMSS
        request_time,
        # GS06 - Sequence control num as string, no padding needed in this segment
        str(control_num),
        # GS07 - Responsible agency code, X means ASC X12
        'X',
        # GS08 - Implementation guide version for the 270/271
        X12_VERSION,
    ]

    return _join_hets_segment_fields(gs_fields)


def build_st_segment() -> str:
    """Construct the ST segment of the x12 270 request. No dynamic values are needed for this segment
    of the request. This function could just be a constant as it should return the same value each time,
    but it could also be useful to have the breakdown of each component of the segment which this function
    has.

    Returns:
        str: The ST segment of the x12 270 request
    """

    st_fields = [
        # Opens the transaction set, there is a matching SE segment in the request that closes it
        'ST',
        # ST01 - Transaction set identifier code
        ST01,
        # ST02 - Transaction set control number, must have a length of 9 and match SE02
        ST_SE_02,
        # ST03 - Implementation convention reference. Same version as GS08
        X12_VERSION,
    ]

    return _join_hets_segment_fields(st_fields)


def build_se_segment(number_of_segments_in_request: int) -> str:
    """Construct the SE segment of the x12 270 request.

    Args:
        number_of_segments_in_request (int): The number of segments included in the x12 270 request,
        including the SE segment

    Returns:
        str: The SE segment of the x12 270 request
    """
    se_fields = [
        # SE closes the transaction that the ST segment opens
        'SE',
        # SE01 - The total number of segments from ST through SE, including the SE segment
        str(number_of_segments_in_request),
        # SE02 - Transaction set control number, must match ST02
        ST_SE_02,
    ]
    return _join_hets_segment_fields(se_fields)


def build_bht_segment(control_num: int, datetime_of_request: datetime) -> str:
    """Construct the BHT segment of the x12 270 request

    Args:
        control_num (int): The ISA 13 control number, must be unique for each request and is used in different
        segments of x12 270 request
        datetime_of_request (datetime): The datetime.now() of the request, passed in as a parameter
        so all the different segment constructors have the same value

    Returns:
        str: The BHT segment of the x12 270 request
    """

    control_num = str(control_num).rjust(CONTROL_NUM_PADDED_LENGTH, '0')
    request_date = datetime_of_request.strftime('%Y%m%d')
    request_time = datetime_of_request.strftime('%H%M%S')

    bht_fields = [
        # BHT indicates the beginning of the hierachal transaction, and is the first segment inside the
        # transaction set
        'BHT',
        # BHT01 - Hierarchical structure code, means information source, information receiver, subscriber
        BHT01,
        # BHT02 - Transaction set purpose code, 13 means request
        BHT02,
        # BHT03 - Submitter transaction identifier
        # TODO: using the ISA13 control number as that will be unique for each request, could be a different value though
        control_num,
        # BHT04 - Request date, as CCYYMMDD
        request_date,
        # BHT05 - Request time, as HHMMSS
        request_time,
    ]

    return _join_hets_segment_fields(bht_fields)


def build_ge_segment(control_num: int) -> str:
    """Construct the GE segment of the x12 270 request.

    Args:
        control_num (int): The ISA 13 control number, must be unique for each request and is used in different
        segments of x12 270 request

    Returns:
        str: The GE segment of the x12 270 request
    """
    ge_fields = [
        # GE closes the functional group that the GS segment opened
        'GE',
        # GE01 - Number of transaction sets in the group. It's a constant as each group holds one 270 request
        GE01_IEA01,
        # GE02 - Group control number, comes from the DB sequence and must match GS06. No padding.
        str(control_num),
    ]

    return _join_hets_segment_fields(ge_fields)


def build_iea_segment(control_num: int) -> str:
    """Construct the IEA segment of the x12 270 request

    Args:
        control_num (int): The ISA 13 control number, must be unique for each request and is used in different
        segments of x12 270 request

    Returns:
        str: The IEA segment of the x12 270 request
    """

    control_num = str(control_num).rjust(CONTROL_NUM_PADDED_LENGTH, '0')
    iea_fields = [
        # IEA closes the interchange that ISA opened
        'IEA',
        # IEA01 - Number of functional groups in the interchange, constant because each interchange holds one
        # GS/GE group
        GE01_IEA01,
        # IEA02 - Interchange control number, must match ISA13. Control num 0 padded to 9 digits
        control_num,
    ]

    return _join_hets_segment_fields(iea_fields)


def build_nm1_segment(
    entity_identifier_code: str, entity_type: str, last_name: str, first_name: str, id_qualifier: str, id_value: str
) -> str:
    """Build the NM1 segment of the x12 270 request body. This function will be called multiple times in a single x12
    270 request construction, for Payer, Provider, and Subscriber

    Args:
        entity_identifier_code (str): NM101 - entity identifier code, for Payer, will be PR, for Provider, will be 1P, for Subscriber, will be IL
        entity_type (str): NM102 - Entity type. 1 for person (subscriber), 2 for non-person (Payer, Provider)
        last_name (str): NM103 - Last name or organization name
        first_name (str): NM104 - First name, blank if not a Subscriber
        id_qualifier (str): NM108 - ID Code qualifier. PI for Payer, 1P for Provider, IL for Subscriber
        id_value (str): ID Code, CMS for Payer, NPI val for Provider, MBI val for Subscriber

    Returns:
        str: The NM1 segment of the body of the request.
    """
    nm1_fields = [
        # Indicate start of NM1 segment
        'NM1',
        # NM101 - Entity identifier code
        entity_identifier_code,
        # NM102 - Entity type
        entity_type,
        # NM103 - Last name or org name
        last_name,
        # NM104 - First name
        first_name,
        # NM105 - Middle name, blank
        '',
        # NM106 - Name prefix, blank
        '',
        # NM107 - Name suffix, blank
        '',
        # NM108 - ID code qualifier
        id_qualifier,
        # NM109 - ID code
        id_value,
    ]

    return _join_hets_segment_fields(nm1_fields)


def build_trn_segment(control_num: int) -> str:
    """Build the TRN segment of the x12 270 request body.

    Args:
        control_num (int): The control number is used here as a reference ID, so we know it will beunique
        for each request

    Returns:
        str: The TRN segment of the body of the request
    """

    control_num = str(control_num).rjust(CONTROL_NUM_PADDED_LENGTH, '0')

    trn_fields = [
        # Indicate the start of the TRN segment
        'TRN',
        # TRN01 - Trace type code
        TRN01,
        # TRN02 - Reference ID, tracking for request, we are using the control number, padded to length of 9
        control_num,
        # TRN03 - Originating Company identifier
        TRN03,
    ]

    return _join_hets_segment_fields(trn_fields)


def build_dmg_segment(date_of_birth: datetime.date) -> str:
    """Build the DMG segment of the x12 270 request

    Args:
        date_of_birth (datetime.date): DOB of the beneficiary in the HETS request

    Returns:
        str: The DMG segment of the body of the request
    """

    formatted_dob = date_of_birth.strftime('%Y%m%d')
    dmg_fields = [
        # Indicate the start of the DMG segment
        'DMG',
        # DMG01 - Date format qualifier
        DMG01,
        # DMG02 - Date of birth, as CCYYMMDD
        formatted_dob,
    ]

    return _join_hets_segment_fields(dmg_fields)


def build_dtp_segment(start_date: date, end_date: Optional[date]) -> str:
    """Build the DTP segment of the x12 270 request.

    Args:
        start_date (date): The start_date of the check for eligiblity
        end_date (Optional[date]): The end date of the check for eligibility (not required)

    Returns:
        str: The DTP segment of the body of the request
    """

    dtp_02_value = DPT02_SINGLE_DATE_QUALIFIER
    if end_date:
        dtp_02_value = DTP02_DATE_RANGE_QUALIFIER
    # TODO: Could call the function with the formatted date value and DTP02 value instead
    # of adding logic here
    dtp_03_value = start_date.strftime('%Y%m%d')
    if end_date:
        dtp_03_value += '-' + end_date.strftime('%Y%m%d')

    dtp_fields = [
        # Indicate the start of the DTP segment
        'DTP',
        # DTP01 - Date qualifier
        DTP01,
        # DTP02 - Date format qualifier
        dtp_02_value,
        # DTP03 - The date
        dtp_03_value,
    ]

    return _join_hets_segment_fields(dtp_fields)
