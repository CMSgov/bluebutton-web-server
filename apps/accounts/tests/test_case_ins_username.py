from django.contrib.auth.models import User
from django.http import HttpRequest
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from waffle.testutils import override_switch

from apps.accounts.models import UserProfile
from apps.constants import USER_TYPE_DEV


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class CheckCaseInsensitiveUsernameTestCase(TestCase):
    """
    Test  username is always forces to lowercase.
    """

    def setUp(self):
        u = User.objects.create_user(
            username='fred@example.com',
            first_name='Fred',
            last_name='Flinstone',
            email='fred@example.com',
            password='foobar',
        )
        UserProfile.objects.create(user=u, user_type=USER_TYPE_DEV, create_applications=True)
        self.client = Client()

    def test_page_loads(self):
        request = HttpRequest()
        self.client.login(request=request, username='fred@example.com', password='foobar')
        url = reverse('account_settings')
        response = self.client.get(url, follow=True)
        self.assertEqual(response.status_code, 200)

    def test_all_fields_required(self):
        request = HttpRequest()
        self.client.login(request=request, username='fred@example.com', password='foobar')
        url = reverse('account_settings')
        form_data = {
            'username': '',
            'email': 'fred@example.com',
            'first_name': '',
            'last_name': '',
            'organization_name': 'Flinstone INC.',
        }
        response = self.client.post(url, form_data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This field is required.')

    def test_username_forced_to_lower(self):
        request = HttpRequest()
        self.client.login(request=request, username='fred@example.com', password='foobar')
        url = reverse('account_settings')
        form_data = {
            'username': 'FRED@Example.com',
            'email': 'fred@example.com',
            'first_name': 'Fred',
            'last_name': 'Flinstone',
            'organization_name': 'Flinstone INC.',
        }
        response = self.client.post(url, form_data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'fred@example.com')

    def test_settings_redirect_depends_on_v1_switch(self):
        self.client.force_login(User.objects.get(username='fred@example.com'))
        form_data = {
            'username': 'fred@example.com',
            'email': 'fred@example.com',
            'first_name': 'Fred',
            'last_name': 'Flinstone',
            'organization_name': 'Flinstone INC.',
        }
        for enabled, target in ((True, 'account_settings'), (False, 'account_settings_v2')):
            with self.subTest(enable_v1=enabled), override_switch('enable_v1', active=enabled):
                response = self.client.post(reverse('account_settings_v2'), form_data)
                self.assertRedirects(response, reverse(target))
