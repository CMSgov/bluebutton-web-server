from django.http import HttpRequest
from django.urls import reverse
from waffle.testutils import override_switch

from apps.test import BaseApiTest


@override_switch('enable_v1', active=True)
@override_switch('enable_v2', active=True)
class TestDOTTemplates(BaseApiTest):
    def test_application_list_template_override(self):
        """
        Test that the application list template is overridden.
        """
        self._create_user('john', '123456')
        request = HttpRequest()
        self.client.login(request=request, username='john', password='123456')
        response = self.client.get(reverse('oauth2_provider_v2:list-v2'))
        self.assertEqual(response.status_code, 200)

    def test_application_detail_template_override(self):
        """
        Test that the application detail is overridden.
        """
        user = self._create_user('john', '123456')
        request = HttpRequest()
        self.client.login(request=request, username='john', password='123456')
        # create an application
        app = self._create_application('john_app', user=user)
        response = self.client.get(reverse('oauth2_provider_v2:detail-v2', args=[app.pk]))
        self.assertEqual(response.status_code, 200)

    def test_application_confirm_delete_template_override(self):
        """
        Test that the application confirm_delete is overridden.
        """
        user = self._create_user('john', '123456')
        request = HttpRequest()
        self.client.login(request=request, username='john', password='123456')
        # create an application
        app = self._create_application('john_app', user=user)
        response = self.client.get(reverse('oauth2_provider_v2:delete-v2', args=[app.pk]))
        self.assertEqual(response.status_code, 200)

    def test_application_update_template_override(self):
        """
        Test that the application update is overridden.
        """
        user = self._create_user('john', '123456')
        request = HttpRequest()
        self.client.login(request=request, username='john', password='123456')
        # create an application
        app = self._create_application('john_app', user=user)
        response = self.client.get(reverse('oauth2_provider_v2:update-v2', args=[app.pk]))
        self.assertEqual(response.status_code, 200)

    def test_application_registration_template_override(self):
        """
        Test that the application registration is overridden.
        """
        self._create_user('john', '123456')
        request = HttpRequest()
        self.client.login(request=request, username='john', password='123456')
        response = self.client.get(reverse('oauth2_provider_v2:register-v2'))
        self.assertEqual(response.status_code, 200)
