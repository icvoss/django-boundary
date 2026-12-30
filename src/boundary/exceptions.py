"""Boundary exception hierarchy.

All exceptions inherit from BoundaryError so consuming code can catch
the entire family with a single except clause.
"""


class BoundaryError(Exception):
    """Base exception for all boundary errors."""


class TenantNotSetError(BoundaryError):
    """No tenant is active in context and STRICT_MODE is True."""


class TenantResolutionError(BoundaryError):
    """A resolver raised an unexpected exception during resolution."""


class TenantInactiveError(BoundaryError):
    """The resolved tenant has is_active=False."""


class TenantNotFoundError(BoundaryError):
    """A Celery task header references a tenant UUID that no longer exists."""


class RegionNotConfiguredError(BoundaryError):
    """The active tenant's region is not present in BOUNDARY_REGIONS."""


class AdminBypassNotActiveError(BoundaryError):
    """admin_bypass() set the admin flag but a read-back found it not active.

    Raised instead of silently proceeding (issue #37). The transaction-local
    form of set_config() only has scope for the lifetime of the surrounding
    transaction; with no active transaction and BOUNDARY_WRAP_ATOMIC=False,
    the setting vanishes before the read-back statement runs, so a caller
    that assumed the bypass was active would silently keep operating under
    ordinary tenant isolation instead. That failure is not self-announcing:
    a maintenance script would see filtered or zero rows and either produce
    wrong output or raise TenantNotSetError somewhere downstream, with no
    indication the cause was a bypass that never took effect. Verifying the
    postcondition and raising here surfaces the misconfiguration at the
    point of entry instead.
    """


class RLSNotEnforcedError(BoundaryError):
    """assert_rls_enforced() found the connecting role or a tenant table is
    not actually enforcing Row Level Security (issue #55).

    Raised rather than returning a bool so a consumer who calls the
    assertion directly (outside the pytest fixture wrapper) cannot
    accidentally ignore a falsy return value. The message names which of
    the two conditions failed and the value observed, so the run stops
    loudly instead of the suite proceeding to pass every isolation test
    vacuously against a bypassing connection or an unprotected table
    (the same trap boundary.W003 and boundary.E006 diagnose at
    ``manage.py check`` time, but that check never runs under a plain
    ``pytest`` invocation).
    """


class AdoptionRefusedError(BoundaryError):
    """AdoptTenantApp refused to adopt a table, naming the table and the reason.

    A single exception class covers every refusal the operation makes
    (BR-RLS-012, BR-RLS-013, BR-RLS-014, BR-RLS-016), because each one has
    the same consequence for the caller: the migration stops, and nothing
    the operation had already altered in that call survives, since the
    operation runs inside the migration's own transaction and PostgreSQL's
    DDL is transactional.

    Refusing rather than skipping is deliberate. A silently skipped unique
    constraint stays globally unique, which is exactly the cross-tenant
    collapse adoption exists to prevent, and a silently skipped populated
    table would be stamped by whichever tenant happened to be current at
    migration time, which during `migrate` is normally no tenant at all.
    The message always names the table and states why, so the consumer can
    decide between excluding that model, splitting the operation, or
    supplying a backfill tenant.
    """


class PathPolicyRefusedError(BoundaryError):
    """CreateTenantPathPolicy refused a tenant path, naming the path and why (BR-RLS-023).

    Raised when the path is deeper than two relation hops (refused when the
    operation is constructed, so the migration module fails to load rather
    than emitting a policy of unbounded cost), names the tenant field with no
    hop at all, walks something other than a forward ForeignKey or
    OneToOneField, or ends anywhere but a foreign key to the configured
    tenant model's primary key. Every refusal happens before any DDL.
    """


class TransactionAbortedError(BoundaryError):
    """A block finished normally, but its transaction can no longer commit (BR-CTX-013).

    PostgreSQL aborts a whole transaction when one statement in it fails, and
    Django marks one for rollback when the write in ``save()`` fails. Code
    that catches the error without its own ``transaction.atomic()`` carries
    on, and the transaction is then rolled back without an error, so every
    write in the block is lost while the caller sees success. Boundary opens
    that transaction, often without the application having asked for one, so
    it raises this instead.

    The fix belongs where the error is caught: wrap the statement that may
    fail in ``transaction.atomic()``, which confines the failure to a
    savepoint.
    """
