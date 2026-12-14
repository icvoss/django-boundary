"""CreateTenantPathPolicy: opt-in RLS for path-scoped models (BR-RLS-023, issue #73).

The ORM-only contract stays the default for ``make_tenant_path_mixin``
models, and ``tests/test_rls.py::TestPathScopedModelHasNoOwnRls`` still pins
it: without this operation, a direct SELECT on the child table sees every
tenant's rows. That test is the falsifier for the enforcement tests here,
which apply the operation to the same tables and assert the opposite.

Every enforcement assertion runs through ``app_conn``, the non-superuser
``icv_app`` role, because PostgreSQL exempts a superuser or BYPASSRLS role
from every policy and would pass a broken policy as readily as a correct one.
"""

import logging

import pytest
from django.db import connection, connections

from boundary.exceptions import PathPolicyRefusedError
from boundary.migrations_ops import (
    CreateTenantPathPolicy,
    CreateTenantPolicy,
    EnableRLS,
    tenant_path_predicate,
)
from boundary.testing import set_tenant


def _state():
    from django.apps import apps

    return type("FakeState", (), {"apps": apps})()


def _apply(*operations):
    state = _state()
    with connection.schema_editor() as editor:
        for operation in operations:
            operation.database_forwards("boundary_testapp", editor, state, state)


def _reverse(*operations):
    state = _state()
    with connection.schema_editor() as editor:
        for operation in operations:
            operation.database_backwards("boundary_testapp", editor, state, state)


def _quote(name):
    return f'"{name}"'


# ── Construction, serialisation and refusals (every backend) ──────────


class TestConstructionAndRefusals:
    """Asks 1 and 2: the operation's shape, and the refusals before any DDL."""

    def test_deconstruct_carries_the_path_and_omits_an_unset_app_label(self):
        name, args, kwargs = CreateTenantPathPolicy("BrandAsset", "brand__merchant").deconstruct()
        assert name == "CreateTenantPathPolicy"
        assert args == []
        assert kwargs == {"model_name": "BrandAsset", "tenant_path": "brand__merchant"}

    def test_deconstruct_includes_app_label_when_set(self):
        _, _, kwargs = CreateTenantPathPolicy("BrandAsset", "brand__merchant", app_label="other").deconstruct()
        assert kwargs["app_label"] == "other"

    def test_describe_names_the_path_and_the_model(self):
        text = CreateTenantPathPolicy("BrandAsset", "brand__merchant").describe()
        assert "brand__merchant" in text
        assert "BrandAsset" in text

    def test_a_three_hop_path_is_refused_at_construction(self):
        """Ask 2: deeper than two hops is refused with a clear error, so the
        migration module fails to load rather than emitting a policy."""
        with pytest.raises(PathPolicyRefusedError, match=r"walks 3 relations.*at most 2"):
            CreateTenantPathPolicy("Deep", "a__b__c__merchant")

    def test_a_path_with_no_hop_is_refused_and_points_at_create_tenant_policy(self):
        with pytest.raises(PathPolicyRefusedError, match="CreateTenantPolicy"):
            CreateTenantPathPolicy("Brand", "merchant")

    @pytest.mark.parametrize("path", ["", "brand____merchant", "brand__"])
    def test_an_empty_or_malformed_path_is_refused(self, path):
        with pytest.raises(PathPolicyRefusedError):
            CreateTenantPathPolicy("BrandAsset", path)

    def test_one_and_two_hop_paths_construct(self):
        CreateTenantPathPolicy("BrandAsset", "brand__merchant")
        CreateTenantPathPolicy("AssetVariant", "asset__brand__merchant")


class TestPredicate:
    """The SQL each path compiles to, and the refusals that need the model."""

    def test_one_hop_predicate(self):
        from boundary_testapp.models import BrandAsset

        predicate, pg_type = tenant_path_predicate(BrandAsset, "brand__merchant", _quote)
        assert predicate == (
            '"brand_id" IN (SELECT boundary_hop_1."id" FROM "boundary_testapp_brand" AS boundary_hop_1 '
            'WHERE boundary_hop_1."merchant_id" = boundary_current_tenant_id())'
        )
        assert pg_type == "bigint"

    def test_two_hop_predicate_nests_one_subquery_per_hop(self):
        from boundary_testapp.models import AssetVariant

        predicate, _ = tenant_path_predicate(AssetVariant, "asset__brand__merchant", _quote)
        assert predicate == (
            '"asset_id" IN (SELECT boundary_hop_1."id" FROM "boundary_testapp_brandasset" AS boundary_hop_1 '
            'WHERE boundary_hop_1."brand_id" IN (SELECT boundary_hop_2."id" FROM "boundary_testapp_brand" '
            'AS boundary_hop_2 WHERE boundary_hop_2."merchant_id" = boundary_current_tenant_id()))'
        )

    def test_a_segment_that_is_not_a_field_is_refused(self):
        from boundary_testapp.models import BrandAsset

        with pytest.raises(PathPolicyRefusedError, match="has no field 'nope'"):
            tenant_path_predicate(BrandAsset, "nope__merchant", _quote)

    def test_a_segment_that_is_not_a_forward_relation_is_refused(self):
        from boundary_testapp.models import BrandAsset

        with pytest.raises(PathPolicyRefusedError, match="not a forward ForeignKey"):
            tenant_path_predicate(BrandAsset, "label__merchant", _quote)

    def test_a_reverse_relation_hop_is_refused(self):
        from boundary_testapp.models import Brand

        with pytest.raises(PathPolicyRefusedError, match="not a forward ForeignKey"):
            tenant_path_predicate(Brand, "brandasset__merchant", _quote)

    def test_a_path_ending_anywhere_but_the_tenant_model_is_refused(self):
        """``corrected_by__booking`` is a real two-hop path, but it ends at a
        Booking, not a Tenant: a policy comparing booking_id with a tenant id
        would silently hide every row."""
        from boundary_testapp.models import Invoice

        with pytest.raises(PathPolicyRefusedError, match="not the configured tenant model"):
            tenant_path_predicate(Invoice, "corrected_by__booking", _quote)


@pytest.mark.django_db(transaction=True, databases=["default", "eu-west"])
class TestNonPostgresqlAliasIsALoggedNoOp:
    """BR-RLS-021's vendor gate applies to the new operation too."""

    def test_forwards_and_backwards_emit_nothing_and_log_once_each(self, caplog):
        state = _state()
        op = CreateTenantPathPolicy("BrandAsset", "brand__merchant")
        with (
            caplog.at_level(logging.INFO, logger="boundary.migrations"),
            connections["eu-west"].schema_editor(collect_sql=True) as editor,
        ):
            op.database_forwards("boundary_testapp", editor, state, state)
            op.database_backwards("boundary_testapp", editor, state, state)
            collected = list(editor.collected_sql)
        assert collected == []
        lines = [r for r in caplog.records if "CreateTenantPathPolicy" in r.getMessage()]
        assert len(lines) == 2

    def test_a_denying_router_is_a_silent_skip_in_both_directions(self, caplog):
        from django.test import override_settings

        class DenyAll:
            def allow_migrate(self, db, app_label, model_name=None, **hints):
                return False

        state = _state()
        op = CreateTenantPathPolicy("BrandAsset", "brand__merchant", app_label="boundary_testapp")
        assert "boundary_testapp.BrandAsset" in op.describe()
        with (
            caplog.at_level(logging.INFO, logger="boundary.migrations"),
            override_settings(DATABASE_ROUTERS=[DenyAll()]),
            connections["eu-west"].schema_editor(collect_sql=True) as editor,
        ):
            op.database_forwards("boundary_testapp", editor, state, state)
            op.database_backwards("boundary_testapp", editor, state, state)
            assert list(editor.collected_sql) == []
        assert [r for r in caplog.records if r.name == "boundary.migrations"] == []


# ── PostgreSQL enforcement, as the non-superuser icv_app role (ask 5) ──


def _seed_brands(tenant_a, tenant_b):
    from boundary_testapp.models import AssetVariant, Brand, BrandAsset

    with set_tenant(tenant_a):
        brand_a = Brand.objects.create(name="Brand A")
        asset_a = BrandAsset.objects.create(brand=brand_a, label="a1")
        BrandAsset.objects.create(brand=brand_a, label="a2")
        AssetVariant.objects.create(asset=asset_a, fmt="a-webp")
    with set_tenant(tenant_b):
        brand_b = Brand.objects.create(name="Brand B")
        asset_b = BrandAsset.objects.create(brand=brand_b, label="b1")
        AssetVariant.objects.create(asset=asset_b, fmt="b-webp")
    return brand_a, brand_b, asset_a, asset_b


def _as_tenant(cur, tenant):
    cur.execute("SELECT set_config('app.current_tenant_id', %s, true)", [str(tenant.pk)])


BRANDASSET_OPS = (EnableRLS("BrandAsset"), CreateTenantPathPolicy("BrandAsset", "brand__merchant"))
VARIANT_OPS = (EnableRLS("AssetVariant"), CreateTenantPathPolicy("AssetVariant", "asset__brand__merchant"))


@pytest.mark.rls
@pytest.mark.django_db(transaction=True)
class TestPathPolicyEnforcement:
    """AC-RLS-021: the child table is isolated at the database layer.

    Only the CHILD carries a policy in the read tests: the parent (Brand)
    has no RLS here, so nothing but the path policy can be what hides tenant
    B's rows. ``TestPathScopedModelHasNoOwnRls`` in test_rls.py is the same
    SELECT without the operation, and returns every tenant's rows.
    """

    def test_ac_rls_021_direct_select_on_a_one_hop_child_sees_none_of_tenant_b(self, tenant_a, tenant_b, app_conn):
        _seed_brands(tenant_a, tenant_b)
        _apply(*BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                cur.execute("SELECT label FROM boundary_testapp_brandasset ORDER BY label")
                labels = [row[0] for row in cur.fetchall()]
                cur.execute("ROLLBACK")
            assert labels == ["a1", "a2"]
        finally:
            _reverse(*BRANDASSET_OPS)

    def test_ac_rls_021_direct_select_on_a_two_hop_child_sees_none_of_tenant_b(self, tenant_a, tenant_b, app_conn):
        _seed_brands(tenant_a, tenant_b)
        _apply(*VARIANT_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                cur.execute("SELECT fmt FROM boundary_testapp_assetvariant")
                rows_a = [row[0] for row in cur.fetchall()]
                _as_tenant(cur, tenant_b)
                cur.execute("SELECT fmt FROM boundary_testapp_assetvariant")
                rows_b = [row[0] for row in cur.fetchall()]
                cur.execute("ROLLBACK")
            assert rows_a == ["a-webp"]
            assert rows_b == ["b-webp"]
        finally:
            _reverse(*VARIANT_OPS)

    def test_no_tenant_context_sees_nothing(self, tenant_a, tenant_b, app_conn):
        _seed_brands(tenant_a, tenant_b)
        _apply(*BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                cur.execute("SELECT count(*) FROM boundary_testapp_brandasset")
                count = cur.fetchone()[0]
                cur.execute("ROLLBACK")
            assert count == 0
        finally:
            _reverse(*BRANDASSET_OPS)

    def test_ac_rls_021_with_check_refuses_a_child_pointing_at_tenant_b_parent(self, tenant_a, tenant_b, app_conn):
        import psycopg

        brand_a, brand_b, _, _ = _seed_brands(tenant_a, tenant_b)
        _apply(*BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                    cur.execute(
                        "INSERT INTO boundary_testapp_brandasset (brand_id, label) VALUES (%s, 'smuggled')",
                        [brand_b.pk],
                    )
                cur.execute("ROLLBACK")

                # Positive control: the same INSERT pointing at tenant A's own
                # parent is admitted, so the refusal above is the predicate and
                # not a missing grant.
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                cur.execute(
                    "INSERT INTO boundary_testapp_brandasset (brand_id, label) VALUES (%s, 'own')",
                    [brand_a.pk],
                )
                cur.execute("ROLLBACK")
        finally:
            _reverse(*BRANDASSET_OPS)

    def test_with_check_refuses_moving_a_row_under_tenant_b_parent(self, tenant_a, tenant_b, app_conn):
        import psycopg

        _, brand_b, _, _ = _seed_brands(tenant_a, tenant_b)
        _apply(*BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                    cur.execute("UPDATE boundary_testapp_brandasset SET brand_id = %s", [brand_b.pk])
                cur.execute("ROLLBACK")
        finally:
            _reverse(*BRANDASSET_OPS)

    def test_ac_rls_021_with_check_refuses_a_two_hop_child_pointing_at_tenant_b(self, tenant_a, tenant_b, app_conn):
        import psycopg

        _, _, _, asset_b = _seed_brands(tenant_a, tenant_b)
        _apply(*VARIANT_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                    cur.execute(
                        "INSERT INTO boundary_testapp_assetvariant (asset_id, fmt) VALUES (%s, 'smuggled')",
                        [asset_b.pk],
                    )
                cur.execute("ROLLBACK")
        finally:
            _reverse(*VARIANT_OPS)

    def test_the_admin_bypass_policy_is_included(self, tenant_a, tenant_b, app_conn):
        _seed_brands(tenant_a, tenant_b)
        _apply(*BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                cur.execute("SELECT set_config('app.boundary_admin', 'true', true)")
                cur.execute("SELECT count(*) FROM boundary_testapp_brandasset")
                count = cur.fetchone()[0]
                cur.execute("ROLLBACK")
            assert count == 3
        finally:
            _reverse(*BRANDASSET_OPS)

    def test_composes_with_rls_on_the_parent(self, tenant_a, tenant_b, app_conn):
        """With the parent's own column policy applied too (the realistic
        shape), the child still sees exactly tenant A's rows."""
        _seed_brands(tenant_a, tenant_b)
        parent_ops = (EnableRLS("Brand"), CreateTenantPolicy("Brand", tenant_column="merchant_id"))
        _apply(*parent_ops, *BRANDASSET_OPS)
        try:
            with app_conn.cursor() as cur:
                cur.execute("BEGIN")
                _as_tenant(cur, tenant_a)
                cur.execute("SELECT count(*) FROM boundary_testapp_brandasset")
                count = cur.fetchone()[0]
                cur.execute("ROLLBACK")
            assert count == 2
        finally:
            _reverse(*BRANDASSET_OPS, *parent_ops)


def _policies(table):
    with connection.cursor() as cur:
        cur.execute(
            "SELECT polname FROM pg_policy WHERE polrelid = to_regclass(%s)::oid ORDER BY polname",
            [table],
        )
        return [row[0] for row in cur.fetchall()]


@pytest.mark.rls
@pytest.mark.django_db
class TestPathPolicyLifecycle:
    def test_forwards_creates_both_policies_and_backwards_drops_them(self):
        op = CreateTenantPathPolicy("BrandAsset", "brand__merchant")
        _apply(op)
        assert _policies("boundary_testapp_brandasset") == ["boundary_admin_bypass", "boundary_tenant_isolation"]
        _reverse(op)
        assert _policies("boundary_testapp_brandasset") == []

    def test_a_refused_path_leaves_the_table_untouched(self):
        op = CreateTenantPathPolicy("BrandAsset", "label__merchant")
        with pytest.raises(PathPolicyRefusedError):
            _apply(op)
        assert _policies("boundary_testapp_brandasset") == []

    def test_enable_rls_reverse_drops_the_path_policies_by_name(self):
        _apply(*BRANDASSET_OPS)
        _reverse(BRANDASSET_OPS[0])
        assert _policies("boundary_testapp_brandasset") == []


@pytest.mark.rls
@pytest.mark.django_db
class TestE006CoversOptedInPathScopedTables:
    """Ask 3: E006 checks a path-scoped table once it carries a path policy."""

    def _e006_for(self, table):
        from boundary.checks import _check_rls_enabled

        return [e for e in _check_rls_enabled() if e.id == "boundary.E006" and f"'{table}'" in e.msg]

    def test_no_policy_means_orm_only_and_no_error(self):
        assert self._e006_for("boundary_testapp_brandasset") == []

    def test_a_policy_without_rls_enabled_is_an_error(self):
        _apply(CreateTenantPathPolicy("BrandAsset", "brand__merchant"))
        errors = self._e006_for("boundary_testapp_brandasset")
        assert len(errors) == 1
        assert "path-scoped" in errors[0].msg
        assert "EnableRLS" in errors[0].hint

    def test_a_policy_with_rls_enabled_and_forced_passes(self):
        _apply(*BRANDASSET_OPS)
        assert self._e006_for("boundary_testapp_brandasset") == []

    def test_w009_reports_an_opted_in_path_table_when_the_session_variable_is_off(self, settings):
        from boundary.checks import _check_db_session_var_disabled_with_rls_enabled

        settings.BOUNDARY_SET_DB_SESSION_VAR = False
        _apply(*BRANDASSET_OPS)
        warnings = [
            w
            for w in _check_db_session_var_disabled_with_rls_enabled()
            if w.id == "boundary.W009" and "boundary_testapp_brandasset" in w.msg
        ]
        assert len(warnings) == 1
