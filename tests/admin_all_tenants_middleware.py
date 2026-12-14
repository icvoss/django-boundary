"""The consumer-side middleware issue #95 describes, for the admin tests.

For an active staff user on ``/admin/``, enters ``admin_bypass()`` (the RLS
layer) and ``all_tenants()`` (the ORM layer) around the view. That is the
whole consumer side the issue asks for: no per-ModelAdmin ``unscoped``
workaround.

``BOUNDARY_TEST_ADMIN_MODE`` selects which contexts are entered, so the
falsifying tests can drop one half and show what breaks:

- ``"both"`` (default): ``admin_bypass()`` and ``all_tenants()``.
- ``"orm_flag"``: the single-call form, ``admin_bypass(orm=True)``.
- ``"bypass_only"``: ``admin_bypass()`` alone; the ORM filter stays.
- ``"lift_only"``: ``all_tenants()`` alone; RLS stays.

``BOUNDARY_TEST_ADMIN_TENANT_PK``, when set, also enters that tenant first,
for the "tenant A active and still sees B" acceptance item.
"""

from contextlib import ExitStack

from django.conf import settings

from boundary.context import TenantContext, admin_bypass, all_tenants


class StaffAllTenantsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if not (request.path.startswith("/admin/") and user is not None and user.is_active and user.is_staff):
            return self.get_response(request)

        mode = getattr(settings, "BOUNDARY_TEST_ADMIN_MODE", "both")
        tenant_pk = getattr(settings, "BOUNDARY_TEST_ADMIN_TENANT_PK", None)
        with ExitStack() as stack:
            if tenant_pk is not None:
                from boundary_testapp.models import Tenant

                stack.enter_context(TenantContext.using(Tenant.objects.get(pk=tenant_pk)))
            if mode == "orm_flag":
                stack.enter_context(admin_bypass(orm=True))
            else:
                if mode in ("both", "bypass_only"):
                    stack.enter_context(admin_bypass())
                if mode in ("both", "lift_only"):
                    stack.enter_context(all_tenants())
            return self.get_response(request)
