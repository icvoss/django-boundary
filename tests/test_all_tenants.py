"""all_tenants() and orm_filter_lifted(): an opt-in lift of the ORM tenant filter (BR-CTX-012, issue #95).

The ORM acceptance items run on every leg, SQLite included, because the
lift is pure Python. The Django admin acceptance item runs twice: once on
every leg against the ORM layer alone, and once on PostgreSQL with RLS
applied to both tables and the request served as the non-superuser
``icv_app`` role, so the database layer is genuinely enforcing.
"""

import asyncio
import threading

import pytest
from django.db import connection

from boundary.context import admin_bypass, all_tenants, orm_filter_lifted
from boundary.exceptions import TenantNotSetError
from boundary.signals import all_tenants_activated, strict_mode_violation
from boundary.testing import set_tenant


@pytest.fixture
def two_bookings(tenant_a, tenant_b):
    from boundary_testapp.models import Booking

    with set_tenant(tenant_a):
        booking_a = Booking.objects.create(court=1)
    with set_tenant(tenant_b):
        booking_b = Booking.objects.create(court=2)
    return booking_a, booking_b


@pytest.fixture
def received():
    """Collect all_tenants_activated and strict_mode_violation sends."""
    calls = {"activated": [], "violation": []}

    def on_activated(sender, **kwargs):
        calls["activated"].append(kwargs)

    def on_violation(sender, **kwargs):
        calls["violation"].append(kwargs)

    all_tenants_activated.connect(on_activated)
    strict_mode_violation.connect(on_violation)
    yield calls
    all_tenants_activated.disconnect(on_activated)
    strict_mode_violation.disconnect(on_violation)


@pytest.mark.django_db
class TestAcCtx015ReadsSeeEveryTenant:
    """AC-CTX-015, the issue's ORM acceptance items."""

    def test_no_tenant_under_strict_mode_returns_every_row_and_does_not_raise(self, two_bookings, received, settings):
        from boundary_testapp.models import Booking

        settings.BOUNDARY_STRICT_MODE = True
        with all_tenants():
            pks = set(Booking.objects.values_list("pk", flat=True))
        assert pks == {b.pk for b in two_bookings}
        assert received["violation"] == []

    def test_tenant_a_active_still_returns_a_and_b(self, two_bookings, tenant_a):
        from boundary_testapp.models import Booking

        with set_tenant(tenant_a), all_tenants():
            assert Booking.objects.count() == 2

    def test_on_exit_the_filter_and_the_strict_raise_are_restored(self, two_bookings, tenant_a, received, settings):
        from boundary_testapp.models import Booking

        settings.BOUNDARY_STRICT_MODE = True
        with all_tenants():
            pass
        with pytest.raises(TenantNotSetError):
            list(Booking.objects.all())
        assert len(received["violation"]) == 1
        with set_tenant(tenant_a):
            assert Booking.objects.count() == 1

    def test_nested_blocks_restore_the_outer_state_by_token(self, two_bookings):
        from boundary_testapp.models import Booking

        assert orm_filter_lifted() is False
        with all_tenants():
            with all_tenants():
                assert orm_filter_lifted() is True
            # The inner exit must not switch the lift off under the outer block.
            assert orm_filter_lifted() is True
            assert Booking.objects.count() == 2
        assert orm_filter_lifted() is False
        with pytest.raises(TenantNotSetError):
            Booking.objects.count()

    def test_an_exception_inside_the_block_still_restores(self):
        with pytest.raises(RuntimeError), all_tenants():
            raise RuntimeError("boom")
        assert orm_filter_lifted() is False

    def test_path_scoped_models_are_lifted_too(self, tenant_a, tenant_b):
        from boundary_testapp.models import Brand, BrandAsset

        for tenant in (tenant_a, tenant_b):
            with set_tenant(tenant):
                BrandAsset.objects.create(brand=Brand.objects.create(name=tenant.slug), label=tenant.slug)
        with set_tenant(tenant_a), all_tenants():
            assert BrandAsset.objects.count() == 2

    def test_a_from_queryset_manager_honours_the_lift_through_super(self, tenant_a, tenant_b):
        from boundary_testapp.models import BookingWithCustomQuerySet

        for tenant in (tenant_a, tenant_b):
            with set_tenant(tenant):
                BookingWithCustomQuerySet.objects.create(court=1, is_paid=True)
        with all_tenants():
            assert BookingWithCustomQuerySet.objects.paid().count() == 2


@pytest.mark.django_db
class TestWritesAreUnaffected:
    """The lift is read-only: every write path still needs a tenant."""

    def test_create_with_no_tenant_still_raises(self):
        from boundary_testapp.models import Booking

        with all_tenants(), pytest.raises(TenantNotSetError):
            Booking.objects.create(court=1)

    def test_bulk_create_with_no_tenant_still_raises(self):
        from boundary_testapp.models import Booking

        with all_tenants(), pytest.raises(TenantNotSetError):
            Booking.objects.bulk_create([Booking(court=1)])

    def test_get_or_create_with_no_tenant_still_raises(self):
        from boundary_testapp.models import Booking

        with all_tenants(), pytest.raises(TenantNotSetError):
            Booking.objects.get_or_create(court=7)

    def test_create_under_a_tenant_still_stamps_that_tenant(self, tenant_a):
        from boundary_testapp.models import Booking

        with set_tenant(tenant_a), all_tenants():
            booking = Booking.objects.create(court=1)
        assert booking.tenant_id == tenant_a.pk

    def test_bulk_update_still_refuses_another_tenants_row(self, two_bookings, tenant_a):
        from boundary_testapp.models import Booking

        _, booking_b = two_bookings
        booking_b.court = 9
        with set_tenant(tenant_a), all_tenants(), pytest.raises(ValueError, match="Cross-"):
            Booking.objects.bulk_update([booking_b], ["court"])


@pytest.mark.django_db
class TestAuditSignal:
    def test_fires_on_every_entry_with_the_tenant_active_at_entry(self, tenant_a, received):
        with all_tenants(), set_tenant(tenant_a), all_tenants():
            pass
        assert [call["tenant"] for call in received["activated"]] == [None, tenant_a]

    def test_admin_bypass_orm_flag_fires_it_and_plain_admin_bypass_does_not(self, received):
        with admin_bypass():
            assert orm_filter_lifted() is False
        assert received["activated"] == []
        with admin_bypass(orm=True):
            assert orm_filter_lifted() is True
        assert orm_filter_lifted() is False
        assert len(received["activated"]) == 1


class TestScopeDoesNotLeak:
    """Contextvar-scoped: another thread or task never sees this block's lift."""

    def test_a_thread_started_inside_the_block_is_not_lifted(self):
        seen = []
        with all_tenants():
            worker = threading.Thread(target=lambda: seen.append(orm_filter_lifted()))
            worker.start()
            worker.join()
        assert seen == [False]

    def test_a_concurrent_task_is_not_lifted(self):
        async def lifted_task(ready, done, seen):
            with all_tenants():
                ready.set()
                await done.wait()
                seen.append(("lifted", orm_filter_lifted()))

        async def plain_task(ready, done, seen):
            await ready.wait()
            seen.append(("plain", orm_filter_lifted()))
            done.set()

        async def main():
            ready, done, seen = asyncio.Event(), asyncio.Event(), []
            await asyncio.gather(lifted_task(ready, done, seen), plain_task(ready, done, seen))
            return seen

        assert sorted(asyncio.run(main())) == [("lifted", True), ("plain", False)]


# ── Django admin (the issue's last acceptance item) ───────────────────


@pytest.fixture
def admin_project(settings):
    """Install the admin, its middleware and templates for the test only."""
    settings.INSTALLED_APPS = [*settings.INSTALLED_APPS, "django.contrib.admin.apps.SimpleAdminConfig"]
    settings.ROOT_URLCONF = "admin_urls"
    settings.MIDDLEWARE = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
        "admin_all_tenants_middleware.StaffAllTenantsMiddleware",
    ]
    settings.SESSION_ENGINE = "django.contrib.sessions.backends.signed_cookies"
    settings.MESSAGE_STORAGE = "django.contrib.messages.storage.cookie.CookieStorage"
    settings.TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "APP_DIRS": True,
            "OPTIONS": {
                "context_processors": [
                    "django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                ]
            },
        }
    ]
    settings.BOUNDARY_STRICT_MODE = True
    return settings


@pytest.fixture
def two_tenant_admin_fixture(tenant_a, tenant_b, django_user_model):
    """Two tenants, one booking and one invoice each, and a tenantless superuser."""
    from boundary_testapp.models import Booking, Invoice

    rows = {}
    for key, tenant in (("a", tenant_a), ("b", tenant_b)):
        with set_tenant(tenant):
            booking = Booking.objects.create(court=1)
            rows[key] = (booking, Invoice.objects.create(booking=booking, amount=10))
    user = django_user_model.objects.create_superuser("staff", "staff@example.com", "pw")
    return rows, user


CHANGELIST = "/admin/boundary_testapp/invoice/"
ADD_WITH_INLINE = "/admin/boundary_testapp/booking/add/"


def _assert_admin_sees_both_tenants(client, rows):
    (booking_a, invoice_a), (booking_b, invoice_b) = rows["a"], rows["b"]

    response = client.get(CHANGELIST)
    assert response.status_code == 200
    assert response.context["cl"].result_count == 2
    content = response.content.decode()
    # RelatedFieldListFilter choices on the tenant FK, from Booking._default_manager.
    assert f"booking__id__exact={booking_a.pk}" in content
    assert f"booking__id__exact={booking_b.pk}" in content

    response = client.get(ADD_WITH_INLINE)
    assert response.status_code == 200
    content = response.content.decode()
    assert "invoice_set-TOTAL_FORMS" in content
    # The inline's corrected_by self-FK choices, from Invoice._default_manager.
    assert f'<option value="{invoice_a.pk}"' in content
    assert f'<option value="{invoice_b.pk}"' in content


@pytest.mark.django_db
class TestAcCtx016AdminOrmLayer:
    """AC-CTX-016 on every leg: the admin renders across tenants for a tenantless superuser."""

    def test_changelist_filter_and_inline_render_both_tenants(self, admin_project, two_tenant_admin_fixture, client):
        rows, user = two_tenant_admin_fixture
        client.force_login(user)
        _assert_admin_sees_both_tenants(client, rows)

    def test_the_single_call_form_does_the_same(self, admin_project, two_tenant_admin_fixture, client):
        admin_project.BOUNDARY_TEST_ADMIN_MODE = "orm_flag"
        rows, user = two_tenant_admin_fixture
        client.force_login(user)
        _assert_admin_sees_both_tenants(client, rows)

    def test_tenant_a_active_still_sees_tenant_b(self, admin_project, two_tenant_admin_fixture, client, tenant_a):
        admin_project.BOUNDARY_TEST_ADMIN_TENANT_PK = tenant_a.pk
        rows, user = two_tenant_admin_fixture
        client.force_login(user)
        _assert_admin_sees_both_tenants(client, rows)

    @pytest.mark.parametrize("url", [CHANGELIST, ADD_WITH_INLINE])
    def test_falsifier_without_the_lift_the_admin_raises(self, admin_project, two_tenant_admin_fixture, client, url):
        """Without all_tenants(), both views hit TenantManager under
        STRICT_MODE with no tenant, which is the failure issue #95 reports."""
        admin_project.BOUNDARY_TEST_ADMIN_MODE = "bypass_only"
        _, user = two_tenant_admin_fixture
        client.force_login(user)
        with pytest.raises(TenantNotSetError):
            client.get(url)


@pytest.fixture
def enforced_as_icv_app(two_tenant_admin_fixture):
    """RLS on Booking and Invoice, and this test's connection as icv_app.

    Everything here runs inside the test's own transaction, so the DDL, the
    grants and the role switch all roll back with it. ``SET LOCAL ROLE``
    makes ``current_user`` the CI-provisioned NOSUPERUSER NOBYPASSRLS role
    for every statement the admin view issues, which is what makes RLS bite.
    """
    from django.apps import apps

    from boundary.migrations_ops import CreateTenantPolicy, EnableRLS

    state = type("FakeState", (), {"apps": apps})()
    with connection.cursor() as cur:
        # The fixture rows left deferred FK checks pending in this
        # transaction, and PostgreSQL refuses ALTER TABLE while they are.
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with connection.schema_editor() as editor:
        for name in ("Booking", "Invoice"):
            EnableRLS(name).database_forwards("boundary_testapp", editor, state, state)
            CreateTenantPolicy(name).database_forwards("boundary_testapp", editor, state, state)
    with connection.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = 'icv_app'")
        if cur.fetchone() is None:
            pytest.fail("the icv_app role is not provisioned; see ci.yml's role step")
        cur.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO icv_app")
        cur.execute("SET LOCAL ROLE icv_app")
        cur.execute(
            "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user",
        )
        assert cur.fetchone() == ("icv_app", False, False)
    try:
        yield two_tenant_admin_fixture
    finally:
        with connection.cursor() as cur:
            cur.execute("RESET ROLE")


@pytest.mark.rls
@pytest.mark.django_db
class TestAcCtx016AdminWithRlsEnforced:
    """AC-CTX-016 on PostgreSQL, served as the non-superuser icv_app role."""

    def test_changelist_filter_and_inline_render_both_tenants(self, admin_project, enforced_as_icv_app, client):
        rows, user = enforced_as_icv_app
        client.force_login(user)
        _assert_admin_sees_both_tenants(client, rows)

    def test_falsifier_the_lift_alone_does_not_pass_rls(self, admin_project, enforced_as_icv_app, client):
        """all_tenants() lifts the ORM layer only. With no admin_bypass() and
        no tenant, RLS admits nothing, which proves the role is enforcing in
        this test and that the lift grants no database access by itself."""
        admin_project.BOUNDARY_TEST_ADMIN_MODE = "lift_only"
        _, user = enforced_as_icv_app
        client.force_login(user)
        response = client.get(CHANGELIST)
        assert response.status_code == 200
        assert response.context["cl"].result_count == 0
