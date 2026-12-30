from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory

from apps.constants import CLIENT_CREDENTIALS, TOKEN_EXCHANGE
from apps.dot_ext.oauth2_backends import OAuthLibSMARTonFHIR


@pytest.mark.parametrize('grant_type', [CLIENT_CREDENTIALS, TOKEN_EXCHANGE])
@patch('apps.dot_ext.oauth2_backends.set_session_auth_flow_trace_value')
@patch('apps.dot_ext.oauth2_backends.update_session_auth_flow_trace_from_request')
@patch('apps.dot_ext.oauth2_backends.OAuthLibCore.create_token_response')
def test_create_token_response_traces_grant_type(
    mock_super_create_token_response, mock_update_trace_from_request, mock_set_trace_value, grant_type
):
    """client_credentials and token exchange requests record their grant type in the session auth flow trace."""
    mock_super_create_token_response.return_value = ('uri', {}, '{}', 400)
    request = RequestFactory().post('/v3/o/token', {'grant_type': grant_type})
    request.session = MagicMock()

    OAuthLibSMARTonFHIR(server=MagicMock()).create_token_response(request)

    mock_update_trace_from_request.assert_called_once_with(request)
    mock_set_trace_value.assert_called_once_with(request, 'auth_grant_type', grant_type)
