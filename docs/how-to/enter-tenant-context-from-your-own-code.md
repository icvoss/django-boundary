# Enter tenant context from your own code

Use this guide when code outside boundary decides which tenant is active:
your own request middleware, a package that selects a tenant from a
membership, a webhook handler, a script. It shows the one call that sets the
tenant and the PostgreSQL session variable correctly, whatever your
transaction settings and however many databases you run.

## The rule

Code outside boundary puts a tenant into context in one of two ways:

1. **As a resolver** under `boundary.middleware.TenantMiddleware`
   (see [Choose and order resolvers](choose-and-order-resolvers.md)). This is
   the preferred route for request code, because the middleware then owns
   the whole lifecycle and boundary's system checks can see it.
2. **With `TenantContext.using(tenant)`**, wrapped around the code that
   should run as that tenant.

Do not call `TenantContext.set()` and `clear()` from request code, and do not
import `boundary.conf` or the private `_ensure_atomic` to rebuild boundary's
transaction logic. `set()` and `clear()` stay public for tests and for code
that already holds a transaction on every relevant alias.

## In your own middleware

```python
from boundary.context import TenantContext


class MyTenantMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tenant = pick_tenant_for(request)  # your selection logic
        request.tenant = tenant
        if tenant is None:
            return self.get_response(request)
        with TenantContext.using(tenant):
            return self.get_response(request)
```

Place it where `TenantMiddleware` would go: after authentication and session
middleware if your selection reads `request.user` or the session.

`using()` does three things you would otherwise have to get right yourself:

- It opens `transaction.atomic()` on every alias the session variable is set
  on, unless a transaction is already open there. `set_config(..., true)` is
  transaction-local, so without that transaction the variable is gone after
  one statement.
- It sets the variable on `default`, on every alias in
  [`BOUNDARY_DATABASES`](../reference/settings.md#boundary_databases), and on
  the tenant's regional alias when `BOUNDARY_REGIONS` applies.
- On exit it clears the variable on those aliases and restores any tenant
  that was active before, on that tenant's own aliases.

## Why not skip the transaction when `ATOMIC_REQUESTS` is on

It is tempting to write "if `ATOMIC_REQUESTS` is on, Django already opens a
transaction, so do not open one". That is wrong, and it disables RLS for every
request:

```python
# Do not do this.
if not connection.settings_dict["ATOMIC_REQUESTS"]:
    with transaction.atomic():
        ...
token = TenantContext.set(tenant)
```

Django opens the `ATOMIC_REQUESTS` transaction around the **view**, after the
middleware chain has run. When the middleware calls `set()`, no transaction is
open, so the variable ends with that statement. The view then reads an empty
tenant variable: under `FORCE ROW LEVEL SECURITY` every tenant query returns
no rows; without it, RLS is silently off and only ORM filtering protects the
data. `TenantContext.using()` checks whether a transaction is actually open on
each connection, so the view's `ATOMIC_REQUESTS` block nests as a savepoint
inside it and the variable stays visible.

boundary's own test suite keeps a copy of this broken pattern and asserts that
it loses the variable, beside a test that `using()` keeps it with
`ATOMIC_REQUESTS` on and off (`tests/test_session_variable_entry_points.py`).

## With more than one database

If a database router sends tenant-scoped queries to a PostgreSQL alias other
than `default`, name it:

```python
BOUNDARY_DATABASES = ["default", "analytics"]
```

`using()`, `TenantMiddleware`, `tenant_scoped`, `boundary_run` and the Celery
task wrapper then open a transaction and set the variable on both. Regional
aliases from `BOUNDARY_REGIONS` are added automatically and do not need to be
listed. `boundary.E010` fails at startup if an alias in the list is not in
`DATABASES`.

The `using=` argument names the base alias for a single call, for example
when the tenant row itself was read from a non-default database:

```python
with TenantContext.using(tenant, using=tenant._state.db or "default"):
    ...
```

## Checking it works

In a PostgreSQL test, read the variable inside the view through the connection
the view's queries use:

```python
with connection.cursor() as cursor:
    cursor.execute("SELECT current_setting('app.current_tenant_id', true)")
    assert cursor.fetchone()[0] == str(tenant.pk)
```

Run that test with `ATOMIC_REQUESTS` both on and off, and with
`@pytest.mark.django_db(transaction=True)`: the default test wrapper keeps a
transaction open around the whole test, which hides exactly this bug.
