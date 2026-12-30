"""URLconf for boundary's own test suite.

Only needed for the ASGI integration test in test_middleware.py, which
drives an async view through django.test.AsyncClient and TenantMiddleware.
"""

import asyncio
import json

from django.db import connection
from django.http import HttpResponse
from django.urls import path

from boundary.context import TenantContext


def report_session_var(request):
    """Surface the raw Postgres session variable value, inside the view.

    Issue #40 probe: reads ``current_setting('app.current_tenant_id', true)``
    directly (bypassing TenantContext.get(), which only reports the
    ContextVar) so the response reveals whether the DB session variable
    actually survived from TenantMiddleware to the point Django's own
    ATOMIC_REQUESTS view-wrapping transaction has opened.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.current_tenant_id', true)")
        session_value = cursor.fetchone()[0]
    body = {
        "context_tenant": str(TenantContext.get().pk) if TenantContext.get() else None,
        "session_var": session_value,
        "in_atomic_block": connection.in_atomic_block,
    }
    return HttpResponse(json.dumps(body), content_type="application/json")


def report_session_var_on(request, alias):
    """Like ``report_session_var``, but on the named alias (BR-CTX-011).

    Reads the session variable through ``connections[alias]``, a separate
    PostgreSQL session from ``default``, so it reports whether the tenant
    variable was set, and survived, on that connection specifically.
    """
    from django.db import connections

    conn = connections[alias]
    with conn.cursor() as cursor:
        cursor.execute("SELECT current_setting('app.current_tenant_id', true)")
        session_value = cursor.fetchone()[0]
    body = {
        "context_tenant": str(TenantContext.get().pk) if TenantContext.get() else None,
        "session_var": session_value,
        "in_atomic_block": conn.in_atomic_block,
    }
    return HttpResponse(json.dumps(body), content_type="application/json")


async def tenant_across_await(request):
    """Record TenantContext.get() before and after an await (issue #16).

    Proves the tenant set by TenantMiddleware survives an actual await point
    in an async view, which is the ASGI acceptance criterion for #16: before
    the fix, the middleware cleared context (and closed its atomic block)
    before the coroutine returned by an async get_response was ever awaited,
    so an async view saw no tenant at all.
    """
    before = TenantContext.get()
    await asyncio.sleep(0)
    after = TenantContext.get()
    body = {
        "before": str(before.pk) if before else None,
        "after": str(after.pk) if after else None,
    }
    return HttpResponse(json.dumps(body), content_type="application/json")


def swallow_db_error(request, status):
    """Save a booking, swallow a duplicate-key error, then answer *status*.

    BR-CTX-013 probe. The caught error leaves the PostgreSQL transaction
    aborted, so the booking cannot be committed. ``?savepoint=1`` wraps the
    failing statement in its own ``atomic()``, which is the correct form and
    leaves the transaction healthy.
    """
    from contextlib import nullcontext

    from boundary_testapp.models import Booking, Tenant
    from django.db import IntegrityError, transaction

    Booking.objects.create(court=77)
    guard = transaction.atomic() if request.GET.get("savepoint") else nullcontext()
    try:
        with guard:
            Tenant.objects.create(name="Duplicate", slug=TenantContext.get().slug)
    except IntegrityError:
        pass
    return HttpResponse("saved", status=status)


def uncaught_db_error(request):
    """Let the duplicate-key error escape the view (BR-CTX-013 probe)."""
    from boundary_testapp.models import Tenant

    Tenant.objects.create(name="Duplicate", slug=TenantContext.get().slug)


urlpatterns = [
    path("swallow-db-error/<int:status>/", swallow_db_error, name="swallow-db-error"),
    path("uncaught-db-error/", uncaught_db_error, name="uncaught-db-error"),
    path("tenant-across-await/", tenant_across_await, name="tenant-across-await"),
    path("report-session-var/", report_session_var, name="report-session-var"),
    path("report-session-var/<str:alias>/", report_session_var_on, name="report-session-var-on"),
]
