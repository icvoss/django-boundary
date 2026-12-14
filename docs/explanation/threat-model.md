# Threat model

This page is the one-page threat model for django-boundary (readiness plan gate
G1). It lists what boundary protects, where it trusts its inputs, what an
attacker is assumed to be able to do, and, for each control, the test that
fails if the control stops working. [Isolation layers and the threat
model](isolation-layers.md) explains the layers in depth; this page is the
checklist.

## Assets

- **Tenant-scoped rows**: every row of a model using `TenantMixin`,
  `make_tenant_mixin()` or `make_tenant_path_mixin()`, and every row of an
  adopted table (`BOUNDARY_TENANT_APPS`).
- **The active-tenant context**: the `ContextVar` and the PostgreSQL session
  variable (`BOUNDARY_DB_SESSION_VAR`) that both layers read.
- **The admin bypass flag** (`BOUNDARY_ADMIN_FLAG_VAR`), which lifts RLS for
  every tenant.
- **The ORM filter lift** (`all_tenants()`), which lifts `TenantManager`'s
  tenant filter and its strict-mode raise for a block.

## Trust boundaries

| Boundary | boundary trusts | boundary does not trust |
|---|---|---|
| Request to resolver | That a resolver returns the tenant the request names | That the caller may act for that tenant. Resolving is not authorising (BR-RES-009). Authorisation is the consumer's, or a membership resolver's, job. |
| Resolver to context | The resolver's tenant object | Nothing else in the request |
| Context to database | That the session variable equals the context's tenant, inside a transaction | That a session variable outlives its transaction |
| Application to PostgreSQL | That the connecting role is neither a superuser nor `BYPASSRLS` | Raw SQL, third-party queries and the `unscoped` manager: RLS applies to them |

## Attacker capabilities assumed

1. An authenticated user of tenant A who can send any header, host, cookie or
   bearer token.
2. Application code with a bug: an unscoped query, raw SQL, a missing
   context, a cross-tenant foreign key.
3. A worker process that holds a stale view of tenant state.

Out of scope: an attacker who controls the database role, the settings
module or the deployment. A superuser connection defeats RLS by design;
`boundary.W003` reports it.

## Controls and their falsifying tests

Each control names a test in this repository that fails if the control is
removed. Paths are under `tests/`.

| # | Control | Falsifying test |
|---|---|---|
| C1 | ORM queries are filtered to the active tenant; with no tenant, strict mode raises instead of returning every row | `test_models.py::...::test_strict_mode_raises`, `test_create_without_context_raises_strict` |
| C2 | RLS filters raw SQL to the active tenant, and an empty context returns no rows, for a non-superuser role | `test_rls.py::...::test_rls_filters_raw_sql_by_tenant`, `test_rls_empty_context_returns_zero` |
| C3 | RLS rejects a write for another tenant | `test_rls.py::...::test_rls_blocks_cross_tenant_insert` |
| C4 | The session variable survives to the view under autocommit and `ATOMIC_REQUESTS` | `test_atomic_requests_session_variable.py` (all three arms) |
| C5 | Code outside boundary that enters context through `TenantContext.using()` keeps the variable; the copied skip-on-`ATOMIC_REQUESTS` pattern does not | `test_session_variable_entry_points.py::TestDownstreamMiddlewareUsingTenantContextUsing` |
| C6 | The variable is set on every RLS alias: `BOUNDARY_DATABASES` and the tenant's regional alias | `test_session_variable_entry_points.py::TestBoundaryDatabasesSetting`, `TestTenantMiddlewareRegionalAlias` |
| C7 | Context and variable are restored after the block, after an exception, and between requests | `test_context.py::...::test_exception_in_body_restores_context`, `test_middleware.py::...::test_context_cleared_after_request` |
| C8 | Context survives an `await` under ASGI | `test_middleware.py::TestAsgiIntegration::test_tenant_present_before_and_after_await` |
| C9 | An inactive tenant is refused | `test_middleware.py::...::test_inactive_returns_403` |
| C10 | `SubdomainResolver` refuses a foreign host when a parent domain is set, and `boundary.W008` warns when none is | `test_resolvers.py::...::test_foreign_host_with_colliding_label_is_rejected`, `test_checks.py::...::test_fires_for_subdomain_resolver_without_parent_domain` |
| C11 | A client-controlled resolver (`HeaderResolver`, `JWTClaimResolver`) with `django.contrib.auth` installed warns, because the client chooses the tenant | `test_checks.py::TestW006ClientControlledResolverWithoutMembershipCheck` |
| C12 | A superuser or `BYPASSRLS` connection is reported | `test_checks.py::...::test_w003_fires_for_the_default_test_connection` |
| C13 | Production refuses to start with strict mode or the session variable switched off | `test_checks.py::...::test_e008_fires_for_strict_mode_false_with_debug_false`, `test_e008_fires_for_session_var_false_with_debug_false` |
| C14 | The admin bypass flag is transaction-local, verified on entry, and cleared on exit and on exception | `test_context.py::...::test_flag_is_cleared_after_block`, `test_flag_is_cleared_after_exception_in_block` |
| C15 | A cross-tenant foreign key fails `full_clean()` | `test_cross_tenant_fk.py::...::test_cross_tenant_fk_raises_on_full_clean` |
| C16 | A tenant invalidated in another process is not served from this one's cache when `BOUNDARY_RESOLVER_CACHE_SHARED` is set, and an unreadable shared cache fails closed | `test_resolver_cache_shared.py::TestSharedInvalidation` |
| C17 | A path-scoped table that opted in with `CreateTenantPathPolicy` is isolated at the database: a direct `SELECT` under tenant A returns none of tenant B's rows (one and two hops), and `WITH CHECK` refuses a child inserted or moved under tenant B's parent, for a non-superuser role. Paths deeper than two hops are refused before any DDL, and `boundary.E006` reports a path policy on a table whose RLS is not enabled and forced | `test_path_policy.py::TestPathPolicyEnforcement` (falsifier: `test_rls.py::TestPathScopedModelHasNoOwnRls`, the same `SELECT` without the opt-in, returns every tenant's rows), `test_path_policy.py::TestConstructionAndRefusals::test_a_three_hop_path_is_refused_at_construction`, `test_path_policy.py::TestE006CoversOptedInPathScopedTables` |
| C18 | `all_tenants()` lifts only the ORM read filter, only for its block: writes still need a tenant, the lift is reset by token on exit and on exception, nests correctly, never reaches another thread or task, fires `all_tenants_activated` on entry, and grants no database access (RLS still applies without `admin_bypass()`) | `test_all_tenants.py::TestWritesAreUnaffected`, `TestAcCtx015ReadsSeeEveryTenant::test_on_exit_the_filter_and_the_strict_raise_are_restored`, `TestScopeDoesNotLeak`, `TestAuditSignal`, `TestAcCtx016AdminWithRlsEnforced::test_falsifier_the_lift_alone_does_not_pass_rls` |

## Known limits

These are accepted, documented, and not controls:

- **`JWTClaimResolver` does not verify the token's signature.** It reads a
  claim from any well-formed bearer token, so it is exactly as
  client-controlled as `HeaderResolver`. Put a resolver that checks
  membership first, or verify the token in authentication middleware before
  trusting the claim (C11 warns).
- **A cross-tenant foreign key written through `save()`, `bulk_create()`,
  `update()` or raw SQL is not caught.** C15 runs from `full_clean()` only.
  `test_cross_tenant_fk.py::...::test_save_alone_does_not_catch_cross_tenant_fk`
  pins that limit so it cannot be mistaken for coverage.
- **Without `BOUNDARY_RESOLVER_CACHE_SHARED`, a deactivated tenant keeps
  resolving in other processes for up to `BOUNDARY_RESOLVER_CACHE_TTL`
  seconds** (60 by default). A queryset `.update()` invalidates nothing; call
  `TenantContext.invalidate_cache(tenant)` after one.
- **The admin bypass is a deliberate hole** for cross-tenant operations. Use
  `admin_bypass()` only from trusted code, and listen for
  `admin_bypass_activated` if you need an audit trail.
- **`all_tenants()` is the ORM layer's deliberate hole.** Entered for
  tenant-facing views it removes the ORM layer for every query they run.
  Enter it only for authorised staff on an admin URL prefix, and listen for
  `all_tenants_activated`. A custom manager that reimplements `get_queryset()`
  without checking `orm_filter_lifted()` keeps filtering inside the block,
  which fails closed.
- **A path-scoped model has no RLS unless its migration opts in.** By default
  (`make_tenant_path_mixin` without `CreateTenantPathPolicy`) direct SQL on its
  table sees every tenant's rows;
  `test_rls.py::TestPathScopedModelHasNoOwnRls` pins that default. The opt-in
  costs a hashed subquery per statement; see
  [Scope a model through a relation](../how-to/scope-models-through-a-relation.md#what-the-policy-costs).
