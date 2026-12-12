"""Pluggable tenant resolution from incoming requests.

Each resolver implements resolve(request) -> tenant | None.
The middleware walks the resolver chain; first non-None result wins.
"""

import base64
import json
import logging
import threading
import time
import uuid
from contextvars import ContextVar

from boundary.conf import boundary_settings, get_tenant_model

logger = logging.getLogger("boundary.resolvers")

# ── Resolver Cache ────────────────────────────────────────────

# Each entry is (tenant, monotonic time cached, shared generation at lookup).
_cache: dict[str, tuple[object, float, object]] = {}
_cache_lock = threading.Lock()

#: The key in the shared cache (BOUNDARY_RESOLVER_CACHE_SHARED) whose value
#: changes on every invalidation. One key for every tenant: tenant writes are
#: rare, and a single key keeps a cache hit to one shared read.
_SHARED_GENERATION_KEY = "boundary:resolver-cache:generation"

#: The shared generation read when a key missed, before the resolver's
#: database lookup, keyed by cache key. _cache_set stores THIS value rather
#: than one read after the lookup, so an invalidation that lands between the
#: lookup and the store marks the entry stale instead of blessing it.
_miss_generation: ContextVar[dict[str, object] | None] = ContextVar("boundary_resolver_miss_generation", default=None)

#: Sentinel for "the shared cache could not be read": never equal to anything,
#: so an entry stored or checked under it is treated as stale (fail closed to
#: a database lookup, not open to a possibly stale tenant).
_UNKNOWN = object()


def _shared_cache():
    alias = boundary_settings.RESOLVER_CACHE_SHARED
    if not alias:
        return None
    from django.core.cache import caches

    return caches[alias]


def _shared_generation() -> object:
    """Current shared generation, ``None`` when unset, ``_UNKNOWN`` on error."""
    shared = _shared_cache()
    if shared is None:
        return None
    try:
        return shared.get(_SHARED_GENERATION_KEY)
    except Exception:
        logger.warning(
            "Could not read the shared resolver cache generation; resolving from the database",
            exc_info=True,
        )
        return _UNKNOWN


def _bump_shared_generation() -> None:
    shared = _shared_cache()
    if shared is None:
        return
    try:
        shared.set(_SHARED_GENERATION_KEY, uuid.uuid4().hex, timeout=None)
    except Exception:
        logger.warning(
            "Could not publish a resolver cache invalidation to the shared cache; "
            "other processes keep their cached tenant until BOUNDARY_RESOLVER_CACHE_TTL lapses",
            exc_info=True,
        )


def _cache_get(key: str) -> object | None:
    """Return cached tenant or None if missing, expired or invalidated elsewhere."""
    with _cache_lock:
        entry = _cache.get(key)
    if entry is not None:
        tenant, ts, generation = entry
        fresh = time.monotonic() - ts <= boundary_settings.RESOLVER_CACHE_TTL
        if fresh and _shared_cache() is not None:
            current = _shared_generation()
            fresh = generation is not _UNKNOWN and current is not _UNKNOWN and current == generation
        if fresh:
            return tenant
        with _cache_lock:
            if _cache.get(key) is entry:
                del _cache[key]
    # A miss: record the generation now, before the caller's database lookup.
    if _shared_cache() is not None:
        pending = dict(_miss_generation.get() or {})
        pending[key] = _shared_generation()
        _miss_generation.set(pending)
    return None


def _cache_set(key: str, tenant: object) -> None:
    """Cache a resolved tenant, evicting oldest if at capacity."""
    generation = None
    if _shared_cache() is not None:
        pending = _miss_generation.get() or {}
        generation = pending[key] if key in pending else _shared_generation()
        if key in pending:
            remaining = dict(pending)
            del remaining[key]
            _miss_generation.set(remaining)
    with _cache_lock:
        if len(_cache) >= boundary_settings.RESOLVER_CACHE_SIZE and key not in _cache:
            oldest_key = min(_cache, key=lambda k: _cache[k][1])
            del _cache[oldest_key]
        _cache[key] = (tenant, time.monotonic(), generation)


def _cache_invalidate(tenant) -> None:
    """Remove all cache entries for a given tenant, here and (if shared) everywhere.

    The local eviction is immediate. With ``BOUNDARY_RESOLVER_CACHE_SHARED``
    set, the shared generation also changes, so every other process treats
    its entries as stale on their next read. Inside a transaction the shared
    change waits for commit: published earlier, another process could miss,
    read the still-committed old row, and cache it under the new generation.
    """
    tenant_pk = tenant.pk if hasattr(tenant, "pk") else tenant
    with _cache_lock:
        keys_to_remove = [k for k, (t, _, _) in _cache.items() if hasattr(t, "pk") and t.pk == tenant_pk]
        for k in keys_to_remove:
            del _cache[k]
    if _shared_cache() is not None:
        from django.db import transaction

        state = getattr(tenant, "_state", None)
        transaction.on_commit(_bump_shared_generation, using=getattr(state, "db", None) or "default")


def _cache_clear() -> None:
    """Clear the entire resolver cache."""
    with _cache_lock:
        _cache.clear()


# ── Base Resolver ─────────────────────────────────────────────


class BaseResolver:
    """Interface for tenant resolvers."""

    def resolve(self, request) -> object | None:
        """Return the tenant for this request, or None to pass to next resolver.

        Must not raise — log and return None on error.
        """
        raise NotImplementedError

    def get_tenant_model(self):
        return get_tenant_model()


# ── Built-in Resolvers ────────────────────────────────────────


def _slug_for_configured_parent(host: str, parent_domains: tuple[str, ...]) -> str | None:
    """Return the single label above one of ``parent_domains``, or None.

    BR-RES-010: the host must be exactly ``<one-label>.<parent-domain>`` for
    one of the configured parents, both already lower-cased. This is a
    label-boundary suffix match, not a substring match: ``host.endswith(
    parent)`` would wrongly accept ``evil-example.com`` or ``evilexample.com``
    against a parent of ``example.com``, because both strings literally end
    with those characters without there being a ``.`` boundary in the right
    place. Splitting the host into labels and comparing everything after the
    first label to the parent's own labels avoids that: a false match would
    need the parent's labels to appear, unchanged, as a trailing run of the
    host's own labels.

    Also rejects any host at a different depth than one label above the
    parent: ``club-a.staging.example.co.uk`` does not resolve under parent
    ``example.co.uk``, only ``club-a.example.co.uk`` does.
    """
    host_labels = host.split(".")
    for parent in parent_domains:
        parent_labels = parent.lower().split(".")
        if len(host_labels) == len(parent_labels) + 1 and host_labels[1:] == parent_labels:
            return host_labels[0]
    return None


class SubdomainResolver(BaseResolver):
    """Resolve tenant from the first subdomain of the request host."""

    def resolve(self, request):
        host = request.get_host().split(":")[0]
        # A trailing dot denotes a fully-qualified hostname (RFC 1035) and
        # carries no identity of its own, so it is stripped before any
        # further parsing.
        host = host.rstrip(".").lower()

        # BR-RES-011: an empty label is never a valid DNS label (RFC 1035
        # requires 1 to 63 octets), so a host containing one is malformed and
        # carries no tenant identity. Rejecting here, before the cache read
        # and the database query, covers both the leading-dot case
        # (".example.com" splits to ["", "example", "com"], passing the
        # len(parts) < 3 guard and using "" as the slug) and the interior case
        # ("shop..example.com", which on the unguarded path would otherwise
        # resolve the tenant slugged "shop" from a malformed host).
        labels = host.split(".")
        if not all(labels):
            return None

        parent_domains = boundary_settings.SUBDOMAIN_PARENT_DOMAIN
        if parent_domains is not None:
            slug = _slug_for_configured_parent(host, parent_domains)
            if slug is None:
                return None
        else:
            if len(labels) < 3:
                return None
            slug = labels[0]

        logger.debug(
            "SubdomainResolver attempt",
            extra={"resolver_name": "SubdomainResolver", "lookup_value": slug},
        )

        cached = _cache_get(f"subdomain:{slug}")
        if cached is not None:
            return cached

        TenantModel = self.get_tenant_model()
        field = boundary_settings.SUBDOMAIN_FIELD
        try:
            tenant = TenantModel.objects.get(**{field: slug})
        except TenantModel.DoesNotExist:
            return None

        _cache_set(f"subdomain:{slug}", tenant)
        return tenant


class HeaderResolver(BaseResolver):
    """Resolve tenant from an HTTP header (UUID first, slug fallback)."""

    def resolve(self, request):
        header_name = boundary_settings.HEADER_NAME
        meta_key = f"HTTP_{header_name.upper().replace('-', '_')}"
        value = request.META.get(meta_key)
        if not value:
            return None

        logger.debug(
            "HeaderResolver attempt",
            extra={"resolver_name": "HeaderResolver", "lookup_value": value},
        )

        cached = _cache_get(f"header:{value}")
        if cached is not None:
            return cached

        TenantModel = self.get_tenant_model()
        tenant = None

        # UUID first, then PK, then slug fallback (BR-RES-007 / AC-RES-014)
        try:
            tenant_uuid = uuid.UUID(value)
            tenant = TenantModel.objects.get(pk=tenant_uuid)
        except (ValueError, TenantModel.DoesNotExist):
            # Not a valid UUID or no match — try direct PK lookup
            try:
                tenant = TenantModel.objects.get(pk=value)
            except (TenantModel.DoesNotExist, ValueError, TypeError):
                # Fall back to slug lookup
                try:
                    tenant = TenantModel.objects.get(**{boundary_settings.SUBDOMAIN_FIELD: value})
                except TenantModel.DoesNotExist:
                    return None

        _cache_set(f"header:{value}", tenant)
        return tenant


class JWTClaimResolver(BaseResolver):
    """Resolve tenant from a JWT claim (does NOT validate signature)."""

    def resolve(self, request):
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith("Bearer "):
            return None

        token = auth_header[7:]
        parts = token.split(".")
        if len(parts) != 3:
            return None

        try:
            # Decode payload (second segment) without signature verification
            padding = 4 - len(parts[1]) % 4
            payload_bytes = base64.urlsafe_b64decode(parts[1] + "=" * padding)
            payload = json.loads(payload_bytes)
        except Exception:
            return None

        claim = boundary_settings.JWT_CLAIM
        tenant_id = payload.get(claim)
        if not tenant_id:
            return None

        logger.debug(
            "JWTClaimResolver attempt",
            extra={"resolver_name": "JWTClaimResolver", "lookup_value": tenant_id},
        )

        TenantModel = self.get_tenant_model()
        try:
            return TenantModel.objects.get(pk=tenant_id)
        except (TenantModel.DoesNotExist, ValueError):
            return None


class SessionResolver(BaseResolver):
    """Resolve tenant from Django session."""

    def resolve(self, request):
        session = getattr(request, "session", None)
        if session is None:
            return None

        key = boundary_settings.SESSION_KEY
        tenant_id = session.get(key)
        if not tenant_id:
            return None

        logger.debug(
            "SessionResolver attempt",
            extra={"resolver_name": "SessionResolver", "lookup_value": tenant_id},
        )

        cached = _cache_get(f"session:{tenant_id}")
        if cached is not None:
            return cached

        TenantModel = self.get_tenant_model()
        try:
            tenant = TenantModel.objects.get(pk=tenant_id)
        except (TenantModel.DoesNotExist, ValueError):
            return None

        _cache_set(f"session:{tenant_id}", tenant)
        return tenant


class ExplicitResolver(BaseResolver):
    """Resolve tenant from request.boundary_tenant (set by upstream code)."""

    def resolve(self, request):
        return getattr(request, "boundary_tenant", None)
