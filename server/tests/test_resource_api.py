"""Offline integration API tests for the shared GPU/resource lease."""
from __future__ import annotations

import unittest

from services.resource_scheduler import ResourceScheduler
from tests.test_t20_ocr_response import T20AppBase


class ResourceApiTests(T20AppBase):
    def setUp(self) -> None:
        super().setUp()
        ResourceScheduler.reset()

    def tearDown(self) -> None:
        ResourceScheduler.reset()
        super().tearDown()

    def _json(self, method: str, path: str, body: dict | None = None):
        return self.client.open(
            path, method=method, json=body or {}, headers=self._headers())

    def test_lease_requires_auth(self) -> None:
        response = self.client.post("/api/integration/resources/lease", json={
            "owner": "weixin:test", "wait_seconds": 0, "ttl_seconds": 30})
        self.assertEqual(response.status_code, 401)

    def test_lease_status_and_release_roundtrip(self) -> None:
        response = self._json("POST", "/api/integration/resources/lease", {
            "owner": "weixin:test", "wait_seconds": 0, "ttl_seconds": 30})
        self.assertEqual(response.status_code, 200, response.get_json())
        lease = response.get_json()["data"]
        self.assertTrue(lease["lease_id"])
        self.assertEqual(lease["kind"], "weixin_model")

        status = self._json("GET", "/api/integration/resources/status")
        self.assertEqual(status.status_code, 200, status.get_json())
        data = status.get_json()["data"]
        self.assertEqual(data["scheduler"]["lease"]["kind"], "weixin_model")
        self.assertEqual(data["indexing"], [])

        busy = self._json("POST", "/api/integration/resources/lease", {
            "owner": "weixin:other", "wait_seconds": 0, "ttl_seconds": 30})
        self.assertEqual(busy.status_code, 409)
        self.assertEqual(busy.get_json()["data"]["error_code"], "resource_timeout")

        released = self._json("POST", "/api/integration/resources/release", {
            "lease_id": lease["lease_id"], "owner": "weixin:test"})
        self.assertEqual(released.status_code, 200, released.get_json())
        self.assertTrue(released.get_json()["data"]["released"])
        self.assertFalse(ResourceScheduler.status()["busy"])

    def test_status_rejects_unscoped_kb(self) -> None:
        response = self._json(
            "GET", f"/api/integration/resources/status?kb_id={self.kb2.id}")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["data"]["error_code"], "scope_denied")


if __name__ == "__main__":
    unittest.main()
