"""Test access to the routes of the service."""

import ddt
from django.test import TestCase
from django.urls import get_resolver
from rest_framework.permissions import AllowAny
from rest_framework.settings import api_settings

from edx_exams.apps.core.test_utils.factories import UserFactory

# DRF views that are deliberately public. Add a view here only if anonymous access is intended.
PUBLIC_VIEWS = {'Health', 'CsrfTokenView'}


def get_drf_views(url_patterns):
    """
    Yield the DRF view class of every route.
    """
    for pattern in url_patterns:
        if hasattr(pattern, 'url_patterns'):
            yield from get_drf_views(pattern.url_patterns)
        else:
            view_class = getattr(pattern.callback, 'cls', getattr(pattern.callback, 'view_class', None))
            if hasattr(view_class, 'permission_classes'):
                yield view_class


class DefaultPermissionTests(TestCase):
    """Tests of the default API permissions."""

    def test_default_permission_is_authenticated(self):
        """A view that does not set permission_classes requires authentication."""
        self.assertEqual([cls.__name__ for cls in api_settings.DEFAULT_PERMISSION_CLASSES], ['IsAuthenticated'])

    def test_only_expected_views_are_public(self):
        """No route allows anonymous access, except the views listed in PUBLIC_VIEWS."""
        public_views = {
            view_class.__name__
            for view_class in get_drf_views(get_resolver().url_patterns)
            if not view_class.permission_classes or AllowAny in view_class.permission_classes
        }
        self.assertEqual(public_views, PUBLIC_VIEWS)


@ddt.ddt
class ApiDocsTests(TestCase):
    """Tests of access to the API docs."""

    @ddt.data('/api-docs/', '/swagger.json', '/swagger.yaml')
    def test_docs_require_staff(self, url):
        """Only staff can read the API docs."""
        self.assertEqual(self.client.get(url).status_code, 401)

        self.client.force_login(UserFactory())
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(UserFactory(is_staff=True))
        self.assertEqual(self.client.get(url).status_code, 200)
