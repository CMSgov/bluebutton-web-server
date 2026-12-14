from axes.decorators import axes_dispatch
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import get_default_password_validators
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from waffle import switch_is_active

from apps.accounts.forms import AuthenticationForm
from apps.accounts.validators import PasswordReuseAndMinAgeValidator


class LoginView(LoginView):
    """
    Custom Django login view.
    """

    authentication_form = AuthenticationForm

    @method_decorator(axes_dispatch)
    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        response = super().form_valid(form)
        if response.status_code == 302:
            passwd_validators = get_default_password_validators()
            the_validator = None
            for v in passwd_validators:
                if isinstance(v, PasswordReuseAndMinAgeValidator):
                    the_validator = v
                    break
            if the_validator is not None and the_validator.password_expired(form.get_user()):
                redirect_name = (
                    'expired_password_change' if switch_is_active('enable_v1') else 'expired_password_change_v2'
                )
                return HttpResponseRedirect(reverse(redirect_name))
        return response


class PasswordChangeView(PasswordChangeView):
    """
    Custom Django password change view.
    """

    @method_decorator(axes_dispatch)
    def dispatch(self, request, *args, **kwargs):
        if 'expired-password-change' in request.path:
            messages.warning(self.request, 'Your password has expired, change password strongly recommended.')
        return super().dispatch(request, *args, **kwargs)

    @method_decorator(login_required)
    def form_valid(self, form):
        # remove password expired warning
        cur_messages = messages.get_messages(self.request)
        for m in cur_messages:
            pass
        messages.success(self.request, 'Your password was updated.')
        return super().form_valid(form)
