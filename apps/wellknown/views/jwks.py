import json
import os
from functools import lru_cache

from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import Http404, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from jwt import PyJWK
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from jwt.exceptions import PyJWKError

from apps.constants import AUTH_SIGNING_ALG_ES384, CLIENT_CREDENTIALS_ACCEPTED_JWT_ALGORITHMS

JWKS_PRIVATE_KEY_PEM_RSA = 'JWKS_PRIVATE_KEY_PEM_RSA'
JWKS_PRIVATE_KEY_PEM_EC = 'JWKS_PRIVATE_KEY_PEM_EC'
JWKS_PUBLIC_KEY_PEM = 'JWKS_PUBLIC_KEY_PEM'


def _load_private_key_from_env(env_var: str, key_type: type):
    """Load the PEM private key in ``env_var``, or return ``None`` when it is unset."""
    pem = os.getenv(env_var, '').strip()
    if not pem:
        return None

    key = load_pem_private_key(pem.encode('utf-8'), password=None)
    if not isinstance(key, key_type):
        raise ImproperlyConfigured(f'{env_var} must be a PEM encoded {key_type.__name__}.')
    if isinstance(key, ec.EllipticCurvePrivateKey) and not isinstance(key.curve, ec.SECP384R1):
        raise ImproperlyConfigured(f'{env_var} must be a P-384 EC private key for {AUTH_SIGNING_ALG_ES384}.')
    return key


# the lru_cache is used so that the possible creation of keypairs only happens once
@lru_cache(maxsize=1)
def _local_private_keys() -> tuple:
    """Return the ``(rsa_key, ec_key)`` private keys used to sign ``client_assertion`` JWTs.

    ``JWKS_PRIVATE_KEY_PEM_RSA`` and ``JWKS_PRIVATE_KEY_PEM_EC`` (P-384) supply the keys. Deployed
    environments (test, sandbox, prod) source them from AWS Secrets Manager, paired with the public
    JWKS in ``JWKS_PUBLIC_KEY_PEM``. Locally they are ephemeral keys generated each time the containers
    are spun up; any key left unset is generated here.
    """
    rsa_key = _load_private_key_from_env(JWKS_PRIVATE_KEY_PEM_RSA, rsa.RSAPrivateKey)
    ec_key = _load_private_key_from_env(JWKS_PRIVATE_KEY_PEM_EC, ec.EllipticCurvePrivateKey)

    if rsa_key is None:
        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=4096)
    if ec_key is None:
        ec_key = ec.generate_private_key(ec.SECP384R1())

    return rsa_key, ec_key


def _configured_jwks() -> dict | None:
    """Return the public JWKS document from ``JWKS_PUBLIC_KEY_PEM`` (AWS Secrets Manager), if set."""
    public_jwks = os.getenv(JWKS_PUBLIC_KEY_PEM, '').strip()
    return json.loads(public_jwks) if public_jwks else None


def _local_jwks() -> dict:
    """Build a public-only JWKS for local development, one key per accepted JWT algorithm."""
    rsa_key, ec_key = _local_private_keys()

    keys = []
    for alg in CLIENT_CREDENTIALS_ACCEPTED_JWT_ALGORITHMS:
        algorithm = ECAlgorithm if alg == AUTH_SIGNING_ALG_ES384 else RSAAlgorithm
        public_key = (ec_key if alg == AUTH_SIGNING_ALG_ES384 else rsa_key).public_key()
        jwk = algorithm.to_jwk(public_key, as_dict=True)
        jwk.update({'use': 'sig', 'alg': alg, 'kid': _local_kid(alg)})
        keys.append(jwk)
    return {'keys': keys}


def _local_kid(alg: str) -> str:
    return f'local-jwks-{alg.lower()}'


def _configured_kid(jwks: dict, alg: str, private_key) -> str:
    """Find the ``kid`` of the public key in ``jwks`` that pairs with ``private_key`` for ``alg``."""
    public_numbers = private_key.public_key().public_numbers()
    for jwk in jwks.get('keys', []):
        if jwk.get('alg', alg) != alg:
            continue
        try:
            public_key = PyJWK(jwk, algorithm=alg).key
        except PyJWKError:
            continue
        if public_key.public_numbers() == public_numbers:
            return jwk['kid']

    raise ImproperlyConfigured(
        f'{JWKS_PUBLIC_KEY_PEM} has no {alg} key matching the configured JWKS private key for {alg}.'
    )


def get_local_signing_key_and_kid(alg: str) -> tuple:
    """Return the ``(private_key, kid)`` that signs for ``alg``, matching the key served by ``jwks_json``."""
    rsa_key, ec_key = _local_private_keys()
    private_key = ec_key if alg == AUTH_SIGNING_ALG_ES384 else rsa_key

    jwks = _configured_jwks()
    if jwks is None:
        return private_key, _local_kid(alg)
    return private_key, _configured_kid(jwks, alg, private_key)


@never_cache
@require_GET
def jwks_json(request):
    """Serve BB2's internal JWKS at ``/.well-known/jwks.json``.

    Publishes the public keys used to validate signed ``client_assertion`` JWTs against an
    application's registered ``jwks_uri``. Deployed environments supply the JWKS document via
    ``JWKS_PUBLIC_KEY_PEM`` from AWS Secrets Manager. In the ``local`` and ``codebuild`` environments,
    with that unset, a local development JWKS is served instead. Returns 404 otherwise.
    """
    jwks = _configured_jwks()
    if jwks is not None:
        return JsonResponse(jwks)

    if getattr(settings, 'TARGET_ENV', None) in ('local', 'codebuild'):
        return JsonResponse(_local_jwks())

    raise Http404()
