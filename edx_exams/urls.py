"""
edx_exams URL Configuration.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  url(r'^$', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  url(r'^$', Home.as_view(), name='home')
Including another URLconf
    1. Add an import:  from blog import urls as blog_urls
    2. Add a URL to urlpatterns:  url(r'^blog/', include(blog_urls))
"""

import os

from auth_backends.urls import oauth2_urlpatterns
from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView
from drf_yasg.views import get_schema_view
from edx_api_doc_tools import get_docs_urls, make_api_info
from rest_framework.permissions import IsAdminUser

from edx_exams.apps.api import urls as api_urls
from edx_exams.apps.core import views as core_views
from edx_exams.apps.lti import urls as lti_urls

admin.autodiscover()

urlpatterns = oauth2_urlpatterns + [
    path('admin/', admin.site.urls),
    path('api/', include(api_urls)),
    path('auto_auth/', core_views.AutoAuth.as_view(), name='auto_auth'),
    path('', include('csrf.urls')),  # Include csrf urls from edx-drf-extensions
    path('health/', core_views.Health.as_view(), name='health'),
    path('lti/', include(lti_urls)),
    path('lti/', include('lti_consumer.plugin.urls')),
    # url for the exam inside the Proctorio browser extension the browser will fall through
    # to this redirect if the browser extension is not installed
    path('browser_lock/', TemplateView.as_view(template_name='proctorio_download.html'), name='browser_lock'),
]

if settings.DEBUG and os.environ.get('ENABLE_DJANGO_TOOLBAR', False):  # pragma: no cover
    # Disable pylint import error because we don't install django-debug-toolbar
    # for CI build
    import debug_toolbar  # pylint: disable=import-error
    urlpatterns.append(path('__debug__/', include(debug_toolbar.urls)))

api_info = make_api_info(
    title='edX Exams API',
    version='v0',
    description='A REST API for interacting with the edX exams service.'
)

# edx_api_doc_tools.make_docs_urls always makes the docs public, so build the view here to restrict it to staff.
docs_schema_view = get_schema_view(
    api_info,
    public=True,  # show every endpoint, regardless of the permissions of the staff user
    permission_classes=(IsAdminUser,),
    patterns=[path('health/', core_views.Health.as_view(), name='health'), path('api/', include(api_urls))],
)

urlpatterns += get_docs_urls(
    docs_data_view=docs_schema_view.without_ui(),
    docs_ui_view=docs_schema_view.with_ui('swagger'),
)
