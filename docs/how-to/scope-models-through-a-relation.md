# Scope a model to a tenant through a relation

## Goal

Make a model tenant-scoped when it does **not** carry its own tenant foreign key
but reaches the tenant through a relation, for example an `ExportLog` that
belongs to a `Destination` which belongs to a merchant. The model should
auto-filter by the active tenant just like a direct-FK model, without dropping
to a hand-written manager.

## Prerequisites

- django-boundary installed and configured with `BOUNDARY_TENANT_MODEL`.
- A model that already has the relation that leads to the tenant (the FK chain
  exists; only the tenant scoping is missing).

## When to use this

Use `make_tenant_path_mixin` when the tenant is reached by a lookup **path**
rather than a local column:

| Shape | Mixin |
| --- | --- |
| Model has its own `tenant`/`merchant` FK | `TenantMixin` / `make_tenant_mixin("merchant")` |
| Model reaches the tenant through a relation | `make_tenant_path_mixin("destination__merchant")` |

If you find yourself writing a bespoke `Manager` with a
`for_tenant`/`for_merchant` method that does `filter(rel__rel__merchant=...)`,
that is exactly the case this replaces.

## Steps

1. Build a mixin from the lookup path to the tenant and apply it:

   ```python
   from django.db import models
   from boundary.models import make_tenant_path_mixin

   ExportScopedMixin = make_tenant_path_mixin("destination__merchant")

   class ExportLog(ExportScopedMixin, TimeStampedModel):
       destination = models.ForeignKey(Destination, on_delete=models.CASCADE)
       # ExportLog.objects auto-filters on destination__merchant
   ```

   The path is just a Django ORM lookup string, so **multi-hop paths work the
   same way**:

   ```python
   make_tenant_path_mixin("export_log__destination__merchant")
   ```

2. Use the model exactly like any tenant-scoped model:

   ```python
   with TenantContext.using(merchant):
       ExportLog.objects.all()          # only this merchant's export logs
       ExportLog.objects.create(destination=dest)   # no tenant kwarg needed
   ```

   The mixin adds **no foreign key**: the model already has the relation the
   path traverses. There is no `tenant`/`merchant` column on the table, and
   nothing to populate on save.

## Verify it worked

```python
with TenantContext.using(merchant_a):
    ExportLog.objects.create(destination=dest_a)
with TenantContext.using(merchant_b):
    ExportLog.objects.create(destination=dest_b)

with TenantContext.using(merchant_a):
    assert ExportLog.objects.count() == 1      # auto-filtered

assert ExportLog.unscoped.count() == 2         # bypass still sees all
```

## How it differs from a direct-FK model

Path-scoped models have no local tenant column, which changes a few behaviours.
boundary handles all of this for you:

- **No auto-populate.** `save()` and `bulk_create()` do not try to set a tenant
  column (there is none); scoping comes entirely from the relation you set.
- **No cross-tenant `bulk_update` check.** There is no column to compare, so the
  validation that direct-FK models get is skipped.
- **`get_or_create` / `update_or_create` inject nothing.** They rely on the
  auto-filtered queryset to scope the lookup.
- **No RLS on this table by default.** A path-scoped model is protected by
  the ORM layer only unless you opt in (next section). Without the opt-in it
  is skipped by `boundary.E006` and by provisioning.

  > **Warning:** without the opt-in, direct SQL against this table (raw
  > queries, an unscoped report, a third-party tool connecting straight to
  > Postgres) returns **every tenant's rows**, not just the active one's.
  > PostgreSQL RLS is table-specific: the parent's policy (e.g.
  > `Destination`'s policy on its `merchant_id`) constrains scans of the
  > **parent** table, so an ORM query that joins through the path is
  > constrained too, but it does **not** constrain anything that queries
  > this child table directly.

## Opt in to database-level isolation with `CreateTenantPathPolicy`

When a path-scoped table must be isolated against raw SQL, `unscoped`, a
reporting connection or a third-party tool, add RLS to it in a migration:

```python
from boundary.migrations_ops import CreateTenantPathPolicy, EnableRLS

class Migration(migrations.Migration):
    dependencies = [("exports", "0004_exportlog")]

    operations = [
        EnableRLS("ExportLog"),
        CreateTenantPathPolicy("ExportLog", "destination__merchant"),
    ]
```

Write the same lookup path the mixin declares: a migration's historical
model does not carry `boundary_tenant_path`, so the path is serialised into
the migration rather than read from the model.

`CreateTenantPathPolicy` creates the same two policies a column-bearing table
gets, `boundary_tenant_isolation` and `boundary_admin_bypass`, so
`admin_bypass()`, `boundary.E006`, `boundary.W009` and `EnableRLS`'s reverse
all treat the table like any other tenant table. The isolation predicate walks
the path one foreign key at a time:

```sql
-- ExportLog, "destination__merchant"
"destination_id" IN (
    SELECT boundary_hop_1."id" FROM "exports_destination" AS boundary_hop_1
    WHERE boundary_hop_1."merchant_id" = boundary_current_tenant_id()
)
```

The predicate is used for both `USING` and `WITH CHECK`, so with tenant A
active:

- a `SELECT` on the child table returns only rows whose parent belongs to A;
- an `INSERT` of a child pointing at tenant B's parent is refused with
  `new row violates row-level security policy`;
- an `UPDATE` that moves a child under tenant B's parent is refused the same
  way.

What it accepts:

| Path | Result |
| --- | --- |
| One hop, `destination__merchant` | Supported |
| Two hops, `export_log__destination__merchant` | Supported, one nested subquery per hop |
| Three or more hops | Refused with `PathPolicyRefusedError` when the migration is loaded |
| No hop, `merchant` | Refused: use `CreateTenantPolicy(tenant_column="merchant_id")` |
| A hop that is not a forward `ForeignKey` or `OneToOneField` | Refused before any DDL |
| A last segment that is not a foreign key to `BOUNDARY_TENANT_MODEL`'s primary key | Refused before any DDL |

It is reversible (both policies are dropped), and like the other RLS
operations it honours your database router and is a logged no-op on a
non-PostgreSQL database, so the same migration runs on a SQLite development
database.

Once a path-scoped table carries the policy, `boundary.E006` holds it to the
same standard as any tenant table: RLS must be enabled **and** forced, so
forgetting `EnableRLS` is reported at startup.

### What the policy costs

PostgreSQL adds the predicate to every statement on the child table, OR'd
with the admin bypass policy. Measured on PostgreSQL 16 as a non-superuser
role, a `SELECT count(*)` on a 200,000-row child table under one tenant plans
like this:

```text
Aggregate
  ->  Seq Scan on exports_exportlog
        Filter: ((hashed SubPlan 1) OR (current_setting('app.boundary_admin', true) = 'true'))
        SubPlan 1
          ->  Bitmap Heap Scan on exports_destination boundary_hop_1
                Recheck Cond: (merchant_id = boundary_current_tenant_id())
                ->  Bitmap Index Scan on exports_destination_merchant_id_idx
```

Read it like this:

- **The subquery runs once per statement, not once per row**, when
  PostgreSQL can hash it ("hashed SubPlan"). It selects the active tenant's
  parent ids through the parent's own tenant index, and each child row is
  then checked against that hash. The parent's tenant column must be
  indexed; `make_tenant_mixin()` indexes it by default.
- **The hash has to fit in `work_mem`.** PostgreSQL hashes the subquery only
  when it estimates the result fits. A tenant that owns very many parent
  rows can tip the planner into a plain SubPlan, which reruns the subquery
  for every child row: that is the cost cliff. Check with `EXPLAIN` on your
  largest tenant.
- **The policy is a filter, not an index condition.** Because it is OR'd
  with the admin bypass policy, PostgreSQL cannot turn it into an index scan
  on the child's foreign key. Queries stay fast when your own `WHERE` clause
  narrows the rows first; an unqualified scan of the child reads the whole
  table. The same is true of a column-bearing table's policy.
- **Two hops is two hashed subqueries**, each built once per statement. Every
  hop adds a parent table whose tenant set has to be materialised, which is
  why paths deeper than two are refused.
- **Writes pay it too.** `WITH CHECK` evaluates the predicate for every
  inserted or updated row, so a bulk insert into the child runs the parent
  lookup as part of each statement.
- **The ORM layer does not get cheaper.** `TenantManager` still filters on the
  path with a join; the policy adds the database check on top.

### When to denormalise instead

Prefer a local tenant column (`make_tenant_mixin("merchant")` on the child,
plus `CreateTenantPolicy`) when any of these hold:

- the path would be three or more hops (refused here anyway);
- one tenant owns enough parent rows that `EXPLAIN` stops showing a hashed
  SubPlan, or you cannot afford to check that as tenants grow;
- the child table is write-heavy or bulk-loaded;
- you need a per-tenant unique constraint on the child, which needs a column
  to lead with (`tenant_unique()`).

A local column is one more value to keep consistent with the parent, which is
the price of the cheaper predicate; `validate_cross_tenant_fks()` checks it on
`full_clean()`. Keep the path policy for read-mostly children of modest size
whose parents already carry the tenant, where adding a column would mean a
data migration you would rather not run.

## Introspection

```python
from boundary.models import (
    is_tenant_model, has_tenant_column, get_tenant_lookup, get_tenant_fk_field,
)

is_tenant_model(ExportLog)      # True
has_tenant_column(ExportLog)    # False: no local column
get_tenant_lookup(ExportLog)    # "destination__merchant"
get_tenant_fk_field(ExportLog)  # None: there is no column
```

## Related

- [Set up a tenant model](set-up-a-tenant-model.md)
- [Add RLS policies with migrations](add-rls-policies-with-migrations.md)
- [Customise the terminology](customise-terminology.md)
