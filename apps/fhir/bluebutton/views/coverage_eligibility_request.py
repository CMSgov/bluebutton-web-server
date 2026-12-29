from http import HTTPStatus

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
        return Response(status=HTTPStatus.OK)

    def build_x12_270_request() -> str:
        # Retrieve datetime.now()
        # Retrieve control sequence
        # Build request using those
        # datetime_of_request = datetime.now()
        pass

    def get_full_path(self):
        return '/v3/fhir/CoverageEligibilityRequest/$submit'
