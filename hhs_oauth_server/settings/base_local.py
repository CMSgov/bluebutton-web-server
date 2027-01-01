import datetime
import os
import socket
from urllib.parse import urlparse

import environ
from django.contrib.messages import constants as messages
from django.utils.translation import gettext_lazy as _

from apps.logging.sensitive_logging_filters import SENSITIVE_DATA_FILTER, SensitiveDataFilter
from hhs_oauth_server.settings.themes import THEME_SELECTED, THEMES

env = environ.Env()

# Set the project base directory
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Take environment variables from .env.local file
TARGET_ENV = env('TARGET_ENV')

environ.Env.read_env(os.path.join(BASE_DIR + '/ops/container', f'.env.{TARGET_ENV}'))

###############################################################################
# DJANGO BASE SETTINGS
###############################################################################

# project root folder
BASE_DIR = os.path.join(BASE_DIR, '..')

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
    {
        'NAME': 'apps.accounts.validators.PasswordReuseAndMinAgeValidator',
        'OPTIONS': {
            # password minimum age in seconds (5 min)
            'password_min_age': 60 * 5,
            # password reuse interval in seconds (365 days)
            'password_reuse_interval': 60 * 60 * 24 * 365,
            'password_expire': 0,
        },
    },
    {
        'NAME': 'apps.accounts.validators.PasswordComplexityValidator',
        'OPTIONS': {
            'min_length_digit': 1,
            'min_length_alpha': 1,
            'min_length_special': 1,
            'min_length_lower': 1,
            'min_length_upper': 1,
            'special_characters': '[~!{}@#$%^&*_+":;()\'[]',
        },
    },
]

MIDDLEWARE = [
    # Middleware that adds headers to the response
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'hhs_oauth_server.request_logging.RequestTimeLoggingMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    # Must be before CommonMiddleware but after SessionMiddleware
    'django.middleware.locale.LocaleMiddleware',
    # Middleware that can send a response must be below this line
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'apps.dot_ext.throttling.ThrottleMiddleware',
    'waffle.middleware.WaffleMiddleware',
    'hhs_oauth_server.middleware.V1EndpointsMiddleware',
    'hhs_oauth_server.middleware.V2EndpointsMiddleware',
    'apps.dot_ext.middleware.AuthorizationViewMiddleware',
    'apps.logging.exception_handler.ProcessExceptionMiddleware',
    # AxesMiddleware should be the last middleware in the MIDDLEWARE list.
    # It only formats user lockout messages and renders Axes lockout responses
    # on failed user authentication attempts from login views.
    # If you do not want Axes to override the authentication response
    # you can skip installing the middleware and use your own views.
    'axes.middleware.AxesMiddleware',
]

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [os.path.join(BASE_DIR, ('templates/'))],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.i18n',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'hhs_oauth_server.settings.context_processors.export_settings',
                'hhs_oauth_server.hhs_oauth_server_context.active_apps',
            ],
            'builtins': [],
        },
    },
]

AUTHENTICATION_BACKENDS = (
    # AxesBackend should be the first backend in the AUTHENTICATION_BACKENDS list.
    'axes.backends.AxesBackend',
    'apps.accounts.backends.EmailAuthBackend',
    'django.contrib.auth.backends.ModelBackend',
)

ALLOWED_HOSTS = ['*', socket.gethostname()]

# apps and middlewares
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'rest_framework',
    'rest_framework_csv',
    'django_filters',
    # 1st Party (in-house) ----------
    'apps.accounts',
    'apps.capabilities',
    'apps.core',
    'apps.wellknown',
    'apps.health',
    'apps.docs',
    # Use AppConfig to set apps.dot_ext to dot_ext so that splits in
    # django.db.models.utils doesn't have more than 2 values
    # There probably should be an edit to django.db so that the split
    # could deal with apps.dot_ext.model_name when it encounters a string
    # TODO I don't think this is needed, apps register as the last item (after the last .)
    'apps.dot_ext.apps.dot_extConfig',
    'apps.pkce',
    'apps.home',
    'apps.fhir.server',
    'apps.fhir.bluebutton',
    'apps.mymedicare_cb',
    'apps.authorization',
    'apps.bb2_tools',
    # 3rd Party ---------------------
    'corsheaders',
    'django_bootstrap5',
    'waffle',
    # DOT must be installed after apps.dot_ext in order to override templates
    'oauth2_provider',
    'axes',
    'apps.logging',
    'apps.creds',
]

DEV_SPECIFIC_APPS = [
    # Installation/Site Specific apps based on  -----------------
    # 'storages',
    # A test client - moved to aws-test / dev /impl settings
    'apps.testclient',
]

INSTALLED_APPS += DEV_SPECIFIC_APPS

if env('ENV_SPECIFIC_APPS', default=False):
    INSTALLED_APPS += env('ENV_SPECIFIC_APPS')

LOGIN_REDIRECT_URL = '/'
LOGIN_URL = '/v2/accounts/login'
LOGOUT_REDIRECT_URL = '/'

ROOT_URLCONF = 'hhs_oauth_server.urls'

WSGI_APPLICATION = 'hhs_oauth_server.wsgi.application'

CACHES = {
    'default': {
        'BACKEND': env('CACHE_BACKEND', default='django.core.cache.backends.db.DatabaseCache'),
        'LOCATION': env('CACHE_LOCATION', default='django_cache'),
    },
}

# keep backward compatible with AutoField instead of BigAutoField
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

ITS_LOG_API_ENABLED = env.bool('ITS_LOG_API_ENABLED', default=False)
ITSLOG_APIKEY = env('ITSLOG_APIKEY', default=None)


def _add_its_log_api_handler(loggers_list):
    """Check if the ITS_LOG_API_ENABLED env var is set to True. If it is, append the
    its_log_api logging handler, so we ping the ITS Log API
    """
    if ITS_LOG_API_ENABLED:
        loggers_list.append('its_log_api')
    return loggers_list


# Use env-specific logging config if present
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {'format': '%(asctime)s %(levelname)s [%(process)d] %(name)s line:%(lineno)d %(message)s'},
        'simple': {'format': '%(asctime)s %(levelname)s %(name)s %(message)s'},
        'jsonout': {
            'format': '{"env": "local", "time": "%(asctime)s", "level": "%(levelname)s", '
            '"name": "%(name)s", "message": %(message)s}',
            'datefmt': '%Y-%m-%d %H:%M:%S',
        },
    },
    'handlers': {
        'its_log_api': {
            '()': 'apps.logging.its_log_handler.ITSLogAPIHandler',
            'level': 'INFO',
        },
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
            'filters': [SENSITIVE_DATA_FILTER],
        },
    },
    'filters': {
        'sensitive_data_filter': {
            '()': SensitiveDataFilter,
        }
    },
    'loggers': {
        # handy for sql trouble shooting
        # 'django.db.backends': {
        #     'level': 'DEBUG',
        #     'handlers': ['console'],
        # },
        'hhs_server': {
            'handlers': _add_its_log_api_handler(['console']),
            'level': 'DEBUG',
        },
        'hhs_oauth_server.accounts': {
            'handlers': ['console'],
            'level': 'DEBUG',
        },
        'oauth2_provider': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'oauthlib': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'unsuccessful_logins': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'admin_interface': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'tests': {
            'handlers': ['console'],
            'level': 'DEBUG',
        },
        'audit': {
            'handlers': _add_its_log_api_handler(['console']),
            'level': 'INFO',
        },
        'performance': {
            'handlers': ['console'],
            'level': 'INFO',
        },
        'django': {
            'handlers': ['console'],
            'level': 'INFO',
        },
    },
}

DATABASES = {'default': env.db('DATABASES_CUSTOM', default='sqlite:////tmp/db.sqlite3')}  # type: ignore

# internationalization
LANGUAGE_CODE = 'en'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# Set the list of supported languages
LANGUAGES = [
    ('en', _('English')),
    ('es', _('Spanish')),
    # Add more languages as needed
]

LOCALE_PATHS = [
    os.path.join(BASE_DIR, ('templates/design_system/locale')),
]

# emails
DEFAULT_FROM_EMAIL = env('DJANGO_FROM_EMAIL', default='change-me@example.com')
DEFAULT_ADMIN_EMAIL = env('DJANGO_ADMIN_EMAIL', default='change-me@example.com')

# The console.EmailBackend backend prints to the console.
# Redefine this for SES or other email delivery mechanism
EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'
EMAIL_HOST = env('DJANGO_EMAIL_HOST', default='email-smtp.us-east-1.amazonaws.com')
# SES PORT options: 25, 465, 587, 2465 or 2587.
# Port 25 is throttled
# Use port 587 or 2587 for TLS connections
# Use port 465 or 2465 for Native SSL support
EMAIL_PORT = env.int('DJANGO_EMAIL_PORT', default=587)
EMAIL_USE_TLS = env.bool('DJANGO_EMAIL_USE_TLS', default=True)
EMAIL_USE_SSL = env.bool('DJANGO_EMAIL_USE_SSL', default=False)
EMAIL_TIMEOUT = env('DJANGO_EMAIL_TIMEOUT', default=None)
EMAIL_HOST_USER = env('DJANGO_EMAIL_HOST_USER', default=None)
EMAIL_HOST_PASSWORD = env('DJANGO_EMAIL_HOST_PASSWORD', default=None)
EMAIL_SSL_KEYFILE = env('DJANGO_EMAIL_SSL_KEYFILE', default=None)
EMAIL_SSL_CERTFILE = env('DJANGO_EMAIL_SSL_CERTFILE', default=None)

# this helps Django messages format nicely with Bootstrap3
MESSAGE_TAGS = {
    messages.DEBUG: 'debug',
    messages.INFO: 'info',
    messages.SUCCESS: 'success',
    messages.WARNING: 'warning',
    messages.ERROR: 'danger',
}

# static files and media
# Note: ASSETS_ROOT is not a Django setting, but it is referenced by MEDIA_ROOT, which is a Django setting
# and it appears ASSETS_ROOT is a environment variable available in deployed environments. For those reasons,
# including it in the Django settings section
ASSETS_ROOT = env('DJANGO_ASSETS_ROOT', default='/code/hhs_oauth_server/..')

MEDIA_ROOT = os.path.join(ASSETS_ROOT, 'media')

static_folder = os.path.join(BASE_DIR, 'static')

STATICFILES_DIRS = [
    ('bluebutton-css/dist', os.path.join(static_folder, 'bluebutton-css', 'dist')),
    # TODO don't need README.md
    ('bluebutton-css/fonts', os.path.join(static_folder, 'bluebutton-css', 'fonts')),
    ('bluebutton-css/images', os.path.join(static_folder, 'bluebutton-css', 'images')),
    ('design-system/package/css', os.path.join(static_folder, 'design-system', 'package', 'css')),
    ('img', os.path.join(static_folder, 'img')),
    ('js', os.path.join(static_folder, 'js')),
    ('font-awesome/css', os.path.join(static_folder, 'font-awesome', 'css')),
    ('font-awesome/fonts', os.path.join(static_folder, 'font-awesome', 'fonts')),
    ('swagger-ui-4.15.5-dist', os.path.join(static_folder, 'swagger-ui-4.15.5-dist')),
    os.path.join(static_folder, 'api-docs'),
]

# security
SECRET_KEY = env('DJANGO_SECRET_KEY')
if SECRET_KEY == 'FAKE_SECRET_KEY_YOU_MUST_SET_DJANGO_SECRET_KEY_VAR':
    print('WARNING: Generate your secret key and set in environment variable: DJANGO_SECRET_KEY')

SESSION_COOKIE_AGE = 5400
SESSION_COOKIE_SECURE = env.bool('DJANGO_SECURE_SESSION', default=True)
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

# 20251029 NOTE: Setting this to `False` may disable all
# CSS styling in the application when working locally.
# See:
# * https://stackoverflow.com/questions/5836674/why-does-debug-false-setting-make-my-django-static-files-access-fail
# * https://forum.djangoproject.com/t/django-static-files-in-deployment-debug-false/16675
DEBUG = env.bool('DEBUG', default=False)

# SUPPRESSING WARNINGS TO QUIET THE LAUNCH PROCESS
# We want the launch to generally be quiet, and only tell us things
# that worked, or announce genuine errors.
# We currently have around 6 warnings on URL endpoints.
#
# https://stackoverflow.com/questions/41449814/django-url-warning-urls-w002
# We can either use APPEND_SLASH or SILENCE_SYSTEM_CHECKS to quiet some warnings
# around trailing slashes in URLs. There is no risk/danger/problem with having
# them---Django is just opinionated.
#
# By using the SILENCE_SYSTEM_CHECKS, we just suppress warnings like
#
# ?: (urls.W002) Your URL pattern '/bfd/?$' has a route beginning with a '/'.
# Remove this slash as it is unnecessary. If this pattern is targeted in an
# include(), ensure the include() pattern has a trailing '/'.
SILENCED_SYSTEM_CHECKS = ['urls.W002']
#
# If we use APPEND_SLASH, it also suppresses the warnings, but it also
# changes Django's behavior. For example,
#
# localhost:8000/admin
#
# no longer works. You MUST then use
#
# localhost:8000/admin/
#
# Because this changes behavior, we should either
#
# 1. Update our URL pattern rules, or
# 2. Suppress the warnings, as they do not represent a security issue
#
# But should not change app behavior unless we test that thoroughly.
# APPEND_SLASH = False


###############################################################################
# PACKAGE SETTINGS
###############################################################################

# Django Oauth Toolkit settings and customizations
OAUTH2_PROVIDER_APPLICATION_MODEL = 'dot_ext.Application'
OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL = 'oauth2_provider.AccessToken'
OAUTH2_PROVIDER = {
    'PKCE_REQUIRED': False,
    'OAUTH2_VALIDATOR_CLASS': 'apps.dot_ext.oauth2_validators.SingleAccessTokenValidator',
    'OAUTH2_SERVER_CLASS': 'apps.dot_ext.oauth2_server.Server',
    'SCOPES_BACKEND_CLASS': 'apps.dot_ext.scopes.CapabilitiesScopes',
    'OAUTH2_BACKEND_CLASS': 'apps.dot_ext.oauth2_backends.OAuthLibSMARTonFHIR',
    'ALLOWED_REDIRECT_URI_SCHEMES': ['https', 'http'],
    'CLIENT_ID_GENERATOR_CLASS': 'oauth2_provider.generators.ClientIdGenerator',
    'CLIENT_SECRET_GENERATOR_CLASS': 'oauth2_provider.generators.ClientSecretGenerator',
    'APPLICATION_ADMIN_CLASS': 'apps.dot_ext.admin_overrides.ValidatedApplicationAdmin',
}

GRANT_AUTHORIZATION_CODE = 'authorization-code'
GRANT_IMPLICIT = 'implicit'
GRANT_TYPES = (
    (GRANT_AUTHORIZATION_CODE, _('Authorization code')),
    (GRANT_IMPLICIT, _('Implicit')),
)

REST_FRAMEWORK = {
    'DEFAULT_THROTTLE_RATES': {
        'token': env('TOKEN_THROTTLE_RATE', default='100000/s'),
    },
    'EXCEPTION_HANDLER': 'apps.logging.exception_handler.custom_exception_handler',
}

# CORS settings
# In local development we default to allowing all origins for convenience.
CORS_ORIGIN_ALLOW_ALL = env.bool('CORS_ORIGIN_ALLOW_ALL', default=True)
# TODO: Uncomment once Fargate migration is complete and we would have a better sense of what allowed origins would be.
# Once a Fargate post migration ticket is created, this should be addressed then.
# It is a possible security hardening that can be decided upon later.
# _CORS_ALLOWED = env("CORS_ALLOWED_ORIGINS", "")
# CORS_ALLOWED_ORIGINS = [o.strip() for o in _CORS_ALLOWED.split(",") if o.strip()]

# # Restrict allowed HTTP methods and headers for CORS
# CORS_ALLOW_METHODS = [
#     "GET",
#     "POST",
#     "PUT",
#     "PATCH",
#     "DELETE",
#     "OPTIONS",
# ]

# CORS_ALLOW_HEADERS = (
#     "accept",
#     "authorization",
#     "content-type",
#     "user-agent",
#     "x-csrftoken",
#     "x-requested-with",
# )

# Failed Login Attempt Module: AXES
# Either integer or timedelta.
# If integer interpreted, as hours
AXES_COOLOFF_TIME = datetime.timedelta(minutes=30)
AXES_FAILURE_LIMIT = 5
AXES_LOGIN_FAILURE_LIMIT = 5
AXES_LOCK_OUT_AT_FAILURE = True
# 2025-12-08 AXES_ONLY_USER_FAILURES is deprecated
# AXES_ONLY_USER_FAILURES = True
AXES_USERNAME_FORM_FIELD = 'username'

# Waffle
WAFFLE_FLAG_MODEL = 'core.Flag'


###############################################################################
# BLUE BUTTON CUSTOM SETTINGS
###############################################################################

PASSWORD_HASH_ITERATIONS = env.int('DJANGO_PASSWORD_HASH_ITERATIONS', default=200000)

# Used for testing for optional apps in templates without causing a crash
# used in SETTINGS_EXPORT below.
OPTIONAL_INSTALLED_APPS = [
    '',
]

if env('OPTIONAL_INSTALLED_APPS', default=False):
    OPTIONAL_INSTALLED_APPS += env('OPTIONAL_INSTALLED_APPS')

# Option for local development to pretty print/format JSON logging
LOG_JSON_FORMAT_PRETTY = env.bool('DJANGO_LOG_JSON_FORMAT_PRETTY', default=False)

# Set the theme
THEME = THEMES[THEME_SELECTED]

APPLICATION_TITLE = env('DJANGO_APPLICATION_TITLE', default='Blue Button API')
ORGANIZATION_TITLE = env('DJANGO_ORGANIZATION_TITLE', default='The U.S. Centers for Medicare & Medicaid Services (CMS)')
ORGANIZATION_URI = env('DJANGO_ORGANIZATION_URI', default='https://cms.gov')

POLICY_URI = 'https://www.cms.gov/about-cms/web-policies-important-links/web-policies/privacy'
POLICY_TITLE = 'Privacy Policy'
TOS_URI = 'https://bluebutton.cms.gov/terms'
TOS_TITLE = 'Terms of Service'
TAG_LINE_1 = 'Share your Medicare data'
TAG_LINE_2 = 'with applications, organizations, and people you trust.'
EXPLAINATION_LINE = (
    'This service allows Medicare beneficiaries to connect their health data to applications of their choosing.'
)

# LINKS TO DOCS
DEVELOPER_DOCS_URI = 'https://bluebutton.cms.gov/developers'
DEVELOPER_DOCS_TITLE = 'Documentation'

DISCLOSURE_TEXT = """
    This system is provided for use by 3rd party application developers
    to register a beneficiary-facing application.  See the documentation
    for more information on proper use. Unauthorized or improper use of this
    system or its data may result in disciplinary action, as well as civil
    and criminal penalties. This system may be monitored, recorded and
    subject to audit.
"""

# Application model settings
APP_LOGO_SIZE_MAX = env.int('DJANGO_APP_LOGO_SIZE_MAX', default=100)
APP_LOGO_WIDTH_MAX = env.int('DJANGO_APP_LOGO_WIDTH_MAX', default=512)
APP_LOGO_HEIGHT_MAX = env.int('DJANGO_APP_LOGO_HEIGHT_MAX', default=512)

# Application label slugs to exclude from externally
# published lists, like those used for internal use testing.
APP_LIST_EXCLUDE = env.list('DJANGO_APP_LIST_EXCLUDE', default=['internal-use'])


HOSTNAME_URL = env('HOSTNAME_URL', default='http://localhost:8000')

FHIR_CLIENT_CERTSTORE = env(
    'DJANGO_FHIR_CERTSTORE',
    default=os.path.join(BASE_DIR, env('DJANGO_FHIR_CERTSTORE_REL', default='../tmp/certstore')),
)

FHIR_SERVER = {
    # Strip trailing '/' from all URLs. We expect hostnames/paths to *not* have a trailing slash
    # throughout the codebase. Allowing a '/' through at the end here will create many situations where
    # URLs have a "//" embedded within them, and may cause problems for tests and other substring matches.
    'FHIR_URL': env('FHIR_URL', default='https://invalid_fhir_url.gov').rstrip('/'),
    'FHIR_URL_V3': env('FHIR_URL_V3', default='https://invalid_fhir_url_v3.gov').rstrip('/'),
    'CERT_FILE': os.path.join(FHIR_CLIENT_CERTSTORE, env('FHIR_CERT_FILE', default='ca.cert.pem')),
    'KEY_FILE': os.path.join(FHIR_CLIENT_CERTSTORE, env('FHIR_KEY_FILE', default='ca.key.nocrypt.pem')),
    'CLIENT_AUTH': True,
}

# The mock FHIR endpoint is a hostname used in many tests. It was previously a host
# ending in "hhscloud.us," which in theory could now be domain squatted. We replace
# this hostname with a valid hostname (or, a very clearly *invalid*/non-squattable hostname).
# The hostname is ultimately used in a mock, and therefore does not strictly need to exist
# or be correct. But, it does need to be consistent.
MOCK_FHIR_ENDPOINT_HOSTNAME = urlparse(FHIR_SERVER['FHIR_URL']).hostname
MOCK_FHIR_V3_ENDPOINT_HOSTNAME = urlparse(FHIR_SERVER['FHIR_URL_V3']).hostname

SIGNUP_TIMEOUT_DAYS = env.int('SIGNUP_TIMEOUT_DAYS', default=7)

# Move Admin to a variable url location
ADMIN_PREPEND_URL = env('DJANGO_ADMIN_PREPEND_URL', default='')

ALLOW_END_USER_EXTERNAL_AUTH = 'B'
EXTERNAL_AUTH_NAME = 'Medicare.gov'

# SLSx settings
SLSX_CLIENT_ID = env('DJANGO_SLSX_CLIENT_ID', default='bb2api')
SLSX_CLIENT_SECRET = env('DJANGO_SLSX_CLIENT_SECRET', default='xxxxx')

# ACA token for SLSX_TOKEN_ENDPOINT
MEDICARE_SLSX_AKAMAI_ACA_TOKEN = env('DJANGO_MEDICARE_SLSX_AKAMAI_ACA_TOKEN', default='')

MEDICARE_SLSX_REDIRECT_URI = env(
    'DJANGO_MEDICARE_SLSX_REDIRECT_URI', default='http://localhost:8000/mymedicare/sls-callback'
)

MEDICARE_SLSX_LOGIN_URI = env(
    'DJANGO_MEDICARE_SLSX_LOGIN_URI', default='https://test.medicare.gov/sso/authorize?client_id=bb2api'
)
SLSX_HEALTH_CHECK_ENDPOINT = env('DJANGO_SLSX_HEALTH_CHECK_ENDPOINT', default='https://test.accounts.cms.gov/health')
SLSX_TOKEN_ENDPOINT = env('DJANGO_SLSX_TOKEN_ENDPOINT', default='https://test.medicare.gov/sso/session')
SLSX_SIGNOUT_ENDPOINT = env('DJANGO_SLSX_SIGNOUT_ENDPOINT', default='https://test.medicare.gov/sso/signout')
SLSX_USERINFO_ENDPOINT = env('DJANGO_SLSX_USERINFO_ENDPOINT', default='https://test.accounts.cms.gov/v1/users')
SLSX_RELATIONSHIPS_ENDPOINT = env(
    'DJANGO_SLSX_RELATIONSHIPS_ENDPOINT',
    default='https://test.medicare.gov/account/api/proxy/relationship?my-position=user',
)
# SSL verify for internal endpoints can't currently use SSL verification (this may change in the future)
SLSX_VERIFY_SSL_INTERNAL = env.bool('DJANGO_SLSX_VERIFY_SSL_INTERNAL', default=False)
SLSX_VERIFY_SSL_EXTERNAL = env.bool('DJANGO_SLSX_VERIFY_SSL_EXTERNAL', default=False)

# CSP (Credential Service Provider) JWKS URLs used to validate IAL id_tokens from
# CLEAR / ID.me. These are configured per environment: the 'prod' TARGET_ENV uses
# the production ("higher") trust anchors, all other environments use the sandbox
# ("lower") trust anchors. The active tier is selected in apps/dot_ext/constants.py.
CLEAR_HIGHER_JWKS_URL = env(
    'DJANGO_CLEAR_HIGHER_JWKS_URL', default='https://verified.clearme.com/integrations/.well-known/jwks.json'
)
CLEAR_LOWER_JWKS_URL = env(
    'DJANGO_CLEAR_LOWER_JWKS_URL', default='https://verified-sandbox.clearme.com/integrations/.well-known/jwks.json'
)
IDME_HIGHER_JWKS_URL = env('DJANGO_IDME_HIGHER_JWKS_URL', default='https://api.id.me/oidc/.well-known/jwks')
IDME_LOWER_JWKS_URL = env('DJANGO_IDME_LOWER_JWKS_URL', default='https://api.idmelabs.com/oidc/.well-known/jwks')

# Message returned to bene for API exceptions related to medicare login/SLS
MEDICARE_ERROR_MSG = 'An error occurred connecting to medicare.gov account'

# Change these for production
USER_ID_SALT = env('DJANGO_USER_ID_SALT', default='6E6F747468657265616C706570706572')

# HETS related env vars
HETS_NPI = env('HETS_NPI', default=None)
HETS_SUBMITTER_ID = env('HETS_SUBMITTER_ID', default=None)
HETS_MIME_URL = env('HETS_MIME_URL', default=None)
HETS_CERT_PEM_B64 = env('HETS_CERT_PEM_B64', default=None)
HETS_KEY_B64 = env('HETS_KEY_B64', default=None)


# Check type for cases where this is an INT in local development
iterations = env.int('DJANGO_USER_ID_ITERATIONS', default=None)
if iterations:
    if isinstance(iterations, int):
        USER_ID_ITERATIONS = iterations
    elif isinstance(iterations, str):
        USER_ID_ITERATIONS = int(iterations)
else:
    # Default for local development when ENV not set
    USER_ID_ITERATIONS = 2


BLOCK_HTTP_REDIRECT_URIS = False

our_target_env = env('TARGET_ENV', default='local')
if our_target_env in ['test', 'impl', 'prod']:
    AWS_S3_CUSTOM_DOMAIN = env('AWS_S3_CUSTOM_DOMAIN')
    STATICFILES_LOCATION = 'static/'
    MEDIAFILES_LOCATION = 'media/'
    STATIC_URL = 'https://%s%s' % (AWS_S3_CUSTOM_DOMAIN, STATICFILES_LOCATION)
    AWS_STORAGE_BUCKET_NAME = env('AWS_STORAGE_BUCKET_NAME')
    STORAGES = {
        'default': {
            'BACKEND': 'hhs_oauth_server.s3_storage.MediaStorage',
        },
        'staticfiles': {
            'BACKEND': 'hhs_oauth_server.s3_storage.StaticStorage',
        },
    }
    MEDIA_URL = 'https://%s/%s' % (AWS_S3_CUSTOM_DOMAIN, MEDIAFILES_LOCATION)
    # Email config
    SEND_EMAIL = True
    CSRF_COOKIE_SECURE = True
else:
    # Setup S3 media storage only for local docker testing.
    # We are hardcoding against an s3mock in our local stack
    # THIS HAS TO BE LOCALHOST
    # Why? Because our templates want to look up our data at
    # localhost:9090, which is where s3mock exposes itself for read/write.
    # But, we have to use a different URL in the options below, because
    # Django has to write to the docker-internal name of `s3mock`
    AWS_S3_ENDPOINT_URL = 'http://localhost:9090'
    AWS_STORAGE_BUCKET_NAME = 'django'
    AWS_ACCESS_KEY_ID = 'not-a-key-id'
    AWS_SECRET_ACCESS_KEY = 'not-a-secret'
    AWS_S3_CUSTOM_DOMAIN = None
    AWS_S3_SECURE_URLS = False
    MEDIAFILES_LOCATION = 'media/'
    STATICFILES_LOCATION = 'static/'
    MEDIA_URL = 'http://localhost:9090/django/media/'
    STATIC_URL = 'http://localhost:9090/django/static/'

    STORAGES = {
        'default': {
            'BACKEND': 'hhs_oauth_server.s3_storage.MediaStorage',
            'OPTIONS': {
                'endpoint_url': AWS_S3_ENDPOINT_URL,
                'access_key': AWS_ACCESS_KEY_ID,
                'secret_key': AWS_SECRET_ACCESS_KEY,
                'bucket_name': AWS_STORAGE_BUCKET_NAME,
            },
        },
        'staticfiles': {
            'BACKEND': 'hhs_oauth_server.s3_storage.StaticStorage',
            'OPTIONS': {
                'endpoint_url': AWS_S3_ENDPOINT_URL,
                'access_key': AWS_ACCESS_KEY_ID,
                'secret_key': AWS_SECRET_ACCESS_KEY,
                'bucket_name': AWS_STORAGE_BUCKET_NAME,
            },
        },
    }

# PROD Access Credentialing
# TTL (time to live, in minutes) for a bb2 generated unique and one time use url to be shared with on boarding app
# for obtaining app credentials i.e. client id and client secret
CREDENTIALS_REQUEST_URL_TTL = 5
