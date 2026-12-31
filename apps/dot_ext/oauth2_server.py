from oauthlib.oauth2.rfc6749 import errors
from oauthlib.oauth2.rfc6749.endpoints import Server as OAuthLibServer
from oauthlib.oauth2.rfc6749.grant_types import ClientCredentialsGrant

from apps.constants import TOKEN_EXCHANGE
from apps.dot_ext.constants import SECONDS_IN_ONE_HOUR
from apps.pkce.oauth2_server import PKCEServerMixin


def my_token_expires_in(request):
    """
    Function that returns the expires_in value used to create
    tokens.
    """
    return SECONDS_IN_ONE_HOUR


class TokenExchangeGrant(ClientCredentialsGrant):
    """RFC 8693 token exchange grant used to redeem SMART Permission Tickets.

    The subject_token (ticket) is validated in TokenView before this grant runs. Like client_credentials,
    the access token is issued without a refresh token; TokenView only adds one when the ticket's
    continuation allows it.
    """

    def validate_token_request(self, request):
        for validator in self.custom_validators.pre_token:
            validator(request)

        if not getattr(request, 'grant_type', None):
            raise errors.InvalidRequestError('Request is missing grant type.', request=request)

        if request.grant_type != TOKEN_EXCHANGE:
            raise errors.UnsupportedGrantTypeError(request=request)

        for param in ('grant_type', 'scope', 'subject_token', 'subject_token_type'):
            if param in request.duplicate_params:
                raise errors.InvalidRequestError(description='Duplicate %s parameter.' % param, request=request)

        self.validate_client_confidential(request)
        self.validate_grant_type(request)
        self.validate_scopes(request)

        for validator in self.custom_validators.post_token:
            validator(request)


class Server(PKCEServerMixin, OAuthLibServer):
    def __init__(
        self,
        request_validator,
        token_expires_in=None,
        token_generator=None,
        refresh_token_generator=None,
        *args,
        **kwargs,
    ):
        super(Server, self).__init__(
            request_validator,
            token_expires_in=my_token_expires_in,  # add custom expires_in callable
            token_generator=token_generator,
            refresh_token_generator=refresh_token_generator,
            *args,
            **kwargs,
        )
        self.token_exchange_grant = TokenExchangeGrant(request_validator)
        self.grant_types[TOKEN_EXCHANGE] = self.token_exchange_grant
