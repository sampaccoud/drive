"""Services for the WOPI lock operations."""

from django.conf import settings
from django.core.cache import cache

from core.models import Item


class LockService:
    """Service for the WOPI lock operations."""

    lock_timeout = settings.WOPI_LOCK_TIMEOUT
    lock_prefix = "wopi_lock"

    def __init__(self, item: Item):
        self.item = item

    @property
    def _lock_key(self):
        """Get the lock key for the item."""
        return f"{self.lock_prefix}:{self.item.id}"

    def lock(self, lock_value: str):
        """Lock the item."""
        cache.set(self._lock_key, lock_value, timeout=self.lock_timeout)

    def get_lock(self, default: str = None):
        """Get the lock."""
        return cache.get(self._lock_key, default)

    def refresh_lock(self):
        """Refresh the lock."""
        cache.touch(self._lock_key, timeout=self.lock_timeout)

    def is_locked(self):
        """Check if the item is locked."""
        return self.get_lock() is not None

    @classmethod
    def locked_ids(cls, items):
        """Return the ids of the locked items among many, in a single cache round trip."""
        keys = {f"{cls.lock_prefix}:{item.id}": item.id for item in items}
        return {keys[key] for key in cache.get_many(list(keys))}

    def is_lock_valid(self, lock_value: str):
        """Check if the lock is valid."""
        return cache.get(self._lock_key) == lock_value

    def unlock(self):
        """Unlock the item."""
        cache.delete(self._lock_key)
