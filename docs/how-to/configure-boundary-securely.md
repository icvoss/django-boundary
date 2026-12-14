# Configure boundary securely for production

## Goal

Run django-boundary in production with both isolation layers actually
enforcing: the ORM layer refusing to run a tenant query with no tenant, and
PostgreSQL Row Level Security (RLS) rejecting other tenants' rows for every
statement the application issues, raw SQL included. Each step below names the
check or test that tells you it took.

This is the checklist version. [Isolation layers](../explanation/isolation-layers.md)
explains why each layer exists, and the [threat model](../explanation/threat-model.md)
lists every control with the test that falsifies it.

## Prerequisites

- PostgreSQL 14, 15 or 16. SQLite is supported for development, but it has no
  RLS layer at all.
- boundary installed, `BOUNDARY_TENANT_MODEL` set, and `TenantMiddleware` in
  `MIDDLEWARE` (see the [tutorial](../tutorial/first-multi-tenant-app.md)).
- Access to create database roles, or a managed-database console that can.

## Steps

### 1. Connect as a non-superuser role without `BYPASSRLS`

PostgreSQL exempts a superuser, and any role with `BYPASSRLS`, from every
policy, even on a table with `FORCE ROW LEVEL SECURITY`. An application that
connects as one has no database layer, whatever the migrations say.

```sql
CREATE ROLE myproject_app LOGIN PASSWORD '...' NOSUPERUSER NOBYPASSRLS;
GRANT CONNECT ON DATABASE myproject TO myproject_app;
GRANT USAGE, CREATE ON SCHEMA public TO myproject_app;
```

`CREATE` on the schema is needed only by a role that runs migrations; see
[Grants for the role that migrates](add-rls-policies-with-migrations.md#grants-for-the-role-that-migrates).
If you split roles, the runtime role needs `SELECT, INSERT, UPDATE, DELETE`
on the application tables and nothing more, and neither role may be a
superuser or `BYPASSRLS`.

**Check:** `boundary.W003` warns at startup when the connecting role is a
superuser or `BYPASSRLS`. Do not silence it in production.

### 2. Enable and force RLS on every tenant table

In the migration that creates each tenant-scoped model:

```python
from boundary.migrations_ops import CreateTenantPolicy, EnableRLS

operations = [
    migrations.CreateModel(name="Booking", ...),
    EnableRLS("Booking"),          # ENABLE and FORCE ROW LEVEL SECURITY
    CreateTenantPolicy("Booking"),
]
```

`EnableRLS` sets `FORCE ROW LEVEL SECURITY` as well as `ENABLE`. Without
`FORCE`, the table's owner is exempt from its own policies, and a role that
both migrates and serves traffic owns its tables.

For a model scoped through a relation (`make_tenant_path_mixin`), RLS is
opt-in with `CreateTenantPathPolicy`; read
[Scope a model through a relation](scope-models-through-a-relation.md#opt-in-to-database-level-isolation-with-createtenantpathpolicy)
for the cost first. For a third-party app, see
[Adopt a third-party app](adopt-a-third-party-app.md).

**Check:** `boundary.E006` is an Error for any tenant table whose RLS is not
both enabled and forced (and for a path-scoped table that carries a path
policy without them). `boundary.E007` covers adopted tables.

### 3. Keep strict mode and the session variable on

```python
# settings.py (these are the defaults; write them down anyway)
BOUNDARY_STRICT_MODE = True
BOUNDARY_SET_DB_SESSION_VAR = True
```

`BOUNDARY_STRICT_MODE` makes a tenant query with no active tenant raise
`TenantNotSetError` instead of returning every tenant's rows.
`BOUNDARY_SET_DB_SESSION_VAR` is what writes the tenant into the PostgreSQL
session variable the RLS policies read; switching it off switches RLS off in
effect.

**Check:** `boundary.E008` refuses to start with `DEBUG = False` and either
setting off. `boundary.W009` warns when the session variable is off while a
table has RLS enforced.

### 4. Share resolver-cache invalidation across processes

The tenant resolver caches lookups per process for
`BOUNDARY_RESOLVER_CACHE_TTL` seconds (60 by default). In a multi-worker
deployment, a tenant you deactivate keeps resolving in every other worker
until its entry expires. Point boundary at a shared cache so a deactivation
takes effect on the next request everywhere:

```python
CACHES = {
    "default": {...},
    "boundary": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": "redis://..."},
}
BOUNDARY_RESOLVER_CACHE_SHARED = "boundary"
```

Do not point it at `LocMemCache`, which is itself per process. If the shared
cache cannot be read, the resolver fails closed and queries the database.
After a queryset `.update()` to a tenant, which fires no signal, call
`TenantContext.invalidate_cache(tenant)`.

**Check:** `boundary.E011` fails at startup if the alias is not in `CACHES`.

### 5. Leave transaction wrapping to boundary, with or without `ATOMIC_REQUESTS`

The session variable is transaction-local, so it only exists inside a
transaction. `TenantMiddleware` opens one around the whole request when none
is open (`BOUNDARY_WRAP_ATOMIC = True`, the default), and that holds whether
`ATOMIC_REQUESTS` is on or off: Django opens the `ATOMIC_REQUESTS`
transaction around the view, after middleware has run, so it nests inside
boundary's rather than replacing it.

- Leave `BOUNDARY_WRAP_ATOMIC` at `True`. Set it to `False` only if you open
  the transaction yourself before the tenant is set, on every entry point.
- Code outside boundary that puts a tenant into context (your own
  middleware, a management command, a task runner) must use
  `TenantContext.using(tenant)`, never a copy of a "skip the transaction when
  `ATOMIC_REQUESTS` is on" check, which loses the variable. See
  [Enter tenant context from your own code](enter-tenant-context-from-your-own-code.md).
- With more than one PostgreSQL alias carrying tenant tables, list them all
  in `BOUNDARY_DATABASES` so the variable is set on each.

### 6. Constrain resolvers to what the request can prove

- With `SubdomainResolver`, set `BOUNDARY_SUBDOMAIN_PARENT_DOMAIN` so a
  foreign host cannot name a tenant (`boundary.W008` warns when it is unset).
- `HeaderResolver` and `JWTClaimResolver` let the client choose the tenant.
  Put a resolver that checks membership first, or verify the claim in
  authentication middleware (`boundary.W006` warns). Resolving a tenant is
  not authorising the caller for it.

### 7. Treat the escape hatches as privileged

`unscoped`, `admin_bypass()` and `all_tenants()` each remove a layer on
purpose. Keep them out of tenant-facing code, and connect receivers to
`boundary.signals.admin_bypass_activated` and
`boundary.signals.all_tenants_activated` if you need an audit trail. A
cross-tenant staff admin enters both only for active staff on the admin URL
prefix; see
[Cross-tenant admin operations](cross-tenant-admin-operations.md#7-give-platform-staff-a-cross-tenant-django-admin).

## Verify it worked

1. Run `python manage.py check --deploy` against the production settings and
   database. Expect no `boundary.E006`, `E007`, `E008`, `E011` and no
   `boundary.W003`, `W006`, `W008` or `W009`.
2. Prove RLS is enforcing for your role, not just configured, in your test
   suite:

   ```python
   # conftest.py
   import pytest
   from boundary.testing import provision_rls_test_role, rls_enforced

   @pytest.fixture(scope="session", autouse=True)
   def _rls_is_enforced(django_db_setup, django_db_blocker):
       with django_db_blocker.unblock():
           params = provision_rls_test_role(
               bootstrap_connection_params={
                   "host": "localhost", "port": 5432, "dbname": "myproject_test",
                   "user": "postgres", "password": "postgres",
               },
           )
           if params:  # empty on a non-PostgreSQL backend
               rls_enforced(params)
   ```

   `rls_enforced()` stops the run if the role is a superuser or `BYPASSRLS`,
   or if no tenant table has RLS enabled and forced, so an isolation test
   suite cannot pass vacuously.
3. As the application role, with tenant A's id in the session variable, a
   raw `SELECT count(*)` on a tenant table returns only A's rows, and with the
   variable empty it returns none:

   ```sql
   BEGIN;
   SELECT set_config('app.current_tenant_id', '<tenant A id>', true);
   SELECT count(*) FROM bookings_booking;   -- A's rows only
   SELECT set_config('app.current_tenant_id', '', true);
   SELECT count(*) FROM bookings_booking;   -- 0
   ROLLBACK;
   ```

## Related

- [Add RLS policies with migrations](add-rls-policies-with-migrations.md)
- [Settings reference](../reference/settings.md)
- [Threat model](../explanation/threat-model.md)
- [Write tenant-safe tests](write-tenant-safe-tests.md)
