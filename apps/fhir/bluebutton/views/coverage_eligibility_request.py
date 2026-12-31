from http import HTTPStatus
from typing import Any, Dict

from django.conf import settings
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.authorization.permissions import DataAccessGrantPermission
from apps.capabilities.permissions import TokenHasProtectedCapability
from apps.fhir.bluebutton.authentication import OAuth2ResourceOwner
from apps.fhir.bluebutton.permissions import (
    ApplicationActivePermission,
    ResourcePermission,
    SearchCrosswalkPermission,
)
from apps.fhir.bluebutton.utils import (
    build_dmg_segment,
    build_dtp_segment,
    build_nm1_segment,
    build_trn_segment,
    parse_fhir_date,
)
from apps.fhir.constants import (
    HETS_ORG_NAME,
    HL_PAYER,
    HL_PROVIDER,
    HL_SUBSCRIBER,
    NM1_PAYER,
    NM101_PROVIDER,
    NM101_SUBSCRIBER,
    NM102_NON_PERSON_ENTITY,
    NM102_PERSON_ENTITY,
    NM108_ID_QUALIFIER_FOR_MBI,
    NM108_ID_QUALIFIER_FOR_NPI,
)
from apps.versions import Versions


class CoverageEligibilityRequestView(APIView):
    """Coverage Eligibility Request view for handling incoming HETS requests"""

    # As we get further into implementation, may uncomment these, not sure at the moment
    # parser_classes = [JSONParser, FHIRParser]
    # renderer_classes = [FHIRRenderer, JSONRenderer]
    # throttle_classes = [TokenRateThrottle]
    authentication_classes = [OAuth2ResourceOwner]

    permission_classes = [
        permissions.IsAuthenticated,
        ApplicationActivePermission,
        ResourcePermission,
        SearchCrosswalkPermission,
        DataAccessGrantPermission,
        TokenHasProtectedCapability,
    ]

    def __init__(self):
        super().__init__()
        self.version = Versions.V3
        self.resource_type = 'CoverageEligibilityRequest'

    def initial(self, request, *args, **kwargs):
        request.resource_type = self.resource_type
        return super().initial(request, self.resource_type, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        # Plan here:
        # 1. Validate the request (BB2-5507), confirm it is a CoverageEligibilityRequest resource type, that the dates are valid,
        # that the patient in the request matches the patient/crosswalk info in the access token
        # 2. Extract the data we need from the request (probably BB2-5505). The servicedDate or servicedPeriod value
        # (we will proceed if neither are available, using the current date in the request), and the different
        # requested codes which should be available in the request, path would be item, which is a list of
        # dictionaries containing the different codes we'll need to check
        # 3. Construct the x12 270 request using that data (BB2-5505)
        # 4. Execute the x12 270 request against the HETS server (BB2-5505 or possibly a to-be-written ticket)
        return Response(status=HTTPStatus.OK)

    def retrieve_patient_demographic_data(request_data: Dict[str, Any]) -> str:
        patient_value = request_data.get('patient')
        # TODO: Raise error if no patient attribute
        # TODO: Make sure the patient reference passed matches the patient info in resource_owner and crosswalk
        # of request
        try:
            patient_fhir_id = patient_value.split('/')[1]
        except IndexError:
            # TODO, handle IndexError, raise bad request
            pass
        # temporary
        return patient_fhir_id

    def build_x12_270_request_body(
        request_data: Dict[str, Any], request_resource_owner: Dict[str, Any], request_crosswalk: Dict[str, Any]
    ):
        # TODO: Refactor the parameters that are passed
        # TODO: based on if we have first and last name and DOB, that impacts what search we will do (including DMG or Alternate 2)
        # Add some kind of validation so we don't have to figure that out when building the request

        body = HL_PAYER + NM1_PAYER + HL_PROVIDER
        # Add the first NM1 segment for the provider with BB's org name and NPI. Pass a blank first name as this is for an organization
        body += build_nm1_segment(
            NM101_PROVIDER, NM102_NON_PERSON_ENTITY, HETS_ORG_NAME, '', NM108_ID_QUALIFIER_FOR_NPI, settings.HETS_NPI
        )
        body += HL_SUBSCRIBER
        # TODO: Retrieve control number here rather than from utils functions, pass to build_trn_segment
        body += build_trn_segment()
        # Add the second NM1 segment for the Subscriber (beneficiary)
        body += build_nm1_segment(
            NM101_SUBSCRIBER,
            NM102_PERSON_ENTITY,
            request_resource_owner.get('last_name'),
            request_resource_owner.get('first_name'),
            NM108_ID_QUALIFIER_FOR_MBI,
            request_crosswalk.get('_user_mbi'),
        )

        # We will only add the DMG segment if date_of_birth is available. If it is not, we need to use the Alternate 2 search
        # which includes first name, last name, and MBI
        if request_crosswalk.get('date_of_birth'):
            body += build_dmg_segment(request_crosswalk.get('date_of_birth'))

        # TODO: If no servicedDate or servicedPeriod attributes are provided, use the current date for the request
        # TODO: If provided servicedDate value is more than 4 years in the past or more than 4 months in the future,
        # HETS will return an AAA03 = 62, we should not send the request if we have an invalid servicedDate value
        if request_data.get('servicedDate'):
            date_for_request = parse_fhir_date(request_data.get('servicedDate'))
            body += build_dtp_segment(date_for_request, None)
        elif not request_data.get('servicedDate') and request_data.get('servicedPeriod'):
            start_date_for_request = parse_fhir_date(request_data.get('servicedPeriod', {}).get('start'))
            end_date_for_request = parse_fhir_date(request_data.get('servicedPeriod', {}).get('end'))
            body += build_dtp_segment(start_date_for_request, end_date_for_request)
        else:
            pass

    def build_x12_270_request() -> str:
        # Retrieve datetime.now()
        # Retrieve control sequence
        # Build request using those
        # datetime_of_request = datetime.now()
        pass

    def get_full_path(self):
        return '/v3/fhir/CoverageEligibilityRequest/$submit'
