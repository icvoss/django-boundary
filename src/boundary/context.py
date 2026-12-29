"""Tenant context propagation via contextvars + PostgreSQL session variable.

TenantContext is the core of boundary. All other layers read from it.
It propagates correctly across sync views, async views, middleware,
Celery tasks, and management commands.
"""

import functools
import inspect
import logging
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar, Token
from typing import Any

from django.db import connections

from boundary.conf import boundary_settings
from boundary.exceptions import AdminBypassNotActiveError, TenantNotSetError, TransactionAbortedError

logger = logging.getLogger("boundary.context")

_current_tenant: ContextVar[Any | None] = ContextVar("boundary_current_tenant", default=None)

# Tracks, per (contextvars-scoped) call stack, whether the current task already
# holds an active admin_bypass() on a given alias. Read on entry to decide
# whether a nested admin_bypass() call owns clearing the flag on exit, or is
# merely re-affirming a bypass an outer call already owns (BR-CTX-010).
# Defaults to None, not {}, because a ContextVar default is shared across
# every context that never called .set(): a mutable default would let one
# task's writes leak into another's read of the "unset" state.
_admin_bypass_depth: ContextVar[dict[str, int] | None] = ContextVar("boundary_admin_bypass_depth", default=None)

# Whether TenantManager's Python-side tenant filter (and its STRICT_MODE
# raise) is lifted for the current block (BR-CTX-012, issue #95). Set only by
# all_tenants(), always through a token that all_tenants() resets on exit, so
# the lift is scoped to the block that asked for it and cannot outlive it in
# this task, thread or request. A bool default is immutable, so the shared
# default cannot leak between contexts the way a mutable one could.
_orm_filter_lifted: ContextVar[bool] = ContextVar("boundary_orm_filter_lifted", default=False)


def _regional_alias(tenant: Any) -> str | None:
    """Return the regional DB alias a tenant routes to, or None (BR-CTX-009).

    Mirrors :class:`boundary.routing.RegionalRouter._route`: when
    ``BOUNDARY_REGIONS`` is configured and the tenant's region field names a
    configured region, tenant-scoped queries route to that regional alias.
    Returns ``None`` when no regional routing applies (regions unconfigured,
    the tenant has no region, or its region is not in ``BOUNDARY_REGIONS``),
    and never returns ``"default"`` (the caller always covers default).

    Computed from settings here rather than importing ``routing`` so
    ``context`` stays free of the ``context -> routing -> context`` import
    cycle.
    """
    if tenant is None:
        return None
    regions = boundary_settings.REGIONS
    if not regions:
        return None
    region = getattr(tenant, boundary_settings.REGION_FIELD, None)
    if not region or region not in regions or region == "default":
        return None
    return region


def _target_aliases(tenant: Any) -> list[str]:
    """DB aliases the tenant session variable must be set on for a tenant.

    Starts from ``BOUNDARY_DATABASES`` (default ``["default"]``): every alias
    the project declares as carrying tenant-scoped tables (BR-CTX-011).
    Adds the tenant's regional alias when regional routing sends its
    tenant-scoped queries to a separate connection: without this, RLS on the
    regional database sees an empty tenant variable and a tenant-scoped write
    is unscoped or fails (BR-CTX-009, issue #7).
    """
    aliases = list(boundary_settings.DATABASES)
    regional = _regional_alias(tenant)
    if regional is not None and regional not in aliases:
        aliases.append(regional)
    return aliases


def _is_postgresql(using: str = "default") -> bool:
    """Whether the named alias speaks PostgreSQL (BR-ENV-002 gate).

    The context layer's only database writes are ``set_config()`` calls
    (BR-CTX-002), and ``set_config`` is a PostgreSQL function that no other
    backend has. BR-ENV-002 makes SQLite a supported backend for the context
    layer and requires the missing RLS layer to be quiet there: no error, no
    warning and no exception. Every caller therefore asks this first and
    returns without issuing SQL when it answers ``False``, rather than
    letting SQLite raise ``OperationalError: no such function: set_config``
    on the first request that resolves a tenant (icvoss/django-boundary#85).

    Asked per alias, never once per process, because the aliases in one
    project need not share a vendor: a deployment may hold a PostgreSQL
    ``default`` carrying the RLS layer beside a SQLite reporting alias
    carrying none (BR-ENV-005), and the session variable must keep being
    written on the former while being skipped on the latter.

    An alias that is not configured in ``DATABASES`` answers ``False``,
    matching :func:`_ensure_atomic`'s tolerance of the same case: a regional
    alias named in ``BOUNDARY_REGIONS`` but absent from ``DATABASES`` has no
    connection to write a session variable on, so there is nothing to do
    rather than something to fail. That case logs one DEBUG line naming the
    alias, so the two ways of reaching ``False`` stay distinguishable when
    tracing why a session variable was never written.
    """
    from django.utils.connection import ConnectionDoesNotExist

    try:
        return connections[using].vendor == "postgresql"
    except ConnectionDoesNotExist:
        # DEBUG, not a warning: an alias named in BOUNDARY_REGIONS but absent
        # from DATABASES is a supported configuration (see the docstring
        # above), so this is narration for someone tracing why a session
        # variable was never written, not a fault to report. Naming the alias
        # is the whole point: without it the quiet return is indistinguishable
        # from a non-PostgreSQL alias, and the two have different remedies.
        logger.debug(
            "Alias %r is not configured in DATABASES; treating it as non-PostgreSQL "
            "and writing no tenant session variable on it.",
            using,
            extra={"using": using},
        )
        return False


#: libpq's ``PQTRANS_INERROR``. psycopg 3 and psycopg2 both expose the
#: transaction status as an integer with this value, so neither is imported.
_TRANSACTION_IN_ERROR = 3


def _is_transaction_aborted(connection) -> bool:
    """Whether PostgreSQL will turn this connection's COMMIT into a ROLLBACK.

    Read from the driver's local state, so it costs no round trip.
    """
    if connection.vendor != "postgresql" or connection.connection is None:
        return False
    return connection.connection.info.transaction_status == _TRANSACTION_IN_ERROR


@contextmanager
def _checked_atomic(using: str):
    """``transaction.atomic()`` that refuses to lose writes silently (BR-CTX-013).

    An error caught without a savepoint can doom the transaction in two ways,
    and in both ``atomic()`` then rolls back without raising: PostgreSQL
    aborts it when a statement fails, and Django marks it for rollback, on
    every backend, when the write in ``save()`` fails. Django keeps that
    exception in ``rollback_exc`` and never clears it, so it is compared with
    the value on entry. A plain ``set_rollback(True)`` records no exception
    and stays a silent rollback, because the caller asked for one.

    The check runs only when the body finished normally, so an escaping
    exception is never replaced.
    """
    from django.db import transaction

    connection = connections[using]
    previous_exc = connection.rollback_exc
    with transaction.atomic(using=using):
        yield
        cause = connection.rollback_exc if connection.rollback_exc is not previous_exc else None
        if _is_transaction_aborted(connection) or (connection.needs_rollback and cause is not None):
            raise TransactionAbortedError(
                f"An error during a database operation on alias {using!r} was caught without a "
                "savepoint, so the surrounding transaction cannot be committed and its writes "
                "are rolled back. Wrap the operation that may fail in transaction.atomic() and "
                "catch the error outside that block."
            ) from cause


def _ensure_atomic(using: str = "default"):
    """Return a context manager that guarantees an active transaction.

    ``set_config(..., true)`` is transaction-local (BR-CTX-002): it has no
    effect once the surrounding transaction commits, and none at all if there
    is no surrounding transaction. Inside a request, ``TenantMiddleware``
    already wraps the call in ``transaction.atomic()``. Outside a request
    (management commands, Celery tasks, ad hoc scripts) Django's default
    ``AUTOCOMMIT = True`` means every statement is its own implicit
    transaction, so the session variable set by ``TenantContext`` is gone
    before the next query runs and RLS silently sees no tenant (#6).

    This opens ``transaction.atomic(using=using)`` only when there is no
    ambient transaction already, so nested use inside a request or an
    existing ``atomic()`` block is a no-op (avoids an unnecessary savepoint).
    A transaction opened here raises ``TransactionAbortedError`` rather than
    let an aborted transaction pass for a commit (BR-CTX-013).
    Gated by ``BOUNDARY_WRAP_ATOMIC`` (default ``True``) so integrators who
    manage transactions explicitly can opt out, matching the setting
    ``TenantMiddleware`` already honours.
    """
    from django.utils.connection import ConnectionDoesNotExist

    try:
        connection = connections[using]
    except ConnectionDoesNotExist:
        # Connection does not exist (e.g. a regional alias that is configured
        # in BOUNDARY_REGIONS but not in DATABASES, typically in tests that
        # only want to verify routing logic). Treat as safe no-op: tests that
        # mock _set_db_session/_clear_db_session don't require actual atomicity.
        # Debug, not warning (issue #56): the contract classifies this branch
        # as deliberate tolerance, not a correctness risk.
        logger.debug(
            "No connection configured for alias; skipping atomic wrap",
            extra={"using": using},
        )
        return nullcontext()
    if not boundary_settings.WRAP_ATOMIC:
        if not connection.in_atomic_block:
            logger.warning(
                "TenantContext.using() entered outside an active transaction with "
                "BOUNDARY_WRAP_ATOMIC=False. The tenant session variable will not "
                "survive past the next statement and RLS will see no tenant. Wrap "
                "this call in transaction.atomic(using=%r) explicitly.",
                using,
            )
        return nullcontext()
    if connection.in_atomic_block:
        return nullcontext()
    return _checked_atomic(using)


class TenantContext:
    """Static/classmethod API for tenant context management."""

    @staticmethod
    def set(tenant, *, using: str = "default") -> Token[Any | None]:
        """Set the active tenant. Returns a token for clear().

        Also sets the PostgreSQL session variable via set_config(), on the
        ``default`` connection AND on the tenant's regional connection when
        regional routing is active (BR-CTX-009): the regional DB is where the
        tenant's RLS-scoped queries actually run, so the variable must be set
        there too or RLS sees no tenant.

        ``using`` names the base connection (default ``"default"``); the
        regional alias is added automatically. Per BR-CTX-008, if any DB call
        fails, the ContextVar is rolled back.
        """
        token = _current_tenant.set(tenant)
        try:
            if tenant is not None:
                for alias in TenantContext._aliases_for(tenant, using):
                    TenantContext._set_db_session(str(tenant.pk), using=alias)
        except Exception:
            _current_tenant.reset(token)
            raise
        logger.debug(
            "Tenant context set",
            extra={"tenant_id": str(tenant.pk) if tenant else None},
        )
        return token

    @staticmethod
    def _aliases_for(tenant, using: str) -> list[str]:
        """The DB aliases to set/clear the session var on for ``tenant``.

        ``using`` (the caller's base alias, normally ``"default"``) plus the
        tenant's regional alias when regional routing applies (BR-CTX-009).
        De-duplicated, ``using`` first.
        """
        aliases = [using]
        for alias in _target_aliases(tenant):
            if alias != using and alias not in aliases:
                aliases.append(alias)
        return aliases

    @staticmethod
    def get() -> Any | None:
        """Return the active tenant, or None if no tenant is set."""
        return _current_tenant.get()

    @staticmethod
    def clear(token: Token[Any | None], *, using: str = "default") -> None:
        """Restore the previous context using the token from set().

        Restores BOTH the ContextVar and the DB session variable (issue #13).
        Resetting the token only rewinds the ContextVar to whichever tenant
        was active before the corresponding set() call; without also
        re-applying that tenant's pk to the session variable, a nested
        set(a), set(b), clear(token_b) left the ContextVar correctly back on
        tenant A while current_setting() still read the empty string cleared
        for tenant B, so RLS saw no tenant even though TenantContext.get()
        reported one. Mirrors the restore already done in using()'s finally
        block: clear the DB session variable on the removed tenant's aliases
        (default and its regional alias, BR-CTX-009), then, if a previous
        tenant is now active, re-set the variable to that tenant's pk on ITS
        own alias set, which may be a different regional connection.
        """
        # Read the tenant that is about to be cleared BEFORE resetting, so its
        # regional alias can be cleared too.
        active = _current_tenant.get()
        _current_tenant.reset(token)
        previous = _current_tenant.get()

        aliases = TenantContext._aliases_for(active, using)
        for alias in aliases:
            try:
                TenantContext._clear_db_session(using=alias)
            except Exception:
                # Best-effort DB cleanup; ContextVar is already restored
                logger.warning("Failed to clear DB session variable on %r", alias, exc_info=True)

        if previous is not None:
            for alias in TenantContext._aliases_for(previous, using):
                try:
                    TenantContext._set_db_session(str(previous.pk), using=alias)
                except Exception:
                    # Best-effort DB cleanup; ContextVar is already restored
                    logger.warning("Failed to restore DB session variable on %r", alias, exc_info=True)

        logger.debug("Tenant context cleared")

    @classmethod
    def require(cls) -> Any:
        """Return the active tenant, or raise TenantNotSetError."""
        tenant = cls.get()
        if tenant is None:
            label = boundary_settings.TENANT_LABEL
            raise TenantNotSetError(
                f"No {label} is active in context. Set a {label} via TenantContext.using() or TenantMiddleware."
            )
        return tenant

    @classmethod
    @contextmanager
    def using(cls, tenant, *, using: str = "default"):
        """Context manager for temporary tenant scope.

        **This is the supported way for code outside boundary to put a tenant
        into context** (BR-CTX-011), including another package's own request
        middleware. It is what ``TenantMiddleware`` itself runs. It opens an
        atomic block on every alias the session variable is set on
        (``using``, every alias in ``BOUNDARY_DATABASES`` and the tenant's
        regional alias) before setting it, so the variable survives under
        autocommit and under ``ATOMIC_REQUESTS``: Django opens the
        ``ATOMIC_REQUESTS`` transaction around the view, after middleware has
        run, so a middleware that skips its own transaction because
        ``ATOMIC_REQUESTS`` is on loses the variable. Do not copy that logic;
        wrap ``get_response(request)`` in this context manager instead::

            def __call__(self, request):
                tenant = pick_tenant(request)
                if tenant is None:
                    return self.get_response(request)
                with TenantContext.using(tenant):
                    return self.get_response(request)

        ``tenant=None`` is accepted and means "no tenant" for the body: the
        ContextVar reads ``None`` and no session variable is set.

        On exit, explicitly restores both the ContextVar AND the DB session
        variable. Does NOT rely on savepoint rollback (BR-CTX-007).

        Guarantees the DB session variable actually takes effect even when
        called outside an ambient transaction (management commands, Celery
        tasks, ad hoc scripts running under Django's default autocommit).
        Without an active transaction, ``set_config(..., true)`` (BR-CTX-002)
        is scoped to a one-statement implicit transaction and vanishes before
        the next query runs, so tenant-scoped writes hit RLS with an empty
        tenant var. ``using()`` opens ``transaction.atomic()`` for its own
        body in that case (see ``_ensure_atomic``, gated by
        ``BOUNDARY_WRAP_ATOMIC``), so the body always runs under the tenant
        it just set (#6).

        Usage::

            with TenantContext.using(club):
                Booking.objects.all()  # filtered to club
        """
        previous = cls.get()
        # Open an atomic block on EVERY alias the tenant's session var will be
        # set on (default + regional), so set_config(..., true) survives on the
        # regional connection too under autocommit (BR-CTX-002, BR-CTX-009).
        aliases = cls._aliases_for(tenant, using)
        with ExitStack() as stack:
            for alias in aliases:
                stack.enter_context(_ensure_atomic(alias))
            token = cls.set(tenant, using=using)
            try:
                yield tenant
            finally:
                _current_tenant.reset(token)
                # Explicitly restore the DB session variable (BR-CTX-007). First
                # clear every alias this scope set (default + this tenant's
                # regional alias), so no connection is left carrying this
                # tenant. Then, if there was a previous tenant, re-apply it on
                # ITS own alias set (which may include a different regional
                # connection).
                for alias in aliases:
                    try:
                        cls._clear_db_session(using=alias)
                    except Exception:
                        logger.warning("Failed to clear DB session variable on %r", alias, exc_info=True)
                if previous is not None:
                    for alias in cls._aliases_for(previous, using):
                        try:
                            cls._set_db_session(str(previous.pk), using=alias)
                        except Exception:
                            logger.warning("Failed to restore DB session variable on %r", alias, exc_info=True)

    @staticmethod
    def _set_db_session(tenant_id: str, using: str = "default") -> None:
        """Set the PostgreSQL session variable via parameterised set_config().

        Uses SELECT set_config(%s, %s, true): the third argument scopes
        the setting to the current transaction (BR-CTX-002).

        Gated by ``BOUNDARY_SET_DB_SESSION_VAR`` (default ``True``, issue
        #53): a deployment that uses boundary for ORM-layer scoping only,
        with no RLS policies enabled, pays a round trip per context entry
        and exit for a session variable nothing reads. Setting it to
        ``False`` returns before issuing any SQL. ``BOUNDARY_DB_SESSION_VAR``
        itself stays a pure name so ``migrations_ops.py``, which reads the
        same name for RLS policy definitions, is unaffected by this opt-out.

        Also gated on the alias's vendor (BR-ENV-002,
        icvoss/django-boundary#85): ``set_config`` is a PostgreSQL function,
        so on any other backend this returns before issuing SQL, on the same
        quiet terms as the settings opt-out above. The absence is by design
        on that backend rather than a misconfiguration, so it earns no
        warning; the ORM filtering layer BR-ENV-002 promises on SQLite runs
        unchanged above it. The gate reads *using*, not a process-wide
        vendor, so a PostgreSQL ``default`` keeps its session variable when a
        second alias does not speak PostgreSQL.
        """
        if not boundary_settings.SET_DB_SESSION_VAR:
            return
        if not _is_postgresql(using):
            return
        connection = connections[using]
        if connection.connection is not None:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config(%s, %s, true)",
                    [boundary_settings.DB_SESSION_VAR, tenant_id],
                )
        else:
            # RLS risk (issue #56): the ContextVar is set, but the DB session
            # variable is not, because the connection was never opened. If
            # this connection is later opened without going through this call
            # again, RLS on it sees no tenant.
            logger.warning(
                "Skipped setting DB session variable: connection not open",
                extra={"using": using, "tenant_id": tenant_id},
            )

    @staticmethod
    def _clear_db_session(using: str = "default") -> None:
        """Reset the PostgreSQL session variable to empty string.

        Gated by ``BOUNDARY_SET_DB_SESSION_VAR`` (default ``True``, issue
        #53) and by the alias's vendor (BR-ENV-002, BR-CTX-002,
        icvoss/django-boundary#85); see ``_set_db_session`` for the rationale
        behind both. The vendor gate must mirror the set side exactly: a
        clear that raised on a backend where the matching set was skipped
        would surface the missing RLS layer as an exception on every context
        exit, which is precisely what BR-ENV-002 forbids.
        """
        if not boundary_settings.SET_DB_SESSION_VAR:
            return
        if not _is_postgresql(using):
            return
        connection = connections[using]
        if connection.connection is not None:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config(%s, '', true)",
                    [boundary_settings.DB_SESSION_VAR],
                )
        else:
            # RLS risk (issue #56): see the matching branch in
            # _set_db_session. The ContextVar is cleared, but there is no
            # open connection to clear the DB session variable on.
            logger.warning(
                "Skipped clearing DB session variable: connection not open",
                extra={"using": using},
            )

    @staticmethod
    def invalidate_cache(tenant) -> None:
        """Remove cache entries for the given tenant from the resolver LRU.

        Evicts this process's entries now. With
        ``BOUNDARY_RESOLVER_CACHE_SHARED`` set, also tells every other process,
        once the surrounding transaction commits. Call it after a queryset
        ``.update()`` to a tenant, which fires no ``post_save`` signal.
        """
        from boundary.resolvers import _cache_invalidate

        _cache_invalidate(tenant)


def orm_filter_lifted() -> bool:
    """Return True while an :func:`all_tenants` block is active (BR-CTX-012).

    ``TenantManager.get_queryset()`` reads this first and, when it answers
    ``True``, returns the unfiltered queryset without consulting the active
    tenant or ``BOUNDARY_STRICT_MODE``. A manager that reimplements
    ``get_queryset()`` instead of calling ``super().get_queryset()`` (for
    example to keep a queryset class of its own, issue #29) must ask the same
    question to honour the block::

        from boundary.context import TenantContext, orm_filter_lifted

        class ArchiveManager(models.Manager):
            def get_queryset(self):
                qs = ArchiveQuerySet(self.model, using=self._db)
                if orm_filter_lifted():
                    return qs
                return qs.filter(merchant=TenantContext.require())

    Reads a ContextVar only: no database access, safe to call anywhere.
    """
    return _orm_filter_lifted.get()


@contextmanager
def all_tenants():
    """Lift ``TenantManager``'s tenant filter for the block (BR-CTX-012, issue #95).

    Inside the block, ``Model.objects`` (and therefore ``_default_manager``,
    which Django's admin, model forms, formsets and list filters read
    directly) returns every tenant's rows: with no tenant active it does not
    raise ``TenantNotSetError`` under ``BOUNDARY_STRICT_MODE`` and does not
    fire ``strict_mode_violation``; with a tenant active it does not narrow to
    that tenant. On exit both the filter and the strict-mode raise are back.

    **The ORM layer only.** This lifts nothing at the database. On a table
    carrying boundary's RLS policies, a connecting role without ``BYPASSRLS``
    still sees only what ``boundary_tenant_isolation`` admits, which with no
    tenant is nothing. A cross-tenant staff console therefore enters both::

        from boundary.context import admin_bypass, all_tenants

        with admin_bypass(), all_tenants():
            ...  # Model.objects sees every tenant's rows, and RLS admits them

    ``admin_bypass(orm=True)`` is the same pair in one call.

    **Writes are unaffected.** Auto-populating the tenant on ``save()``,
    ``bulk_create()``'s stamping, ``bulk_update()``'s ownership check and the
    ``get_or_create()``/``update_or_create()`` injection all still read the
    active tenant through ``TenantContext.require()``, so a create inside
    this block with no tenant raises exactly as it does outside it. Only the
    read filter is lifted.

    **Scope.** Held in a ContextVar and reset through its token on every exit
    path, including an exception, so it cannot leak across requests, threads
    or asyncio tasks, and a nested block's exit restores the outer block's
    state rather than switching the lift off under it.

    **Audit.** Fires ``boundary.signals.all_tenants_activated`` on every
    entry, nested ones included, with the tenant active at entry (or
    ``None``), and logs one INFO line on ``boundary.context``. INFO rather
    than WARNING because the intended caller is a staff console that enters
    this once per request; the signal is the audit seam.

    Backend independent: the lift is pure Python, so it behaves identically
    on SQLite and PostgreSQL.
    """
    from boundary.signals import all_tenants_activated

    token = _orm_filter_lifted.set(True)
    try:
        tenant = _current_tenant.get()
        all_tenants_activated.send(sender=None, tenant=tenant)
        logger.info(
            "Tenant ORM filter lifted for block (all_tenants)",
            extra={"tenant_id": str(tenant.pk) if tenant is not None else None},
        )
        yield
    finally:
        _orm_filter_lifted.reset(token)


@contextmanager
def admin_bypass(*, using: str = "default", orm: bool = False):
    """Activate the RLS admin bypass flag for the duration of the block (issue #37).

    Sets the PostgreSQL session variable named by ``BOUNDARY_ADMIN_FLAG_VAR``
    (default ``app.boundary_admin``) to ``'true'`` so that the
    ``boundary_admin_bypass`` RLS policy (see ``boundary.migrations_ops``)
    applies, then clears it explicitly on exit. This is the only supported way
    to set the flag: it hardcodes the transaction-local form of ``set_config``
    (the third argument is always ``true``, never reachable as ``false`` through
    this API), because the session-scoped form is the failure mode issue #37
    exists to remove. A connection that carries the flag session-scoped keeps
    it across statements, across ``CONN_MAX_AGE`` reuse, and across a pooler's
    connection handoff to a completely different request, unless something
    explicitly clears it first. None of that is true of the transaction-local
    form, which is inherently scoped to the current transaction and vanishes
    on commit or rollback even if this context manager's own cleanup never ran.

    **What the flag actually grants** (verified by direct probe against a
    table carrying both boundary policies, connected as a non-superuser role):
    with the flag set, ``boundary_admin_bypass`` is a second permissive USING
    policy that is OR'd with ``boundary_tenant_isolation``, so SELECT/UPDATE/
    DELETE visibility is not limited to the active tenant. Because
    ``boundary_admin_bypass`` declares no WITH CHECK, PostgreSQL falls back to
    its USING expression for the write check too (see PostgreSQL's CREATE
    POLICY documentation), and that USING expression only tests the admin
    flag. Multiple permissive policies are combined with OR, so a write only
    has to satisfy ONE policy's check, and this one imposes no tenant
    constraint at all. The practical result: an INSERT or UPDATE that
    disagrees with the active (or absent) tenant context is accepted, not
    just rows outside it made visible. Treat the flag as full read/write
    access across every tenant, not a viewer of other tenants' rows.

    **Transaction requirement (BR-CTX-002, BR-CTX-010).** Like
    ``TenantContext.using()``, this reuses ``_ensure_atomic()`` so the
    transaction-local setting has a transaction to be local to. With
    ``BOUNDARY_WRAP_ATOMIC`` at its default (``True``), a transaction is
    opened automatically when none is already active. With
    ``BOUNDARY_WRAP_ATOMIC=False`` and no ambient transaction, ``set_config``
    scopes to an implicit single-statement transaction and the flag is gone
    before the next statement runs, so the bypass would silently never apply
    to the caller's actual queries: a query for another tenant's rows would
    return empty or raise ``TenantNotSetError`` with no indication why.
    Rather than let that happen silently (the flag not applying is a
    correctness bug, but degrading to "flag inert" cannot itself become the
    session-scoped hazard, since the SQL issued here is unconditionally
    transaction-local), this reads the flag back with ``current_setting()``
    immediately after setting it and raises ``AdminBypassNotActiveError`` if
    the read-back does not show ``'true'``. This catches every cause of the
    flag not taking (missing transaction under ``WRAP_ATOMIC=False``, a
    connection that failed to open) rather than special-casing one setting.

    **Nesting.** Re-entering ``admin_bypass()`` on the same ``using`` alias
    while one is already active is idempotent: the flag is already ``'true'``
    and stays so. Only the outermost call on a given alias clears it on exit,
    mirroring the depth-tracking a caller would otherwise have to hand-write;
    an inner block exiting does not turn the bypass off under an outer block
    still using it. Entering while a tenant is active in ``TenantContext`` is
    supported and requires no special handling: the two session variables are
    independent, and ``boundary_admin_bypass`` is simply OR'd with
    ``boundary_tenant_isolation``, so both can be set at once without
    conflict.

    **Regional aliases.** Unlike ``TenantContext.set()``/``using()``, this
    does NOT auto-derive a regional alias to also flip, because there is no
    tenant instance here to derive a region from (``_regional_alias()``
    reads a tenant's region field). ``using`` names exactly the one alias the
    flag is set on. A multi-region maintenance operation combines this with
    ``boundary.routing.all_regions()``/``specific_region()``, entering
    ``admin_bypass(using=alias)`` once per alias, the same way ``unscoped``
    already composes with region iteration in the cross-tenant-admin-
    operations how-to.

    Fires ``boundary.signals.admin_bypass_activated`` on entry, with the flag
    variable name and the ``using`` alias, so use of this escape hatch is
    observable without boundary depending on a metrics library (see also the
    ``.unscoped`` observability gap noted in the how-to guide). No exit
    signal is fired: activation is the auditable event (an escape hatch was
    opened and by which alias); the block's own duration and the explicit
    clear-on-exit already bound how long it was open, and a second signal
    on every exit path (including exception unwinding) adds a signal a
    consumer must also wire up correctly without adding new audit value over
    knowing entry happened and reading the surrounding code/logs for how
    long the block ran.

    **Non-PostgreSQL aliases** (BR-ENV-002, BR-CTX-002,
    icvoss/django-boundary#85). When ``using`` names an alias whose vendor is
    not ``"postgresql"``, this sets no flag, opens no transaction for a
    transaction-local setting that would not exist, performs no read-back,
    and raises nothing: it simply yields. There is no RLS layer on such a
    backend to bypass, so there is nothing for the flag to grant and nothing
    for its absence to cost. What the block is actually for still works
    there, because cross-tenant access on a backend with no RLS is reached
    through ``.unscoped`` at the ORM layer, which this context manager has
    never been the mechanism for on any backend.

    Refusing by name instead was considered and rejected. It would make the
    one documented cross-tenant idiom, ``with admin_bypass(): Model.unscoped
    ...``, raise on SQLite while the ORM work inside it is exactly as correct
    there as on PostgreSQL, which is the "no exception attributable to the
    missing RLS layer" BR-ENV-002 forbids. The consequence a consumer must
    hold is BR-ENV-002's own: an adopted table (BR-RLS-015) has no ORM layer
    beneath it and therefore no isolation at all on SQLite, with or without
    this block. The entry signal and the warning log still fire, because the
    auditable event is that a caller opened the escape hatch, which happened
    regardless of which backend answered.

    Usage::

        from boundary.context import admin_bypass

        with admin_bypass():
            Booking.unscoped.filter(court=1).update(is_paid=True)

    Args:
        using: DB alias to set the flag on. Defaults to ``"default"``.
        orm: Also enter :func:`all_tenants` for the block, so
            ``TenantManager`` stops filtering by tenant as well
            (BR-CTX-012, issue #95). Defaults to ``False``, which leaves the
            ORM filter exactly as it was before this argument existed. The
            lift is entered after the flag is confirmed, so a bypass that
            fails to take never leaves the ORM filter lifted.
    """
    from boundary.signals import admin_bypass_activated

    orm_scope = all_tenants if orm else nullcontext

    if not _is_postgresql(using):
        admin_bypass_activated.send(
            sender=None,
            flag_var=boundary_settings.ADMIN_FLAG_VAR,
            using=using,
        )
        logger.warning(
            "RLS admin bypass entered on a non-PostgreSQL alias; no flag set",
            extra={"flag_var": boundary_settings.ADMIN_FLAG_VAR, "using": using},
        )
        with orm_scope():
            yield
        return

    connection = connections[using]
    depth_map = dict(_admin_bypass_depth.get() or {})
    already_active = depth_map.get(using, 0) > 0
    depth_map[using] = depth_map.get(using, 0) + 1
    depth_token = _admin_bypass_depth.set(depth_map)

    try:
        with _ensure_atomic(using):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config(%s, 'true', true)",
                    [boundary_settings.ADMIN_FLAG_VAR],
                )
                cursor.execute(
                    "SELECT current_setting(%s, true)",
                    [boundary_settings.ADMIN_FLAG_VAR],
                )
                active = cursor.fetchone()[0]
            if active != "true":
                raise AdminBypassNotActiveError(
                    f"admin_bypass() set {boundary_settings.ADMIN_FLAG_VAR!r} on alias "
                    f"{using!r} but the read-back did not confirm it is active. This "
                    "usually means BOUNDARY_WRAP_ATOMIC=False and no transaction was "
                    "already open, so the transaction-local setting had no scope to "
                    "persist into. Wrap the call in transaction.atomic(using=...) "
                    "explicitly, or leave BOUNDARY_WRAP_ATOMIC at its default."
                )

            admin_bypass_activated.send(
                sender=None,
                flag_var=boundary_settings.ADMIN_FLAG_VAR,
                using=using,
            )
            logger.warning(
                "RLS admin bypass activated",
                extra={"flag_var": boundary_settings.ADMIN_FLAG_VAR, "using": using},
            )
            try:
                with orm_scope():
                    yield
            finally:
                if not already_active:
                    # Only the call that actually turned the flag on clears
                    # it; an inner nested call leaves an outer call's bypass
                    # active for the outer call to clear.
                    #
                    # Guarded (issue #60): if the caller's block raised inside
                    # a transaction that is now aborted, an unguarded execute
                    # here would raise TransactionManagementError, which
                    # replaces the caller's original exception rather than
                    # propagating alongside it. Best-effort cleanup only; a
                    # failed clear can leave the bypass flag set on this
                    # connection until it next recycles. Mirrors the pattern
                    # at TenantContext.using() and TenantContext.clear().
                    try:
                        with connection.cursor() as cursor:
                            cursor.execute(
                                "SELECT set_config(%s, '', true)",
                                [boundary_settings.ADMIN_FLAG_VAR],
                            )
                    except Exception:
                        logger.warning(
                            "Failed to clear admin bypass flag",
                            extra={"flag_var": boundary_settings.ADMIN_FLAG_VAR, "using": using},
                            exc_info=True,
                        )
    finally:
        _admin_bypass_depth.reset(depth_token)


def tenant_scoped(tenant_arg: str | None = None):
    """Run a function inside ``TenantContext.using(<the tenant argument>)``.

    The blessed idiom for service functions and Celery tasks that receive a
    tenant explicitly and need it active in context (so manager auto-filtering
    works) without hand-rolling ``with TenantContext.using(...)`` or, worse, a
    bespoke manager.

    The tenant is resolved from a named or positional argument of the wrapped
    function and the whole call runs inside that scope.

    Usage::

        from boundary.context import tenant_scoped

        @tenant_scoped("merchant")
        def run_audit(merchant, since):
            AccountAudit.objects.filter(created__gte=since)  # auto-scoped

        @shared_task
        @tenant_scoped("merchant")
        def rebuild_index(merchant):
            ...

    The resolved argument is passed straight to ``TenantContext.using``, so it
    must be a tenant **instance** (the same thing you would pass to
    ``using()``), not a bare pk. If a task only receives an id, resolve it to
    an instance before the call (or in a thin wrapper) rather than decorating
    with the id argument.

    Args:
        tenant_arg: Name of the argument holding the tenant. Defaults to
            ``BOUNDARY_TENANT_FK_FIELD`` (e.g. ``"merchant"`` or ``"tenant"``),
            resolved at call time.
    """

    def decorator(func):
        sig = inspect.signature(func)

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            arg_name = tenant_arg or boundary_settings.TENANT_FK_FIELD
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            if arg_name not in bound.arguments:
                raise TypeError(f"tenant_scoped: {func.__qualname__} has no argument {arg_name!r} to scope by.")
            tenant = bound.arguments[arg_name]
            with TenantContext.using(tenant):
                return func(*args, **kwargs)

        return wrapper

    return decorator
