import re
import secrets
from urllib.parse import urlsplit

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from waffle.testutils import override_switch

from apps.accounts.models import UserProfile
from apps.constants import USER_TYPE_DEV


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class PasswordResetTestCase(TestCase):
    """
    Test Password Reset FunctionalityDeveloper Account Can Create Applications
    """

    def setUp(self):

        u = User.objects.create_user(
            username='fred',
            first_name='Fred',
            last_name='Flinstone',
            email='fred@example.com',
            password='foobar',
        )
        UserProfile.objects.create(user=u, user_type=USER_TYPE_DEV, create_applications=True)
        self.client = Client()

    @override_switch('login', active=True)
    def test_password_reset_valid_user(self):
        url = reverse('forgot_password')
        form_data = {'email': 'fred@example.com'}
        response = self.client.post(url, form_data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('/v1/accounts/password-reset-confirm/', mail.outbox[0].body)
        self.assertIn('/v1/accounts/password-reset-confirm/', mail.outbox[0].alternatives[0].content)

    @override_switch('login', active=True)
    def test_password_reset_invalid_user(self):
        url = reverse('forgot_password')
        form_data = {'email': 'derf@example.com'}
        response = self.client.post(url, form_data, follow=True)
        self.assertRedirects(
            response,
            '/v1/accounts/password-reset-done',
            status_code=302,
            target_status_code=200,
            msg_prefix='',
            fetch_redirect_response=True,
        )

    @override_switch('enable_v1', active=False)
    @override_switch('login', active=True)
    def test_password_reset_v2_without_v1(self):
        response = self.client.get(reverse('forgot_password_v2'))
        self.assertContains(response, '<form class="well ds-u-margin-y--3" method="post" action="">')

        response = self.client.post(response.request['PATH_INFO'], {'email': 'fred@example.com'})
        self.assertRedirects(response, reverse('password_reset_done_v2'))
        self.assertEqual(len(mail.outbox), 1)

        reset_url = re.search(r'https?://\S+/v2/accounts/password-reset-confirm/\S+', mail.outbox[0].body)
        self.assertIsNotNone(reset_url)
        reset_url = reset_url.group()
        self.assertIn(reset_url, mail.outbox[0].alternatives[0].content)
        response = self.client.get(urlsplit(reset_url).path)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith('/v2/accounts/password-reset-confirm/'))
        response = self.client.get(response.url)
        self.assertContains(response, 'Enter New Password')

        password = f'{secrets.token_hex(16)}AaBb1!'
        response = self.client.post(
            response.request['PATH_INFO'],
            {'new_password1': password, 'new_password2': password},
        )
        self.assertRedirects(response, reverse('password_reset_complete_v2'))
        self.assertTrue(User.objects.get(username='fred').check_password(password))
