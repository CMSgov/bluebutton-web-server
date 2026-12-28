from http import HTTPStatus

import pytest
from django.test.client import Client
from django.urls import reverse
from httmock import HTTMock, all_requests
from waffle.testutils import override_switch

from apps.constants import COVERAGE_ELIGIBILITY_REQUEST_SCOPE, SAMPLE_CAN_USER_FHIR_ID_V3
from apps.integration_tests.constants import MESSAGE_NO_PERMISSION
from apps.versions import Versions

client = Client()


@override_switch('v3_endpoints', active=True)
@override_switch('require-scopes', active=True)
def test_coverage_eligibility_request_call_without_coverage_eligibility_request_scope(basic_user, get_access_token):
    """Try to make an CoverageEligibilityRequest call without having the appropriate scope, confirm a 403 is returned

    Args:
        basic_user: Fixture for a basic_user
        get_access_token: Fixture to create an access token
    """
    user = basic_user()
    access_token = get_access_token(
        user.username, 'patient/ExplanationOfBenefit.rs patient/Patient.rs patient/Coverage.rs profile'
    )

    response = client.post(
        reverse('bb_oauth_fhir_coverage_eligibility_request'),
        Authorization='Bearer %s' % (access_token),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
    assert response.json()['detail'] == MESSAGE_NO_PERMISSION


@override_switch('v3_endpoints', active=True)
@override_switch('require-scopes', active=True)
def test_mock_successful_coverage_eligibility_request_call(basic_user, get_access_token, create_capability):
    """With a mock CoverageEligibilityRequest response and the __coverage-eligibility.submit on the access token,
    confirm we get the expected status_code back

    Args:
        basic_user: Fixture for a basic_user
        get_access_token: Fixture to create an access token
        create_capability: Fixture to create a capabilities_protectedcapability record
    """
    user = basic_user(
        username='damon',
        first_name='Damon',
        last_name='Mychart',
        fhir_id_v2='custom_fhir_id',
        fhir_id_v3=SAMPLE_CAN_USER_FHIR_ID_V3,
    )
    access_token = get_access_token(
        user.username,
        'patient/ExplanationOfBenefit.rs patient/Patient.rs patient/Coverage.rs __coverage-eligibility.submit',
    )

    create_capability(
        COVERAGE_ELIGIBILITY_REQUEST_SCOPE, [['POST', '/v[3]/fhir/CoverageEligibilityRequest/\\$submit[/]?$']]
    )

    # Note: As of now, the CER endpoint only returns a 200, there is nothing else in the response. That will come
    # In the work on tickets for BB2-5431 and BB2-5432
    @all_requests
    def catchall(url, req):
        return {'status_code': HTTPStatus.OK}

    with HTTMock(catchall):
        response = client.post(
            reverse('bb_oauth_fhir_coverage_eligibility_request'), Authorization='Bearer %s' % (access_token)
        )

    assert response.status_code == HTTPStatus.OK


@override_switch('v3_endpoints', active=False)
@override_switch('require-scopes', active=True)
def test_coverage_eligibility_request_call_without_v3_endpoints_enabled(
    basic_user, get_access_token, create_capability
):
    """Try to make a v3 CER call, with the v3_endpoints flag set to False. Confirm a 404 is returned.

    Args:
        basic_user: Fixture for a basic_user
        get_access_token: Fixture to create an access token
    """
    user = basic_user()
    access_token = get_access_token(
        user.username,
        'patient/ExplanationOfBenefit.rs patient/Patient.rs patient/Coverage.rs __coverage-eligibility.submit',
    )

    create_capability(
        COVERAGE_ELIGIBILITY_REQUEST_SCOPE, [['POST', '/v[3]/fhir/CoverageEligibilityRequest/\\$submit[/]?$']]
    )

    response = client.post(
        reverse('bb_oauth_fhir_coverage_eligibility_request'),
        Authorization='Bearer %s' % (access_token),
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize(
    'version',
    [
        (Versions.V1),
        (Versions.V2),
    ],
)
@override_switch('require-scopes', active=True)
@override_switch('enable_v2', active=True)
@override_switch('enable_v1', active=True)
def test_non_v3_coverage_eligibility_request_call_confirm_not_found(
    version, basic_user, get_access_token, create_capability
):
    """Try to make a non v3 CER call, which BlueButton does not support. Confirm a 404 is returned

    Args:
        basic_user: Fixture for a basic_user
        get_access_token: Fixture to create an access token
        create_capability: Fixture to create a capability for the test
    """
    user = basic_user()
    access_token = get_access_token(
        user.username,
        'patient/ExplanationOfBenefit.rs patient/Patient.rs patient/Coverage.rs profile __coverage-eligibility.submit',
    )
    create_capability(
        COVERAGE_ELIGIBILITY_REQUEST_SCOPE, [['POST', '/v[3]/fhir/CoverageEligibilityRequest/\\$submit[/]?$']]
    )
    url = f'/v{version}/fhir/CoverageEligibilityRequest/$submit'

    response = client.post(
        url,
        content_type='application/fhir+json',
        Authorization='Bearer %s' % (access_token),
    )

    assert response.status_code == HTTPStatus.FORBIDDEN


@override_switch('v3_endpoints', active=True)
@override_switch('require-scopes', active=True)
def test_mock_get_coverage_eligibility_request_call(basic_user, get_access_token, create_capability):
    """Ensure that a GET call to the CER endpoint, even with having the scope, results in a 403

    Args:
        basic_user: Fixture for a basic_user
        get_access_token: Fixture to create an access token
        create_capability: Fixture to create a capabilities_protectedcapability record
    """
    user = basic_user(
        username='damon',
        first_name='Damon',
        last_name='Mychart',
        fhir_id_v2='custom_fhir_id',
        fhir_id_v3=SAMPLE_CAN_USER_FHIR_ID_V3,
    )
    access_token = get_access_token(
        user.username,
        'patient/ExplanationOfBenefit.rs patient/Patient.rs patient/Coverage.rs __coverage-eligibility.submit',
    )

    create_capability(
        COVERAGE_ELIGIBILITY_REQUEST_SCOPE, [['POST', '/v[3]/fhir/CoverageEligibilityRequest/\\$submit[/]?$']]
    )

    response = client.get(
        reverse('bb_oauth_fhir_coverage_eligibility_request'), Authorization='Bearer %s' % (access_token)
    )

    assert response.status_code == HTTPStatus.FORBIDDEN
