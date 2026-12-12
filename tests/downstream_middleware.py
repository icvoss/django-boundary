"""Stand-ins for another package's request middleware (BR-CTX-011).

``UsingMiddleware`` is the supported pattern: pick a tenant, then wrap
``get_response`` in ``TenantContext.using()``. ``CopiedSkipOnAtomicRequestsMiddleware``
reproduces the pre-#40 logic that icv-tenants 0.1.0rc1 and icv-identity 1.6.x
copied: skip the transaction when ``ATOMIC_REQUESTS`` is on, then call
``TenantContext.set()``. The tests keep the second one to prove the hazard the
first one avoids, so the documented advice stays falsifiable.
"""

from django.db import connections, transaction

from boundary.conf import boundary_settings
from boundary.context import TenantContext


def _pick_tenant(request):
    from boundary_testapp.models import Tenant

    tenant_id = request.headers.get("X-Tenant-Id")
    if not tenant_id:
        return None
    return Tenant.objects.get(pk=tenant_id)


class UsingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = _pick_tenant(request)
        if tenant is None:
            return self.get_response(request)
        with TenantContext.using(tenant):
            return self.get_response(request)


class CopiedSkipOnAtomicRequestsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = _pick_tenant(request)
        if tenant is None:
            return self.get_response(request)
        if boundary_settings.WRAP_ATOMIC and not connections["default"].settings_dict.get("ATOMIC_REQUESTS", False):
            with transaction.atomic():
                return self._call(request, tenant)
        return self._call(request, tenant)

    def _call(self, request, tenant):
        token = TenantContext.set(tenant)
        try:
            return self.get_response(request)
        finally:
            TenantContext.clear(token)
