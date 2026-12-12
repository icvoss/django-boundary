"""The tenant session variable through every supported entry point (BR-CTX-011).

Three things are proved here, each against a real view reading
``current_setting('app.current_tenant_id', true)`` on a named connection:

1. Another package's middleware that enters context with
   ``TenantContext.using()`` keeps the variable alive in the view whether
   ``ATOMIC_REQUESTS`` is on or off. A copy of the pre-#40 logic (skip the
   transaction when ``ATOMIC_REQUESTS`` is on) loses it, which is the
   readiness plan's SEC-02 finding against icv-tenants and icv-identity.
2. ``BOUNDARY_DATABASES`` makes the variable reach a second PostgreSQL alias,
   under ``TenantMiddleware`` and ``TenantContext.using()``, with
   ``ATOMIC_REQUESTS`` on both aliases or neither.
3. ``TenantMiddleware`` opens its atomic block on the tenant's regional alias
   as well as ``default`` (BR-CTX-009 step 4). Before 1.3.0 it opened one on
   ``default`` only, so the variable it set on the regional connection was
   discarded at the end of its own autocommit statement.

``transaction=True`` throughout, for the reason given in
``test_atomic_requests_session_variable.py``: the default ``django_db``
wrapper would make every connection look already inside a transaction.
"""

import json

import pytest
from django.db import connections
from django.test import Client

pytestmark = pytest.mark.rls

SECONDARY = "rls_secondary"
BOTH = ["default", SECONDARY]


@pytest.fixture
def client():
    return Client()


def _atomic_requests(aliases, value):
    for alias in aliases:
        connections[alias].settings_dict["ATOMIC_REQUESTS"] = value


@pytest.fixture(autouse=True)
def _restore_atomic_requests():
    yield
    _atomic_requests(BOTH, False)


def _get(client, tenant, alias=None):
    url = "/report-session-var/" if alias is None else f"/report-session-var/{alias}/"
    response = client.get(url, headers={"X-Tenant-Id": str(tenant.pk)})
    assert response.status_code == 200, response.content
    return json.loads(response.content)


@pytest.mark.django_db(transaction=True)
class TestDownstreamMiddlewareUsingTenantContextUsing:
    @pytest.mark.parametrize("atomic_requests", [False, True])
    def test_using_keeps_the_variable_in_the_view(self, client, tenant_a, settings, atomic_requests):
        settings.MIDDLEWARE = ["downstream_middleware.UsingMiddleware"]
        _atomic_requests(["default"], atomic_requests)

        body = _get(client, tenant_a)

        assert body["context_tenant"] == str(tenant_a.pk)
        assert body["session_var"] == str(tenant_a.pk)

    def test_copied_skip_logic_loses_the_variable_under_atomic_requests(self, client, tenant_a, settings):
        """The hazard the advice exists for. If this ever passes with a
        healthy variable, Django has started opening ATOMIC_REQUESTS before
        middleware and the warning in the docs needs revisiting.
        """
        settings.MIDDLEWARE = ["downstream_middleware.CopiedSkipOnAtomicRequestsMiddleware"]
        _atomic_requests(["default"], True)

        body = _get(client, tenant_a)

        assert body["context_tenant"] == str(tenant_a.pk)
        assert body["session_var"] in ("", None)


@pytest.mark.django_db(transaction=True, databases=BOTH)
class TestBoundaryDatabasesSetting:
    @pytest.mark.parametrize("atomic_requests", [False, True])
    def test_tenant_middleware_sets_the_variable_on_every_declared_alias(
        self, client, tenant_a, settings, atomic_requests
    ):
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        settings.BOUNDARY_DATABASES = BOTH
        _atomic_requests(BOTH, atomic_requests)

        assert _get(client, tenant_a)["session_var"] == str(tenant_a.pk)
        body = _get(client, tenant_a, SECONDARY)
        assert body["session_var"] == str(tenant_a.pk)
        assert body["in_atomic_block"] is True

    @pytest.mark.parametrize("atomic_requests", [False, True])
    def test_downstream_using_middleware_sets_it_on_every_declared_alias(
        self, client, tenant_a, settings, atomic_requests
    ):
        settings.MIDDLEWARE = ["downstream_middleware.UsingMiddleware"]
        settings.BOUNDARY_DATABASES = BOTH
        _atomic_requests(BOTH, atomic_requests)

        assert _get(client, tenant_a, SECONDARY)["session_var"] == str(tenant_a.pk)

    def test_control_an_undeclared_alias_gets_no_variable(self, client, tenant_a, settings):
        """Control: without the setting the secondary alias is untouched, so
        the healthy readings above are the setting's doing, not a shared
        session.
        """
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]

        assert _get(client, tenant_a)["session_var"] == str(tenant_a.pk)
        assert _get(client, tenant_a, SECONDARY)["session_var"] in ("", None)

    def test_using_outside_a_request_sets_and_clears_every_declared_alias(self, tenant_a, settings):
        from boundary.context import TenantContext

        settings.BOUNDARY_DATABASES = BOTH

        def read(alias):
            with connections[alias].cursor() as cursor:
                cursor.execute("SELECT current_setting('app.current_tenant_id', true)")
                return cursor.fetchone()[0]

        with TenantContext.using(tenant_a):
            assert connections[SECONDARY].in_atomic_block
            assert read("default") == str(tenant_a.pk)
            assert read(SECONDARY) == str(tenant_a.pk)
        assert read(SECONDARY) in ("", None)


@pytest.mark.django_db(transaction=True, databases=BOTH)
class TestTenantMiddlewareRegionalAlias:
    def test_regional_alias_variable_survives_to_the_view(self, client, settings):
        from boundary_testapp.models import Tenant

        tenant = Tenant.objects.create(name="Regional", slug="regional", region=SECONDARY)
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        settings.BOUNDARY_REGIONS = {SECONDARY: {}}

        body = _get(client, tenant, SECONDARY)

        assert body["in_atomic_block"] is True
        assert body["session_var"] == str(tenant.pk)
