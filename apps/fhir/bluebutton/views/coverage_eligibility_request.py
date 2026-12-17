from rest_framework import permissions

from apps.authorization.permissions import DataAccessGrantPermission
from apps.capabilities.permissions import TokenHasProtectedCapability
from apps.fhir.bluebutton.permissions import (
    ApplicationActivePermission,
    ResourcePermission,
    SearchCrosswalkPermission,
)
from apps.fhir.bluebutton.views.generic import FhirDataView
from apps.versions import Versions


class CoverageEligibilityRequestView(FhirDataView):
    """Coverage Eligibility Request view for handling incoming HETS requests"""

    permission_classes = [
        permissions.IsAuthenticated,
        ApplicationActivePermission,
        ResourcePermission,
        SearchCrosswalkPermission,
        DataAccessGrantPermission,
        TokenHasProtectedCapability,
    ]

    def __init__(self, version=Versions.V3):
        super().__init__(version)
        self.resource_type = 'CoverageEligibilityRequest'

    def initial(self, request, *args, **kwargs):
        return super().initial(request, self.resource_type, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        return super().post(request, self.resource_type, *args, **kwargs)

    def get_full_path(self):
        return f'/v{self.version}/fhir/CoverageEligibilityRequest/$submit'
