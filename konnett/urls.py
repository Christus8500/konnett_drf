"""
URL configuration for konnett project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.views.generic import TemplateView
from drf_spectacular.views import (
    SpectacularAPIView, SpectacularRedocView, SpectacularSwaggerView,
)
from rest_framework.permissions import AllowAny, IsAdminUser

from apps.core.views import AppConfigView, LegalPageView


schema_permissions = [AllowAny] if settings.DEBUG else [IsAdminUser]

api_v1 = [
    path("accounts/", include("apps.accounts.urls")),
    path("customers/", include("apps.customers.urls")),
    path("providers/", include("apps.providers.urls")),
    path("services/", include("apps.services.urls")),
    path("jobs/", include("apps.jobs.urls")),
    path("konnett_points/", include("apps.konnett_points.urls")),
    path("mails/", include("apps.mails.urls")),
    path("config/", AppConfigView.as_view(), name="app-config"),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include(api_v1)),
    # Endpoint for API performance monitoring (Only accessible to admins, see settings)
    path("silk/", include("silk.urls", namespace="silk")),
    # API documentation(Admins only)
    path("api/schema/", SpectacularAPIView.as_view(permission_classes=schema_permissions), name="schema"),
    path("api/schema/swagger-ui/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/schema/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    # Public web pages
    path("legal/terms/", LegalPageView.as_view(template_name="legal/terms.html", page="terms"), name="legal-terms"),
    path("legal/privacy/", LegalPageView.as_view(template_name="legal/privacy.html", page="privacy"), name="legal-privacy"),
    path("legal/delete-account/", LegalPageView.as_view(template_name="legal/delete_account.html", page="delete"), name="legal-delete-account"),
]

landing = TemplateView.as_view(template_name="konnett-links.html")
urlpatterns += [
    path("landing/", landing),
    path("landing/<str:action>", landing),
    path("landing/<str:action>/", landing),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
