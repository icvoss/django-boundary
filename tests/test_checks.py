"""Tests for boundary.checks — Django system checks."""

import pytest

from boundary.checks import check_boundary_configuration


@pytest.mark.django_db
class TestSystemChecks:
    def test_no_errors_with_valid_config(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_STRICT_MODE = True
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E001" for e in errors)
        assert not any(e.id == "boundary.E003" for e in errors)
        assert not any(e.id == "boundary.E004" for e in errors)

    def test_e001_missing_tenant_model(self, settings):
        settings.BOUNDARY_TENANT_MODEL = None
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E001" for e in errors)

    def test_e001_invalid_tenant_model(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "nonexistent.Model"
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E001" for e in errors)

    def test_e003_invalid_resolver(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["nonexistent.Resolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E003" for e in errors)

    def test_e004_missing_middleware(self, settings):
        """Control: unrelated/empty MIDDLEWARE must still fire E004."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = []
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E004" for e in errors)

    def test_e004_absent_when_unrelated_middleware_present(self, settings):
        """Control: a MIDDLEWARE list with unrelated entries only must still
        fire E004, proving the check is not vacuously silent whenever
        MIDDLEWARE is merely non-empty."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["django.middleware.common.CommonMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E004" for e in errors)

    def test_e004_absent_when_identity_middleware_present_and_boundary_absent(self, settings):
        """Issue #54: icv-identity owns tenant resolution per ADR-025 T1. A
        deployment that mounts icv-identity's TenantContextMiddleware and no
        boundary middleware at all is the documented, intended shape, not a
        misconfiguration; fails on the unfixed code (unconditional literal
        string test)."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["icv_identity.tenants.middleware.TenantContextMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)

    def test_e004_absent_when_tenants_middleware_present_and_boundary_absent(self, settings):
        """Issue #90: icv-tenants is the canonical owner of authorised
        request-to-tenant resolution. Its middleware bridges into boundary's
        context, so a deployment that mounts it without boundary middleware
        is valid and needs no installed icv-tenants package for this check to
        recognise the configuration path."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["icv_tenants.middleware.TenantContextMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)

    def test_e004_absent_for_a_subclass_of_tenant_middleware(self, settings):
        """Issue #52: a consumer subclass of TenantMiddleware (Magmify's
        host-scoped SiteTenantBoundaryMiddleware is the documented-in-the-wild
        case) still resolves tenant on every request; matched by issubclass,
        not dotted-path suffix. Fails on the unfixed code (literal string
        membership test cannot see a subclass)."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary_testapp.middleware.CustomTenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)

    def test_e004_fires_and_does_not_raise_for_an_unimportable_middleware_path(self, settings):
        """Control for the import guard: an unimportable dotted path must
        not raise (ImportError/AttributeError caught), and since it
        satisfies neither the identity nor the subclass condition, E004
        still fires."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["nonexistent.middleware.DoesNotExist"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E004" for e in errors)

    def test_e004_absent_and_w002_fires_when_both_boundary_and_identity_mounted(self, settings):
        """Existing behaviour preserved: when both boundary's own
        TenantMiddleware and icv-identity's TenantContextMiddleware are
        mounted, E004 stays silent (a boundary middleware entry is present)
        and W002 fires to flag the double resolution."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = [
            "boundary.middleware.TenantMiddleware",
            "icv_identity.tenants.middleware.TenantContextMiddleware",
        ]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)
        assert any(e.id == "boundary.W002" for e in errors)

    def test_e004_absent_and_w002_fires_when_both_boundary_and_tenants_mounted(self, settings):
        """The canonical external resolver and boundary's resolver must not
        run together, even when icv-tenants is not importable in this test
        environment. Recognition remains a no-import configuration check."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = [
            "boundary.middleware.TenantMiddleware",
            "icv_tenants.middleware.TenantContextMiddleware",
        ]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)
        assert any(e.id == "boundary.W002" for e in errors)

    def test_w002_fires_when_legacy_and_canonical_external_resolvers_are_mounted(self, settings):
        """A migration must not run the old and new resolvers together.

        This configuration has no boundary middleware, so detecting only a
        boundary-plus-external pair would leave the double resolution live.
        """
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = [
            "icv_identity.tenants.middleware.TenantContextMiddleware",
            "icv_tenants.middleware.TenantContextMiddleware",
        ]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E004" for e in errors)
        assert any(e.id == "boundary.W002" for e in errors)

    def test_w001_strict_mode_disabled(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_STRICT_MODE = False
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W001" for e in errors)

    def test_w002_both_boundary_and_identity_middleware_present(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = [
            "boundary.middleware.TenantMiddleware",
            "icv_identity.tenants.middleware.TenantContextMiddleware",
        ]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W002" for e in errors)

    def test_w002_absent_when_only_boundary_middleware_present(self, settings):
        """Boundary-only deployments must never warn (no icv-identity installed)."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W002" for e in errors)

    def test_w002_absent_when_only_identity_middleware_present(self, settings):
        """No boundary TenantMiddleware configured: not boundary's concern to warn."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["icv_identity.tenants.middleware.TenantContextMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W002" for e in errors)

    def test_w002_absent_when_neither_middleware_present(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = []
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W002" for e in errors)


@pytest.mark.django_db
class TestW006ClientControlledResolverWithoutMembershipCheck:
    """Issue #38: a client-controlled resolver (HeaderResolver,
    JWTClaimResolver) combined with django.contrib.auth is the
    configuration where the missing membership check actually bites: the
    app has authenticated users, and tenant selection is nonetheless taken
    from client-supplied input."""

    def test_fires_for_header_resolver_with_auth(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W006" for e in errors)

    def test_fires_for_jwt_claim_resolver_with_auth(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.JWTClaimResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W006" for e in errors)

    def test_fires_for_a_subclass_of_a_client_controlled_resolver(self, settings):
        """A consumer subclass inherits the same client-controlled trust
        boundary; matched by issubclass, not dotted-path suffix, so this
        must fire even though the path differs from the built-in."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary_testapp.resolvers.CustomHeaderResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W006" for e in errors)

    def test_absent_for_subdomain_resolver_with_auth(self, settings):
        """Positive control: SubdomainResolver derives the tenant from the
        Host header, which ALLOWED_HOSTS constrains, not from a value the
        client freely chooses. Proves the check discriminates by resolver
        class rather than firing unconditionally whenever auth is
        installed."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W006" for e in errors)

    def test_absent_for_header_resolver_without_auth(self, settings):
        """Positive control: without django.contrib.auth installed there
        are no authenticated users to mis-scope, so the same
        client-controlled resolver must not fire. Proves the check
        discriminates by INSTALLED_APPS rather than firing on the resolver
        alone."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        settings.INSTALLED_APPS = [app for app in settings.INSTALLED_APPS if app != "django.contrib.auth"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W006" for e in errors)

    def test_absent_for_unimportable_resolver_path(self, settings):
        """A broken path is boundary.E003's concern; W006 has nothing to
        add and must not raise trying to import it."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["nonexistent.Resolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W006" for e in errors)
        assert any(e.id == "boundary.E003" for e in errors)

    def test_message_names_the_resolver_and_the_hint_points_at_the_pattern(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        w006 = next(e for e in errors if e.id == "boundary.W006")
        assert "boundary.resolvers.HeaderResolver" in w006.msg
        assert "SILENCED_SYSTEM_CHECKS" in w006.hint
        assert "membership" in w006.hint

    def test_reachable_through_the_registered_check_registry(self, settings):
        """Issue #31: the whole check module once failed to register at
        all. Proves W006 actually fires through Django's real check
        registry (as manage.py check / AppConfig.ready() invoke it), not
        only when check_boundary_configuration() is called directly."""
        from django.core.checks.registry import registry

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.HeaderResolver"]
        # django.contrib.auth is already in the base test INSTALLED_APPS.
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = registry.run_checks()
        assert any(e.id == "boundary.W006" for e in errors)


@pytest.mark.django_db
class TestW008SubdomainResolverWithoutParentDomain:
    """Issue #22: SubdomainResolver with no BOUNDARY_SUBDOMAIN_PARENT_DOMAIN
    resolves the first label of ANY three-plus-label host, including one
    outside the deployment's own domain, which is the cross-tenant-serving
    vector the setting exists to close. This check warns at startup so an
    existing consumer upgrading sees the gap rather than discovering it from
    a foreign host colliding with a tenant slug."""

    def test_fires_for_subdomain_resolver_without_parent_domain(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W008" for e in errors)

    def test_fires_for_a_subclass_of_subdomain_resolver(self, settings):
        """Matched by issubclass, like boundary.W006, so a consumer subclass
        inherits the same unconstrained-host behaviour unless it overrides
        resolve() itself."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary_testapp.resolvers.CustomSubdomainResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.W008" for e in errors)

    def test_absent_when_parent_domain_is_configured(self, settings):
        """Positive control: setting BOUNDARY_SUBDOMAIN_PARENT_DOMAIN must
        silence the warning, proving the check actually inspects the
        setting rather than firing unconditionally whenever
        SubdomainResolver is configured."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = "example.com"
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W008" for e in errors)

    def test_absent_when_subdomain_resolver_not_configured(self, settings):
        """Positive control: a deployment that never uses SubdomainResolver
        has nothing for this check to warn about."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.ExplicitResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W008" for e in errors)

    def test_absent_for_unimportable_resolver_path(self, settings):
        """A broken path is boundary.E003's concern; W008 has nothing to
        add and must not raise trying to import it."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["nonexistent.Resolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.W008" for e in errors)
        assert any(e.id == "boundary.E003" for e in errors)

    def test_message_names_the_setting_and_the_hint_points_at_it(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        w008 = next(e for e in errors if e.id == "boundary.W008")
        assert "boundary.resolvers.SubdomainResolver" in w008.msg
        assert "BOUNDARY_SUBDOMAIN_PARENT_DOMAIN" in w008.hint
        assert "SILENCED_SYSTEM_CHECKS" in w008.hint

    def test_reachable_through_the_registered_check_registry(self, settings):
        """Proves W008 actually fires through Django's real check registry
        (as manage.py check / AppConfig.ready() invoke it), not only when
        check_boundary_configuration() is called directly (issue #31)."""
        from django.core.checks.registry import registry

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.BOUNDARY_SUBDOMAIN_PARENT_DOMAIN = None
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = registry.run_checks()
        assert any(e.id == "boundary.W008" for e in errors)


@pytest.mark.django_db
class TestE001IcvTenantModelFallback:
    """Issue #15: _check_tenant_model() must accept ICV_TENANT_MODEL too
    (ADR-025 T2), not only BOUNDARY_TENANT_MODEL."""

    def test_no_e001_when_only_icv_tenant_model_is_set(self, settings):
        settings.BOUNDARY_TENANT_MODEL = None
        settings.ICV_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E001" for e in errors)

    def test_e001_when_neither_setting_is_set(self, settings):
        settings.BOUNDARY_TENANT_MODEL = None
        settings.ICV_TENANT_MODEL = None
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E001" for e in errors)

    def test_e001_when_icv_tenant_model_names_a_missing_model(self, settings):
        settings.BOUNDARY_TENANT_MODEL = None
        settings.ICV_TENANT_MODEL = "nonexistent.Model"
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E001" for e in errors)


@pytest.mark.django_db
class TestE005RegionalRouterConfigured:
    """Issue #36: BOUNDARY_REGIONS documented a system check, boundary.E005,
    that did not exist anywhere in the package; the README row and the
    apps.py ready() comment both claimed it. BR-REG-002 requires
    RegionalRouter be added to DATABASE_ROUTERS explicitly, never
    automatically, so this configuration is visible and auditable; E005 is
    what catches the case where an integrator sets BOUNDARY_REGIONS and
    forgets that step, which otherwise fails silently: RegionalRouter._route()
    returns "default" for every query the moment BOUNDARY_REGIONS is truthy,
    with no error and no warning."""

    def test_fires_when_regions_set_and_router_absent(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = []
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E005" for e in errors)

    def test_absent_when_router_present(self, settings):
        """Positive control: the documented configuration from
        deploy-multi-region.md must not fire."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = ["boundary.routing.RegionalRouter"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_absent_when_regions_unset(self, settings):
        """Positive control: without BOUNDARY_REGIONS there is nothing to
        enforce, regardless of DATABASE_ROUTERS."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = None
        settings.DATABASE_ROUTERS = []
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_absent_when_regions_is_empty_dict(self, settings):
        """Positive control: RegionalRouter._route() treats an empty
        BOUNDARY_REGIONS the same as unset (`if not regions: return
        "default"`), so this check must match that, not fire on the
        presence of the setting alone."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {}
        settings.DATABASE_ROUTERS = []
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_absent_for_a_subclass_of_regional_router(self, settings):
        """Matched by issubclass, not dotted-path suffix: a consumer
        subclass that composes RegionalRouter with other routing concerns
        still performs the same routing decision and must not fire."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = ["boundary_testapp.routing.CustomRegionalRouter"]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_absent_for_a_router_instance(self, settings):
        """Django's own DATABASE_ROUTERS accepts a constructed router
        instance, not only a dotted string; this check must not crash on
        one and must recognise a RegionalRouter instance as satisfying the
        requirement."""
        from boundary.routing import RegionalRouter

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = [RegionalRouter()]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_absent_for_an_unrelated_router_instance(self, settings):
        """An instance of some other router class must not accidentally
        satisfy the check."""

        class UnrelatedRouter:
            def db_for_read(self, model, **hints):
                return None

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = [UnrelatedRouter()]
        errors = check_boundary_configuration(None)
        assert any(e.id == "boundary.E005" for e in errors)

    def test_does_not_raise_for_a_router_path_alongside_regional_router(self, settings):
        """A broken DATABASE_ROUTERS path is not this check's concern, and
        in practice Django itself refuses an unimportable entry the moment
        DATABASE_ROUTERS is touched (django.db.utils.ConnectionRouter.routers
        calls import_string() eagerly, so an unimportable path raises
        ModuleNotFoundError before this check ever runs, not something this
        check could catch or needs to). What this check must not do is trip
        over an *importable* but unrelated entry sitting alongside a valid
        RegionalRouter path."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = [
            "boundary_testapp.routing.CustomRegionalRouter",
            "django.db.utils.ConnectionRouter",
        ]
        errors = check_boundary_configuration(None)
        assert not any(e.id == "boundary.E005" for e in errors)

    def test_message_and_hint(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = []
        errors = check_boundary_configuration(None)
        e005 = next(e for e in errors if e.id == "boundary.E005")
        assert "BOUNDARY_REGIONS" in e005.msg
        assert "DATABASE_ROUTERS" in e005.msg
        assert "boundary.routing.RegionalRouter" in e005.hint
        assert "DATABASE_ROUTERS" in e005.hint

    def test_reachable_through_the_registered_check_registry(self, settings):
        """Issue #31: the whole check module once failed to register at
        all. Proves E005 actually fires through Django's real check
        registry (as manage.py check / AppConfig.ready() invoke it), not
        only when check_boundary_configuration() is called directly."""
        from django.core.checks.registry import registry

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_RESOLVERS = ["boundary.resolvers.SubdomainResolver"]
        settings.MIDDLEWARE = ["boundary.middleware.TenantMiddleware"]
        settings.BOUNDARY_REGIONS = {"uk": {"ENGINE": "django.db.backends.postgresql"}}
        settings.DATABASE_ROUTERS = []
        errors = registry.run_checks()
        assert any(e.id == "boundary.E005" for e in errors)


@pytest.mark.django_db
class TestW003RlsBypassableRole:
    """Issue #21: warn when the connecting role bypasses RLS entirely.

    PostgreSQL exempts superuser/BYPASSRLS roles from every policy, even
    FORCE ROW LEVEL SECURITY tables. E006 verifies RLS is enabled and
    forced on the tables; it says nothing about whether the connecting
    role can bypass what those tables declare. A consumer's dev/CI role
    is very often exactly this (the postgres-image bootstrap superuser),
    which is why the default `settings`/`db` fixture connection used
    throughout this suite is itself expected to trigger W003: that is the
    proof that the check fires in precisely the situation it exists to
    catch, not an artefact to work around.
    """

    @pytest.mark.rls
    def test_w003_fires_for_the_default_test_connection(self, settings):
        """The stock test-suite connection (icv_test) is bootstrap-superuser
        by default in the CI postgres:16 service and in a typical local
        docker-compose Postgres image, so W003 must fire against it."""
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        errors = check_boundary_configuration(None)
        w003 = [e for e in errors if e.id == "boundary.W003"]
        assert w003, "expected boundary.W003 to fire against the default (superuser) test connection"

    @pytest.mark.rls
    def test_w003_message_names_consequence_remedy_and_escape_hatch(self, settings):
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        errors = check_boundary_configuration(None)
        w003 = next(e for e in errors if e.id == "boundary.W003")
        # Consequence: not just "bypasses RLS" but what that means for tests.
        assert "will not be enforced" in w003.msg
        assert "tenant-isolation tests will pass without testing anything" in w003.msg
        # Remedy: the one-line role fix.
        assert "without SUPERUSER or BYPASSRLS" in w003.msg
        # Escape hatch by ID: a deliberate superuser connection is legitimate.
        assert "SILENCED_SYSTEM_CHECKS" in w003.msg
        assert "boundary.W003" in w003.msg

    @pytest.mark.rls
    def test_w003_absent_for_a_non_bypassing_role(self, settings):
        """Proven silent: a plain NOSUPERUSER NOBYPASSRLS role must not warn."""
        import psycopg
        from django.db import connection

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        db = connection.settings_dict
        try:
            plain_conn = psycopg.connect(
                host=db.get("HOST", "localhost"),
                port=db.get("PORT", 5432),
                dbname=db["NAME"],
                user="icv_app",
                password="icv_dev",
            )
        except Exception as e:
            pytest.skip(f"icv_app role not available: {e}")

        from boundary.checks import _check_rls_bypassable

        orig_cursor = connection.cursor
        try:
            connection.cursor = plain_conn.cursor
            errors = _check_rls_bypassable()
        finally:
            connection.cursor = orig_cursor
            plain_conn.close()

        assert not any(e.id == "boundary.W003" for e in errors)

    def test_w003_skips_non_postgresql_backends(self, settings, monkeypatch):
        from django.db import connection

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        monkeypatch.setattr(connection, "vendor", "sqlite")

        from boundary.checks import _check_rls_bypassable

        assert _check_rls_bypassable() == []


@pytest.mark.rls
@pytest.mark.django_db(transaction=True)
class TestW003ReproducesTheConsumerProof:
    """Issue #21: reproduce Magmify's raw proof that FORCE ROW LEVEL SECURITY
    plus a USING(false) policy still returns rows under a bypassing role,
    confirming the mechanism this check exists to surface, not merely
    asserting the documented claim.
    """

    def test_force_rls_with_using_false_still_returns_rows_for_bypassing_role(self, settings):
        from django.db import connection

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        table = "boundary_testapp_tenant"

        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
            cursor.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
            cursor.execute(f'CREATE POLICY w003_proof_deny_all ON "{table}" USING (false)')
        try:
            from boundary_testapp.models import Tenant

            Tenant.objects.create(name="Proof Tenant", slug="proof-tenant")

            # The default test connection role bypasses RLS (superuser or
            # BYPASSRLS), so a USING(false) policy that should hide every
            # row is expected to have no effect: this is Magmify's proof,
            # reproduced here, not a description of the mechanism.
            with connection.cursor() as cursor:
                cursor.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
                rolsuper, rolbypassrls = cursor.fetchone()
            assert rolsuper or rolbypassrls, (
                "this proof requires the default test connection to be a "
                "superuser/BYPASSRLS role; if it is not, the proof and the "
                "W003 check both need re-verifying against this environment"
            )

            with connection.cursor() as cursor:
                cursor.execute(f'SELECT count(*) FROM "{table}" WHERE slug = %s', ["proof-tenant"])
                count = cursor.fetchone()[0]
            assert count == 1, (
                "expected FORCE ROW LEVEL SECURITY + USING(false) to still "
                "return the row for a bypassing role (nothing binds "
                "BYPASSRLS/superuser); got 0, which would mean the "
                "mechanism this check exists to catch does not hold here"
            )
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP POLICY IF EXISTS w003_proof_deny_all ON "{table}"')
                cursor.execute(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY')
                cursor.execute(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY')


@pytest.mark.rls
@pytest.mark.django_db
class TestE006SkipsPathScopedModels:
    """Issue #14: _check_rls_enabled() must not flag path-scoped models.

    make_tenant_path_mixin() models have no local tenant column, so they
    have no table to put an RLS policy on, and the exemption is intentional
    per the documented ORM-only contract (see
    docs/how-to/scope-models-through-a-relation.md), not a false negative to
    be fixed later. This test asserts the system-check surface reports
    nothing for them even though their table genuinely has no RLS.
    """

    def test_no_e006_for_path_scoped_model(self, settings):
        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        errors = _check_rls_enabled()
        flagged = {e.msg for e in errors}
        assert not any("BrandAsset" in m for m in flagged)
        assert not any("AssetVariant" in m for m in flagged)


def _fake_migration_state():
    from django.apps import apps

    return type("FakeState", (), {"apps": apps})()


def _apply_rls_to_booking():
    """Apply RLS to boundary_testapp_booking via the real migration
    operations, the same mechanism tests/test_rls.py uses. This is the only
    way RLS ends up on a table in this suite: tests/settings.py sets
    MIGRATION_MODULES to None for every app, so pytest-django creates
    tables straight from the model definitions with no RLS operations run,
    and a table carries RLS only when a test applies it explicitly.
    """
    from django.db import connection

    from boundary.migrations_ops import CreateTenantPolicy, EnableRLS

    state = _fake_migration_state()
    with connection.schema_editor() as editor:
        EnableRLS("Booking").database_forwards("boundary_testapp", editor, state, state)
        CreateTenantPolicy("Booking").database_forwards("boundary_testapp", editor, state, state)


def _remove_rls_from_booking():
    from django.db import connection

    from boundary.migrations_ops import EnableRLS

    state = _fake_migration_state()
    with connection.schema_editor() as editor:
        EnableRLS("Booking").database_backwards("boundary_testapp", editor, state, state)


@pytest.mark.rls
@pytest.mark.django_db
class TestE006FiresOnMissingRls:
    """Issue #34: boundary.E006 must be proven to actually fire.

    Every prior test touching E006 (this file, tests/test_traversal.py)
    only ever asserted it stayed silent, so its silence was never proven to
    mean "RLS is present" rather than "the check cannot see". These tests
    are the positive control: tests/settings.py disables Django migrations
    for every app (MIGRATION_MODULES = None), so pytest-django's `db`
    fixture creates boundary_testapp_booking straight from the model
    definition with no RLS operations applied, which is genuinely the
    "RLS absent" state, verified directly against pg_class below rather
    than assumed. The "silent when present" arm then applies RLS via the
    real EnableRLS/CreateTenantPolicy migration operations (the same
    mechanism tests/test_rls.py uses to exercise them) and re-runs the same
    check, so both arms exercise the identical code path and only the
    database state differs.
    """

    def test_e006_fires_when_rls_absent(self, settings):
        from django.db import connection

        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s",
                ["boundary_testapp_booking"],
            )
            rls_enabled, rls_forced = cursor.fetchone()
        assert not rls_enabled and not rls_forced, (
            "precondition failed: boundary_testapp_booking already has RLS, "
            "so this is not the absent state the test claims to construct"
        )

        errors = _check_rls_enabled()
        e006 = [e for e in errors if e.id == "boundary.E006"]
        assert any("Table 'boundary_testapp_booking'" in e.msg and "model Booking)" in e.msg for e in e006), (
            f"expected boundary.E006 to report the unprotected Booking table; got {[e.msg for e in e006]}"
        )

    def test_e006_silent_when_rls_enabled_and_forced(self, settings):
        from django.db import connection

        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        _apply_rls_to_booking()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s",
                    ["boundary_testapp_booking"],
                )
                rls_enabled, rls_forced = cursor.fetchone()
            assert rls_enabled and rls_forced, (
                "precondition failed: RLS was not actually applied to "
                "boundary_testapp_booking, so this is not the present "
                "state the test claims to construct"
            )

            errors = _check_rls_enabled()
            e006 = [e for e in errors if e.id == "boundary.E006" and "Table 'boundary_testapp_booking'" in e.msg]
            assert not e006, f"expected boundary.E006 to stay silent for a protected table; got {[e.msg for e in e006]}"
        finally:
            _remove_rls_from_booking()


@pytest.mark.rls
@pytest.mark.django_db
class TestE006CannotDetermineRlsState:
    """Issue #34: E006's exception handling must not fail open.

    A bare ``except Exception: pass`` produces zero errors for a permissions
    failure, a dead connection, or a query timeout, which reads exactly
    like "every table is correctly protected". These tests draw the line
    the fix makes: django.db.utils.OperationalError/InterfaceError (the
    connection itself is unreachable, e.g. before the database is
    provisioned) stays a silent skip, because there is nothing to report
    against; anything else (the connection is live and the query against
    pg_class failed) must surface as boundary.W007 instead of vanishing.
    """

    def test_w007_fires_when_the_query_fails_on_a_live_connection(self, settings, monkeypatch):
        from django.db import connection
        from django.db.utils import ProgrammingError

        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        class _RaisingCursor:
            def __enter__(self):
                raise ProgrammingError("permission denied for table pg_class")

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        monkeypatch.setattr(connection, "cursor", lambda: _RaisingCursor())

        errors = _check_rls_enabled()
        w007 = [e for e in errors if e.id == "boundary.W007"]
        assert w007, "expected boundary.W007 when the pg_class query fails on a live connection"
        assert "boundary_testapp_booking" in w007[0].msg
        assert "permission denied" in w007[0].msg
        assert not any(e.id == "boundary.E006" for e in errors), (
            "a query failure must not also be reported as a confirmed missing policy"
        )

    def test_no_w007_when_the_connection_is_genuinely_unavailable(self, settings, monkeypatch):
        from django.db import connection
        from django.db.utils import OperationalError

        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        class _RaisingCursor:
            def __enter__(self):
                raise OperationalError("connection refused")

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        monkeypatch.setattr(connection, "cursor", lambda: _RaisingCursor())

        errors = _check_rls_enabled()
        assert not any(e.id == "boundary.W007" for e in errors), (
            "an unreachable connection is the legitimate pre-migrate skip, not a W007 case"
        )
        assert not any(e.id == "boundary.E006" for e in errors)

    def test_w007_fires_for_rls_bypassable_when_the_query_fails(self, settings, monkeypatch):
        from django.db import connection
        from django.db.utils import ProgrammingError

        from boundary.checks import _check_rls_bypassable

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        class _RaisingCursor:
            def __enter__(self):
                raise ProgrammingError("permission denied for table pg_roles")

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        monkeypatch.setattr(connection, "cursor", lambda: _RaisingCursor())

        errors = _check_rls_bypassable()
        w007 = [e for e in errors if e.id == "boundary.W007"]
        assert w007, "expected boundary.W007 when the pg_roles query fails on a live connection"
        assert "permission denied" in w007[0].msg
        assert not any(e.id == "boundary.W003" for e in errors)

    def test_no_w007_for_rls_bypassable_when_the_connection_is_unavailable(self, settings, monkeypatch):
        from django.db import connection
        from django.db.utils import OperationalError

        from boundary.checks import _check_rls_bypassable

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"

        class _RaisingCursor:
            def __enter__(self):
                raise OperationalError("connection refused")

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        monkeypatch.setattr(connection, "cursor", lambda: _RaisingCursor())

        errors = _check_rls_bypassable()
        assert errors == []


@pytest.mark.rls
@pytest.mark.django_db(transaction=True)
class TestE006QualifiesTableLookupByOid:
    """Issue #34: the pg_class lookup must resolve the model's real table,
    not an arbitrary same-named row from another schema.

    ``WHERE relname = %s`` with no schema qualification returns one row per
    schema containing a same-named table, and the old code's ``fetchone()``
    read whichever row PostgreSQL's index scan produced first. On this
    instance ``public`` always carries a low, fixed system OID (2200), so a
    naive "same name in two schemas" probe with the real table left in
    ``public`` cannot by itself distinguish old from new: ``public`` sorts
    first regardless. To build a discriminator that is not an accident of
    OID ordering, this test moves the REAL table out of ``public`` into a
    schema placed first on the connection's ``search_path`` (so it is
    genuinely where Django resolves the table from), then creates an
    unprotected decoy under the same name back in ``public``. The old,
    unqualified query has no way to know which schema `search_path`
    prefers and returns the first row by OID, which is the wrong, decoy
    row here; ``to_regclass()`` follows ``search_path`` the same way any
    ordinary query against the table would, and resolves the real one.
    """

    def test_check_resolves_the_search_path_table_not_a_decoy_in_public(self, settings):
        from django.db import connection

        from boundary.checks import _check_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        table = "boundary_testapp_booking"

        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS tenantschema")
            cursor.execute(f'ALTER TABLE public."{table}" SET SCHEMA tenantschema')
            cursor.execute("SET search_path = tenantschema, public")

        # EnableRLS/CreateTenantPolicy resolve the table name through this
        # same connection, so with search_path set they operate on the
        # relocated tenantschema.booking, the table Django itself now
        # resolves the model to.
        _apply_rls_to_booking()
        try:
            with connection.cursor() as cursor:
                # The decoy: same table name, back in public, deliberately
                # left WITHOUT RLS.
                cursor.execute(f'CREATE TABLE public."{table}" (id serial primary key)')

                cursor.execute(
                    "SELECT n.nspname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relname = %s ORDER BY n.nspname",
                    [table],
                )
                rows = dict((schema, (enabled, forced)) for schema, enabled, forced in cursor.fetchall())
                assert rows == {"public": (False, False), "tenantschema": (True, True)}, (
                    f"expected an unprotected decoy in public and the real, protected table in tenantschema; got {rows}"
                )

                # Prove the OLD, unqualified query actually reads the wrong
                # row in this construction: fetchone() takes whichever row
                # comes first with no regard for search_path, and here that
                # is the unprotected public decoy.
                cursor.execute(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s",
                    [table],
                )
                old_query_result = cursor.fetchone()
                assert old_query_result == (False, False), (
                    f"expected this construction to reproduce the old query's false read; got {old_query_result}"
                )

            errors = _check_rls_enabled()
            e006 = [e for e in errors if e.id == "boundary.E006" and f"Table '{table}'" in e.msg]
            assert not e006, (
                f"expected the OID-qualified lookup to resolve the real, "
                f"RLS-protected tenantschema.{table} via search_path, not "
                f"the unprotected public decoy; got {[e.msg for e in e006]}"
            )
        finally:
            from boundary.migrations_ops import DropTenantPolicy

            with connection.cursor() as cursor:
                cursor.execute(f'DROP TABLE IF EXISTS public."{table}"')
            state = _fake_migration_state()
            with connection.schema_editor() as editor:
                DropTenantPolicy("Booking").database_forwards("boundary_testapp", editor, state, state)
            _remove_rls_from_booking()
            with connection.cursor() as cursor:
                cursor.execute(f'ALTER TABLE tenantschema."{table}" SET SCHEMA public')
                cursor.execute("RESET search_path")
                cursor.execute("DROP SCHEMA IF EXISTS tenantschema CASCADE")

    def test_to_regclass_returns_null_for_a_nonexistent_table(self):
        """Sanity check for the row-is-None branch: to_regclass() must
        behave the same as the old fetchone() == None case for a table
        that genuinely does not exist, not raise."""
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", ["definitely_does_not_exist_xyz"])
            resolved = cursor.fetchone()[0]
        assert resolved is None


@pytest.mark.rls
@pytest.mark.django_db
class TestW009SetDbSessionVarDisabledWithRlsEnabled:
    """Issue #53: boundary.W009 fires only for the opt-out-plus-RLS-enabled
    combination, not for either condition alone.

    Reuses _apply_rls_to_booking()/_remove_rls_from_booking() (the same
    real EnableRLS/CreateTenantPolicy migration operations
    TestE006FiresOnMissingRls uses) so RLS state is genuinely constructed,
    not assumed.
    """

    def test_fires_when_opt_out_is_on_and_rls_is_enabled(self, settings):
        from boundary.checks import _check_db_session_var_disabled_with_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        _apply_rls_to_booking()
        try:
            errors = _check_db_session_var_disabled_with_rls_enabled()
            w009 = [e for e in errors if e.id == "boundary.W009"]
            assert any("boundary_testapp_booking" in e.msg for e in w009), (
                f"expected boundary.W009 to name the RLS-protected Booking table; got {[e.msg for e in errors]}"
            )
        finally:
            _remove_rls_from_booking()

    def test_absent_when_opt_out_is_on_but_rls_is_not_enabled(self, settings):
        """Opt-out alone, with no RLS, is exactly the deployment #53 exists
        to serve: it must not be warned about."""
        from boundary.checks import _check_db_session_var_disabled_with_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        errors = _check_db_session_var_disabled_with_rls_enabled()
        assert not any(e.id == "boundary.W009" for e in errors)

    def test_absent_when_rls_is_enabled_but_opt_out_is_off(self, settings):
        """RLS enabled at the BOUNDARY_SET_DB_SESSION_VAR default (True) is
        today's ordinary, correctly-functioning configuration."""
        from boundary.checks import _check_db_session_var_disabled_with_rls_enabled

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_SET_DB_SESSION_VAR = True

        _apply_rls_to_booking()
        try:
            errors = _check_db_session_var_disabled_with_rls_enabled()
            assert not any(e.id == "boundary.W009" for e in errors)
        finally:
            _remove_rls_from_booking()

    def test_reachable_through_the_registered_check_registry(self, settings):
        from django.core.checks import registry

        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        _apply_rls_to_booking()
        try:
            errors = registry.run_checks()
            assert any(e.id == "boundary.W009" for e in errors), (
                f"expected boundary.W009 reachable via the registered check "
                f"pipeline, not just the private function; got {[e.id for e in errors]}"
            )
        finally:
            _remove_rls_from_booking()


class TestE008ProductionPosture:
    """AC-CTX-012 (BR-CHK-001, issue #82): boundary.E008 refuses an unsafe
    production posture.

    Every test that calls ``_check_production_posture()`` directly runs with
    no ``django_db`` marker, deliberately. E008 is settings-only: it reads
    ``settings`` and issues no query, so a test that needed the database to
    reach E008 would mean the check had grown a connection it must not have.
    The two tests that drive the full check pipeline through a management
    command are marked, because the pipeline's other checks (E006, W003, W009)
    do touch the database.
    """

    def test_e008_fires_for_strict_mode_false_with_debug_false(self, settings):
        from boundary.checks import _check_production_posture

        settings.DEBUG = False
        settings.BOUNDARY_STRICT_MODE = False
        settings.BOUNDARY_SET_DB_SESSION_VAR = True

        errors = _check_production_posture()

        assert len(errors) == 1, f"expected exactly one E008; got {[e.msg for e in errors]}"
        assert errors[0].id == "boundary.E008"
        assert "BOUNDARY_STRICT_MODE" in errors[0].msg
        assert "BOUNDARY_SET_DB_SESSION_VAR" not in errors[0].msg, (
            "the Error must name only the setting that tripped it"
        )
        assert "BOUNDARY_STRICT_MODE = True" in errors[0].hint
        assert "SILENCED_SYSTEM_CHECKS" in errors[0].hint

    def test_e008_fires_for_session_var_false_with_debug_false(self, settings):
        from boundary.checks import _check_production_posture

        settings.DEBUG = False
        settings.BOUNDARY_STRICT_MODE = True
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        errors = _check_production_posture()

        assert len(errors) == 1, f"expected exactly one E008; got {[e.msg for e in errors]}"
        assert errors[0].id == "boundary.E008"
        assert "BOUNDARY_SET_DB_SESSION_VAR" in errors[0].msg
        assert "BOUNDARY_STRICT_MODE" not in errors[0].msg

    def test_e008_reports_one_error_per_offending_setting(self, settings):
        from boundary.checks import _check_production_posture

        settings.DEBUG = False
        settings.BOUNDARY_STRICT_MODE = False
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        errors = [e for e in _check_production_posture() if e.id == "boundary.E008"]

        assert len(errors) == 2, f"expected two E008 Errors, one per setting; got {[e.msg for e in errors]}"
        named = sorted(
            "BOUNDARY_STRICT_MODE" if "BOUNDARY_STRICT_MODE" in e.msg else "BOUNDARY_SET_DB_SESSION_VAR" for e in errors
        )
        assert named == ["BOUNDARY_SET_DB_SESSION_VAR", "BOUNDARY_STRICT_MODE"]

    def test_e008_silent_with_debug_true_while_w001_still_fires(self, settings):
        """The pairing: a warning in development, an Error in production.
        Positive control on the same settings that produce two Errors above,
        so a check that had stopped firing entirely could not pass this."""
        from boundary.checks import _check_production_posture, _check_strict_mode

        settings.DEBUG = True
        settings.BOUNDARY_STRICT_MODE = False
        settings.BOUNDARY_SET_DB_SESSION_VAR = False

        assert not any(e.id == "boundary.E008" for e in _check_production_posture())
        assert any(e.id == "boundary.W001" for e in _check_strict_mode()), (
            "W001 must be unchanged at DEBUG = True (BR-CHK-001)"
        )

    def test_e008_silent_at_the_safe_defaults_with_debug_false(self, settings):
        """The control: DEBUG = False is not itself the offence."""
        from boundary.checks import _check_production_posture

        settings.DEBUG = False
        settings.BOUNDARY_STRICT_MODE = True
        settings.BOUNDARY_SET_DB_SESSION_VAR = True

        assert _check_production_posture() == []

    def test_e008_issues_no_query_with_an_unreachable_database(self, settings):
        """AC-CTX-012's no-database half. The default alias is pointed at an
        unreachable host; a settings-only check returns the same single Error
        with no OperationalError escaping and no boundary.W007, which is what
        every database-touching check in this module degrades to."""
        from boundary.checks import _check_production_posture

        settings.DEBUG = False
        settings.BOUNDARY_STRICT_MODE = False
        settings.BOUNDARY_SET_DB_SESSION_VAR = True
        settings.DATABASES = {
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": "boundary_unreachable",
                "HOST": "203.0.113.1",
                "PORT": "1",
                "USER": "nobody",
                "PASSWORD": "nobody",
            }
        }

        errors = _check_production_posture()

        assert [e.id for e in errors] == ["boundary.E008"]
        assert not any(e.id == "boundary.W007" for e in errors)

    @pytest.mark.django_db
    def test_e008_silenced_by_id_reports_nothing_through_call_command(self, settings):
        """SILENCED_SYSTEM_CHECKS is the documented, greppable escape hatch,
        so it must work through the real check pipeline, not just the private
        function. call_command('check') exits without raising."""
        from django.core.management import call_command

        settings.DEBUG = False
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_STRICT_MODE = False
        settings.BOUNDARY_SET_DB_SESSION_VAR = False
        # E004 and E006 are silenced alongside it because tests/settings.py
        # deliberately sets no MIDDLEWARE (so E004 always fires) and the test
        # app ships no migrations, so its tables are created by run_syncdb
        # without RLS (so E006 always fires). Neither is what this test is
        # about, and leaving them live would make call_command("check") raise
        # whatever E008 did, so the silence of E008 would prove nothing.
        settings.SILENCED_SYSTEM_CHECKS = ["boundary.E008", "boundary.E004", "boundary.E006"]

        call_command("check")

    @pytest.mark.django_db
    def test_e008_fires_through_the_migrate_path_at_the_test_runner_debug_value(self, settings):
        """AC-CTX-012's test-runner half. Shaped as a consumer's test settings
        are: BOUNDARY_STRICT_MODE = False and DEBUG left at the False value the
        test runner already set, never assigned here. The checks run the way
        test-database creation runs them, through `migrate` rather than
        `call_command("check")`: BaseCommand.execute() runs the system checks
        before handle(), so SystemCheckError is raised and no migration
        touches the database.
        """
        from django.core.management import call_command
        from django.core.management.base import SystemCheckError

        assert settings.DEBUG is False, (
            "the test runner is expected to have set DEBUG False; this test asserts "
            "the check fires at that value without setting it"
        )
        settings.BOUNDARY_TENANT_MODEL = "boundary_testapp.Tenant"
        settings.BOUNDARY_STRICT_MODE = False
        # The ambient errors this suite's settings always produce, silenced for
        # the same reason as the test above: E008 must be the error that raises
        # here, not one of E004/E006 raising while E008 goes unchecked.
        settings.SILENCED_SYSTEM_CHECKS = ["boundary.E004", "boundary.E006"]

        # skip_checks=False explicitly: call_command() defaults it to True
        # (django/core/management/__init__.py), so a plain call_command("migrate")
        # runs NO system checks and this test would pass vacuously by never
        # reaching the check pipeline it exists to exercise. Real test-database
        # creation reaches BaseCommand.execute() through the argv path, where
        # the default is the opposite.
        with pytest.raises(SystemCheckError) as excinfo:
            call_command("migrate", run_syncdb=False, verbosity=0, skip_checks=False)

        message = str(excinfo.value)
        assert "boundary.E008" in message
        assert "BOUNDARY_STRICT_MODE" in message
        assert "including under the test runner, where DEBUG is False" in message, (
            f"the hint must name the test-runner case in those terms (BR-CHK-001); got {message}"
        )
        assert "SILENCED_SYSTEM_CHECKS" in message

    def test_boundary_own_test_settings_do_not_trip_e008(self):
        """BR-CHK-001: boundary's own suite needs no SILENCED_SYSTEM_CHECKS
        entry because tests/settings.py sets BOUNDARY_STRICT_MODE = True and
        leaves BOUNDARY_SET_DB_SESSION_VAR at its True default. Asserted
        against the settings module directly rather than against the live
        settings object, which other tests in this file mutate, so a future
        change to either line fails this test rather than the whole suite's
        database creation.
        """
        import settings as test_settings

        assert getattr(test_settings, "BOUNDARY_STRICT_MODE", True) is True, (
            "tests/settings.py must not set BOUNDARY_STRICT_MODE = False without "
            "adding 'boundary.E008' to SILENCED_SYSTEM_CHECKS in the same change "
            "(BR-CHK-001); the suite would otherwise fail test-database creation"
        )
        assert getattr(test_settings, "BOUNDARY_SET_DB_SESSION_VAR", True) is True, (
            "tests/settings.py must not set BOUNDARY_SET_DB_SESSION_VAR = False "
            "without adding 'boundary.E008' to SILENCED_SYSTEM_CHECKS in the same "
            "change (BR-CHK-001)"
        )


class TestE010BoundaryDatabases:
    """boundary.E010: BOUNDARY_DATABASES names only configured aliases (BR-CTX-011)."""

    def _e010(self):
        return [e for e in check_boundary_configuration(None) if e.id == "boundary.E010"]

    def test_unset_is_silent(self, settings):
        if hasattr(settings, "BOUNDARY_DATABASES"):
            del settings.BOUNDARY_DATABASES
        assert self._e010() == []

    def test_configured_aliases_are_silent(self, settings):
        settings.BOUNDARY_DATABASES = ["default"]
        assert self._e010() == []

    def test_a_single_string_is_accepted(self, settings):
        settings.BOUNDARY_DATABASES = "default"
        assert self._e010() == []

    def test_unknown_alias_is_an_error_naming_it(self, settings):
        settings.BOUNDARY_DATABASES = ["default", "analyitcs"]
        errors = self._e010()
        assert len(errors) == 1
        assert "'analyitcs'" in errors[0].msg

    def test_non_string_entries_are_an_error(self, settings):
        settings.BOUNDARY_DATABASES = ["default", 3]
        assert len(self._e010()) == 1
