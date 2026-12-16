import json

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase
from waffle.testutils import override_switch

from apps.capabilities.models import ProtectedCapability
from apps.capabilities.permissions import (
    BBCapabilitiesPermissionTokenScopeMissingException,
    TokenHasProtectedCapability,
)


class SimpleToken(object):
    scope = ''


class SimpleRequest(object):
    method = ''
    path = ''
    GET = {}

    def __init__(self, scope=''):
        self.auth = SimpleToken()
        self.auth.scope = scope


@override_switch('require-scopes', active=True)
class TestTokenHasProtectedCapabilityScopesSwitchTrue(TestCase):
    def setUp(self):
        g = Group.objects.create(name='test')
        ProtectedCapability.objects.create(
            title='test capability',
            slug='scope',
            group=g,
            protected_resources=json.dumps([['GET', '/path']]),
        )
        ProtectedCapability.objects.create(
            title='unused capability',
            slug='unused',
            group=g,
            protected_resources=json.dumps([['POST', '/path']]),
        )

    def test_request_is_protected(self):
        request = SimpleRequest('scope')
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        self.assertTrue(perm.has_permission(request, None))

    def test_protected_path_not_allowed(self):
        request = SimpleRequest('unused')
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        self.assertFalse(perm.has_permission(request, None))

    def test_protected_path_no_scopes(self):
        request = SimpleRequest()
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        self.assertFalse(perm.has_permission(request, None))

    def test_protected_path_token_has_no_scope_attribute(self):
        # BB2-237: Test replacement of ASSERT in apps/capabilities/permissions.py
        # Fake request with auth
        class FakeRequest:
            def __init__(self, auth):
                self.auth = auth
                self.GET = {}

        # Fake auth/token
        class FakeAuth:
            def __init__(self, scope):
                self.no_scope = scope

        request = FakeRequest(FakeAuth('testing'))

        perm = TokenHasProtectedCapability()
        with self.assertRaisesRegex(BBCapabilitiesPermissionTokenScopeMissingException, 'TokenHasScope requires.*'):
            perm.has_permission(request, None)


@override_switch('require-scopes', active=False)
class TestTokenHasProtectedCapabilityScopesSwitchFalse(TestCase):
    def setUp(self):
        g = Group.objects.create(name='test')
        ProtectedCapability.objects.create(
            title='test capability',
            slug='scope',
            group=g,
            protected_resources=json.dumps([['GET', '/path']]),
        )
        ProtectedCapability.objects.create(
            title='unused capability',
            slug='unused',
            group=g,
            protected_resources=json.dumps([['POST', '/path']]),
        )

    def test_request_is_protected(self):
        request = SimpleRequest('scope')
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        self.assertTrue(perm.has_permission(request, None))

    def test_protected_path_not_allowed(self):
        request = SimpleRequest('unused')
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        # Note that this is allowed with the scopes switch False/Off
        self.assertTrue(perm.has_permission(request, None))

    def test_protected_path_no_scopes(self):
        request = SimpleRequest()
        request.method = 'GET'
        request.path = '/path'

        perm = TokenHasProtectedCapability()
        # Note that this is allowed with the scopes switch False/Off
        self.assertTrue(perm.has_permission(request, None))


CER_SUBMIT = 'patient/__coverage-eligibility.submit'
CER_PATH = '/v3/fhir/CoverageEligibilityRequest'
CER_SUBMIT_PATH = CER_PATH + '/$submit'


@pytest.mark.django_db
@override_switch('require-scopes', active=True)
@pytest.mark.parametrize(
    'scope, method, path, expected',
    [
        (CER_SUBMIT, 'GET', CER_SUBMIT_PATH, True),
        (CER_SUBMIT, 'POST', CER_SUBMIT_PATH, True),
        (CER_SUBMIT, 'POST', CER_SUBMIT_PATH + '/', True),
        (CER_SUBMIT, 'GET', CER_PATH, False),
        (CER_SUBMIT, 'GET', CER_PATH + '/123', False),
        (CER_SUBMIT, 'PUT', CER_SUBMIT_PATH, False),
        (CER_SUBMIT, 'POST', CER_PATH + '/$submitx', False),
        (CER_SUBMIT, 'POST', '/v2/fhir/CoverageEligibilityRequest/$submit', False),
        (CER_SUBMIT, 'GET', '/v3/fhir/Coverage/', False),
        ('patient/Coverage.rs', 'GET', CER_SUBMIT_PATH, False),
        ('patient/Coverage.rs', 'POST', CER_SUBMIT_PATH, False),
    ],
)
def test_coverage_eligibility_request_submit_scope_protected_resources(scope, method, path, expected):
    call_command('create_blue_button_scopes')
    request = SimpleRequest(scope)
    request.method = method
    request.path = path

    assert TokenHasProtectedCapability().has_permission(request, None) is expected
