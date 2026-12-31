WAFFLE_FEATURE_FLAGS = ()

WAFFLE_FEATURE_SWITCHES = (
    ('enable_auditevents', False, 'This enables the AuditEvent endpoint and the associated supporting elements.'),
    ('enable_swaggerui', True, 'This enables a page for the openapi docs and a link to the page from the main page.'),
    ('enable_testclient', True, 'This enables the test client.'),
    ('enable_v1', True, 'This enables v1 API endpoints.'),
    ('enable_v2', True, 'This enables v2 API endpoints.'),
    ('expire_grant_endpoint', True, 'This enables the /v<1/2>/o/expire_authenticated_user/<patient_id>/ endpoint.'),
    ('login', True, 'This enables login related URLs and code. See apps/accounts/urls.py file for more info.'),
    ('logout', True, 'This enables logout related URLs and code. See apps/accounts/urls.py file for more info.'),
    ('outreach_email', True, 'This enables developer outreach emails. Not active in prod.'),
    ('proxy_access', False, 'This controls whether proxy user access is functional.'),
    ('require-scopes', True, 'This enables enforcement of permission checking of scopes.'),
    (
        'show_django_message_sdk',
        True,
        "This controls whether or not the 'what's new' message is shown in developer sandbox home.",
    ),
    ('show_testclient_link', True, 'This controls the display of the test client link from the main page.'),
    ('signup', True, 'This enables signup related URLs and code paths. Not active in prod.'),
    ('v3_endpoints', True, 'This enables v3 endpoints.'),
    (
        'wellknown_applications',
        True,
        'This enables the /.well-known/applications end-point. Active in prod, but not in sbx/test.',
    ),
    (
        'client_credentials_validation',
        True,
        'Are we verifying JWT properties and signatures on client_credentials flow',
    ),
    (
        'asymmetric_auth_validation',
        True,
        'Are we verifying JWT properties and signatures on asymmetric_auth flow',
    ),
    (
        'enable_asymmetric_auth',
        True,
        'This allows token requests to use asymmetric authorization.',
    ),
    (
        'enable_testclient_asymmetric_auth',
        True,
        'This adds an option to the test client to request a token using asymmetric auth. Local only.',
    ),
    (
        'enable_jwt_sbx_settings',
        True,
        'This allows users in the sandbox account management UI to set JWKs and allowed auth type settings on their apps.',
    ),
    (
        'enable_smart_permission_ticket',
        True,
        'This enables the IAS smart permission ticket flow.',
    ),
    (
        'smart_permission_ticket_validation',
        True,
        'Are we verifying JWT properties and signatures on smart_permission_ticket flow',
    ),
)
