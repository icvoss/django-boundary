"""URLconf for the all_tenants() admin tests (issue #95)."""

from admin_site import site
from django.urls import path

urlpatterns = [path("admin/", site.urls)]
