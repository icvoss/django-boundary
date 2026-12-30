"""BR-CTX-013: a block whose transaction was aborted must not look successful.

PostgreSQL aborts the whole transaction when a statement in it fails, and
Django marks it for rollback when the write in ``save()`` fails. If Python catches that
error without a savepoint, the block's end rolls back without raising. Boundary opens a
transaction the application never asked for around every request, task and
``TenantContext.using()`` block, so before this rule a view could save a row,
catch an ``IntegrityError`` on another, answer 200, and lose the first row
with no error anywhere.

``transaction=True`` throughout: under the default fixture the test's own
transaction is already open, so boundary opens none and owns no commit.
"""

import contextlib

import pytest
from boundary_testapp.models import Booking, Tenant
from django.core.signals import got_request_exception
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import Client

from boundary.context import TenantContext, admin_bypass
from boundary.exceptions import TransactionAbortedError

pytestmark = pytest.mark.django_db(transaction=True)


def _swallow_duplicate(tenant):
    try:
        Tenant.objects.create(name="Duplicate", slug=tenant.slug)
    except IntegrityError:
        pass


def _saved():
    return Booking.unscoped.filter(court=77).count()


class TestUsing:
    def test_swallowed_error_raises_instead_of_losing_the_write(self, tenant_a):
        with pytest.raises(TransactionAbortedError, match="atomic") as caught, TenantContext.using(tenant_a):
            Booking.objects.create(court=77)
            _swallow_duplicate(tenant_a)

        assert isinstance(caught.value.__cause__, IntegrityError)
        assert _saved() == 0
        assert TenantContext.get() is None
        assert not connection.in_atomic_block

    def test_control_error_inside_a_savepoint_keeps_the_write(self, tenant_a):
        with TenantContext.using(tenant_a):
            Booking.objects.create(court=77)
            with pytest.raises(IntegrityError), transaction.atomic():
                Tenant.objects.create(name="Duplicate", slug=tenant_a.slug)

        assert _saved() == 1

    def test_escaping_error_is_not_replaced(self, tenant_a):
        with pytest.raises(IntegrityError), TenantContext.using(tenant_a):
            Tenant.objects.create(name="Duplicate", slug=tenant_a.slug)

    def test_a_requested_rollback_is_respected(self, tenant_a):
        """A dry run's ``set_rollback(True)`` asks for the writes to go."""
        with TenantContext.using(tenant_a):
            Booking.objects.create(court=77)
            transaction.set_rollback(True)

        assert _saved() == 0

    def test_an_earlier_blocks_error_does_not_fail_a_later_dry_run(self, tenant_a):
        """Django never clears ``rollback_exc``, so a stale one must not count."""
        with pytest.raises(TransactionAbortedError), TenantContext.using(tenant_a):
            _swallow_duplicate(tenant_a)

        with TenantContext.using(tenant_a):
            transaction.set_rollback(True)

    @pytest.mark.rls
    def test_swallowed_raw_sql_error_raises(self, tenant_a):
        """Raw SQL bypasses Django's own marking; only the driver knows."""
        with pytest.raises(TransactionAbortedError), TenantContext.using(tenant_a):
            Booking.objects.create(court=77)
            with contextlib.suppress(DatabaseError), connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")

        assert _saved() == 0

    def test_nested_block_leaves_the_decision_to_the_outer_owner(self, tenant_a, tenant_b):
        with pytest.raises(TransactionAbortedError), TenantContext.using(tenant_a):
            with TenantContext.using(tenant_b):
                _swallow_duplicate(tenant_b)
            reached = True

        assert reached

    @pytest.mark.rls  # opens no transaction off PostgreSQL (BR-CTX-010)
    def test_admin_bypass_raises_too(self, tenant_a):
        with pytest.raises(TransactionAbortedError), admin_bypass():
            _swallow_duplicate(tenant_a)


class TestCelery:
    def test_task_that_swallowed_the_error_fails(self, tenant_a, monkeypatch):
        """The task is marked failed, not successful with its writes gone."""
        from boundary.celery import HEADER_TENANT_ID, TenantTask

        class Task(TenantTask):
            class request:  # noqa: N801
                headers = {HEADER_TENANT_ID: str(tenant_a.pk)}

            def run(self):
                Booking.objects.create(court=77)
                _swallow_duplicate(tenant_a)

        with pytest.raises(TransactionAbortedError):
            Task()()
        assert _saved() == 0


class TestMiddleware:
    @pytest.fixture(autouse=True)
    def _configure(self, settings):
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]

    def _get(self, path, tenant):
        client = Client(raise_request_exception=False)
        return client.get(path, headers={"X-Tenant-Id": str(tenant.pk)})

    @pytest.mark.parametrize("status", [200, 302])
    def test_success_response_becomes_a_500(self, tenant_a, status):
        response = self._get(f"/swallow-db-error/{status}/", tenant_a)

        assert response.status_code == 500
        assert isinstance(response.exc_info[1], TransactionAbortedError)
        assert _saved() == 0

    def test_control_savepoint_keeps_the_response_and_the_write(self, tenant_a):
        response = self._get("/swallow-db-error/200/?savepoint=1", tenant_a)

        assert response.status_code == 200
        assert _saved() == 1

    def test_error_response_is_kept_and_the_rollback_logged(self, tenant_a, caplog):
        """A 409 already tells the client the request failed."""
        response = self._get("/swallow-db-error/409/", tenant_a)

        assert response.status_code == 409
        assert _saved() == 0
        assert "rolled back" in caplog.text

    def test_uncaught_error_is_reported_once_as_itself(self, tenant_a):
        """Boundary must not mask the view's own exception with a second one."""
        seen = []

        def record(sender, request, **kwargs):
            import sys

            seen.append(sys.exc_info()[0])

        got_request_exception.connect(record)
        try:
            response = self._get("/uncaught-db-error/", tenant_a)
        finally:
            got_request_exception.disconnect(record)

        assert response.status_code == 500
        assert seen == [IntegrityError]
