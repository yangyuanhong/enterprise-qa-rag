"""Offline tests for the exclusive GPU/resource admission scheduler."""
from __future__ import annotations

import threading
import time
import unittest

from config import Config
from services.resource_scheduler import (
    INDEX_KIND,
    MODEL_KIND,
    ResourceLeaseTimeout,
    ResourceQueueFull,
    ResourceScheduler,
)


class ResourceSchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        ResourceScheduler.reset()
        self._old = {
            name: getattr(Config, name) for name in (
                "RESOURCE_QUEUE_LIMIT", "RESOURCE_INDEX_WAIT_SECONDS",
                "RESOURCE_MODEL_WAIT_SECONDS", "RESOURCE_LEASE_TTL_SECONDS",
                "RESOURCE_POLL_SECONDS",
            )
        }
        Config.RESOURCE_QUEUE_LIMIT = 4
        Config.RESOURCE_INDEX_WAIT_SECONDS = 0
        Config.RESOURCE_MODEL_WAIT_SECONDS = 0.1
        Config.RESOURCE_LEASE_TTL_SECONDS = 2
        Config.RESOURCE_POLL_SECONDS = 0.05

    def tearDown(self) -> None:
        ResourceScheduler.reset()
        for name, value in self._old.items():
            setattr(Config, name, value)

    def test_index_lease_is_exclusive_and_releases(self) -> None:
        lease = ResourceScheduler.acquire(INDEX_KIND, "index-task:1", doc_id=9)
        self.assertTrue(ResourceScheduler.status()["busy"])
        with self.assertRaises(ResourceLeaseTimeout):
            ResourceScheduler.acquire(MODEL_KIND, "weixin:1", wait_seconds=0.05)
        self.assertTrue(ResourceScheduler.release(lease.lease_id, lease.owner))
        self.assertFalse(ResourceScheduler.status()["busy"])
        model = ResourceScheduler.acquire(MODEL_KIND, "weixin:2", wait_seconds=0.05)
        self.assertEqual(ResourceScheduler.status()["lease"]["kind"], MODEL_KIND)
        self.assertTrue(ResourceScheduler.release(model.lease_id, model.owner))

    def test_index_lease_context_releases_on_success_and_failure(self) -> None:
        with ResourceScheduler.index_lease(7, 70, wait_seconds=0):
            self.assertTrue(ResourceScheduler.status()["busy"])
        self.assertFalse(ResourceScheduler.status()["busy"])
        with self.assertRaises(RuntimeError):
            with ResourceScheduler.index_lease(8, 80, wait_seconds=0):
                raise RuntimeError("index failed")
        self.assertFalse(ResourceScheduler.status()["busy"])

    def test_model_lease_ttl_reclaims_stale_holder(self) -> None:
        ResourceScheduler.acquire(MODEL_KIND, "weixin:stale", wait_seconds=0,
                                  ttl_seconds=0.05)
        time.sleep(0.08)
        self.assertFalse(ResourceScheduler.status()["busy"])
        lease = ResourceScheduler.acquire(INDEX_KIND, "index-task:2", doc_id=10)
        self.assertTrue(ResourceScheduler.release(lease.lease_id, lease.owner))

    def test_waiting_queue_is_bounded_and_wakes_after_release(self) -> None:
        Config.RESOURCE_QUEUE_LIMIT = 1
        held = ResourceScheduler.acquire(INDEX_KIND, "index-task:3", doc_id=11)
        outcome: dict = {}
        entered = threading.Event()

        def waiter() -> None:
            entered.set()
            try:
                outcome["lease"] = ResourceScheduler.acquire(
                    MODEL_KIND, "weixin:queued", wait_seconds=2)
            except Exception as exc:  # noqa: BLE001 - assertion captures the exact type
                outcome["error"] = exc

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        entered.wait(1)
        deadline = time.monotonic() + 1
        while ResourceScheduler.status()["waiters"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        with self.assertRaises(ResourceQueueFull):
            ResourceScheduler.acquire(MODEL_KIND, "weixin:rejected", wait_seconds=0.5)
        ResourceScheduler.release(held.lease_id, held.owner)
        thread.join(2)
        lease = outcome.get("lease")
        self.assertIsNotNone(lease)
        if lease is not None:
            ResourceScheduler.release(lease.lease_id, lease.owner)

    def test_release_requires_matching_owner(self) -> None:
        lease = ResourceScheduler.acquire(INDEX_KIND, "index-task:4", doc_id=12)
        self.assertFalse(ResourceScheduler.release(lease.lease_id, "other"))
        self.assertTrue(ResourceScheduler.status()["busy"])
        self.assertTrue(ResourceScheduler.release(lease.lease_id, lease.owner))


if __name__ == "__main__":
    unittest.main()
