"""Cross-process resolver cache invalidation (readiness plan SEC-11).

The resolver cache is per process. Without BOUNDARY_RESOLVER_CACHE_SHARED, a
tenant deactivated in one worker keeps resolving in every other worker until
BOUNDARY_RESOLVER_CACHE_TTL lapses. With it, an invalidation changes one
generation key in a shared Django cache, and every process treats entries
cached under an older generation as stale.

"Another process" is simulated by changing the shared generation directly,
which touches nothing in this process's local dict: exactly what a peer
worker's invalidation looks like from here.
"""

import logging

import pytest
from django.core.cache import caches
from django.test import RequestFactory

from boundary.checks import check_boundary_configuration
from boundary.resolvers import _SHARED_GENERATION_KEY, SubdomainResolver, _cache_clear


@pytest.fixture(autouse=True)
def _clean():
    _cache_clear()
    yield
    _cache_clear()


@pytest.fixture
def shared(settings):
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "default"},
        "boundary": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "boundary-shared"},
    }
    settings.BOUNDARY_RESOLVER_CACHE_SHARED = "boundary"
    cache = caches["boundary"]
    cache.clear()
    yield cache
    cache.clear()


def _peer_invalidates(cache, value="peer"):
    cache.set(_SHARED_GENERATION_KEY, value, timeout=None)


def _request():
    return RequestFactory().get("/", HTTP_HOST="club-a.example.com")


@pytest.mark.django_db
class TestSharedInvalidation:
    def test_control_without_the_setting_a_peer_invalidation_is_not_seen(
        self, tenant_a, settings, django_assert_num_queries
    ):
        settings.BOUNDARY_RESOLVER_CACHE_SHARED = None
        resolver = SubdomainResolver()
        resolver.resolve(_request())
        _peer_invalidates(caches["default"])

        with django_assert_num_queries(0):
            assert resolver.resolve(_request()) == tenant_a

    def test_hit_is_served_while_the_generation_is_unchanged(self, tenant_a, shared, django_assert_num_queries):
        resolver = SubdomainResolver()
        resolver.resolve(_request())

        with django_assert_num_queries(0):
            assert resolver.resolve(_request()) == tenant_a

    def test_peer_invalidation_forces_a_database_lookup(self, tenant_a, shared, django_assert_num_queries):
        resolver = SubdomainResolver()
        resolver.resolve(_request())
        _peer_invalidates(shared)

        with django_assert_num_queries(1):
            assert resolver.resolve(_request()) == tenant_a
        # Re-cached under the new generation.
        with django_assert_num_queries(0):
            assert resolver.resolve(_request()) == tenant_a

    def test_deactivation_in_a_peer_is_seen_on_the_next_request(self, tenant_a, shared):
        from boundary_testapp.models import Tenant

        resolver = SubdomainResolver()
        assert resolver.resolve(_request()).is_active
        # The peer's write: the row changes and the generation moves, but this
        # process's local entry is untouched (queryset update fires no signal).
        Tenant.objects.filter(pk=tenant_a.pk).update(is_active=False)
        _peer_invalidates(shared)

        assert resolver.resolve(_request()).is_active is False

    def test_invalidation_between_lookup_and_store_leaves_the_entry_stale(
        self, tenant_a, shared, monkeypatch, django_assert_num_queries
    ):
        """The generation is recorded at the miss, before the lookup, so a
        peer invalidation landing during the lookup is not blessed.
        """
        import boundary.resolvers as resolvers

        real_set = resolvers._cache_set

        def set_after_peer_invalidation(key, tenant):
            _peer_invalidates(shared, "during-lookup")
            real_set(key, tenant)

        monkeypatch.setattr(resolvers, "_cache_set", set_after_peer_invalidation)
        resolver = SubdomainResolver()
        resolver.resolve(_request())
        monkeypatch.setattr(resolvers, "_cache_set", real_set)

        with django_assert_num_queries(1):
            resolver.resolve(_request())

    def test_local_save_publishes_the_invalidation(self, tenant_a, shared, django_capture_on_commit_callbacks):
        before = shared.get(_SHARED_GENERATION_KEY)
        with django_capture_on_commit_callbacks(execute=True):
            tenant_a.name = "Renamed"
            tenant_a.save()
        assert shared.get(_SHARED_GENERATION_KEY) not in (None, before)

    def test_unreadable_shared_cache_fails_closed_to_the_database(
        self, tenant_a, shared, monkeypatch, caplog, django_assert_num_queries
    ):
        resolver = SubdomainResolver()
        resolver.resolve(_request())

        def broken_get(*args, **kwargs):
            raise ConnectionError("cache down")

        monkeypatch.setattr(shared, "get", broken_get)
        caplog.set_level(logging.WARNING, logger="boundary.resolvers")
        with django_assert_num_queries(1):
            assert resolver.resolve(_request()) == tenant_a
        assert "shared resolver cache generation" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_invalidation_inside_a_transaction_publishes_on_commit(tenant_a, shared):
    from django.db import transaction

    before = shared.get(_SHARED_GENERATION_KEY)
    with transaction.atomic():
        tenant_a.name = "Renamed"
        tenant_a.save()
        assert shared.get(_SHARED_GENERATION_KEY) == before
    assert shared.get(_SHARED_GENERATION_KEY) != before


class TestE011:
    def _e011(self):
        return [e for e in check_boundary_configuration(None) if e.id == "boundary.E011"]

    @pytest.mark.django_db
    def test_unknown_cache_alias_is_an_error(self, settings):
        settings.BOUNDARY_RESOLVER_CACHE_SHARED = "redis-typo"
        errors = self._e011()
        assert len(errors) == 1
        assert "'redis-typo'" in errors[0].msg

    @pytest.mark.django_db
    def test_configured_alias_and_unset_are_silent(self, settings, shared):
        assert self._e011() == []
        settings.BOUNDARY_RESOLVER_CACHE_SHARED = None
        assert self._e011() == []
