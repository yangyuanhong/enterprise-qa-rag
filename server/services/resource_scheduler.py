"""Single-authority GPU/resource admission for indexing and WeChat local-model turns.

The backend process is the authority: its index worker acquires the lease in-process, while
Hermes acquires/releases through the authenticated integration API. ``threading.Condition``
serializes the worker thread and the waitress request threads; the HTTP boundary makes the
lease process-safe for WeChat. Image/PDF index work holds the lease across OCR + embedding;
a WeChat agent turn holds a separately timed lease across the local model call.

The lease is deliberately exclusive (one GPU-heavy holder at a time). Index requests win over
new WeChat-model requests, and a bridge that sees active image/PDF task state waits before it
admits a local-model turn. Local-model leases carry a TTL so a crashed Hermes process cannot
wedge indexing forever.
"""
from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

from config import Config

INDEX_TYPES = frozenset({"pdf", "png", "jpg", "jpeg"})
INDEX_KIND = "index"
MODEL_KIND = "weixin_model"
KINDS = frozenset({INDEX_KIND, MODEL_KIND})


@dataclass(frozen=True)
class ResourceLease:
    lease_id: str
    kind: str
    owner: str
    doc_id: int | None
    created_at: float
    expires_at: float | None

    def as_dict(self) -> dict:
        remaining = None
        if self.expires_at is not None:
            remaining = max(0.0, round(self.expires_at - time.monotonic(), 1))
        return {
            "kind": self.kind,
            "doc_id": self.doc_id,
            "expires_in": remaining,
        }


class ResourceUnavailable(RuntimeError):
    """The GPU/resource lease could not be granted."""


class ResourceBusy(ResourceUnavailable):
    """The resource is held by another operation."""


class ResourceLeaseTimeout(ResourceUnavailable):
    """Waiting for the resource exceeded the caller's deadline."""


class ResourceQueueFull(ResourceUnavailable):
    """The bounded waiter queue is saturated."""


class ResourceScheduler:
    """One exclusive, thread-safe resource lease shared by indexing and WeChat turns."""

    _condition = threading.Condition()
    _lease: ResourceLease | None = None
    _waiters = 0
    _index_waiters = 0

    @classmethod
    def _expire_locked(cls) -> None:
        lease = cls._lease
        if lease is not None and lease.expires_at is not None \
                and lease.expires_at <= time.monotonic():
            cls._lease = None
            cls._condition.notify_all()

    @classmethod
    def acquire(cls, kind: str, owner: str, *, doc_id: int | None = None,
                wait_seconds: float = 0.0,
                ttl_seconds: float | None = None) -> ResourceLease:
        """Acquire the exclusive lease or raise a typed unavailable error.

        ``index`` requests may take a free lease even while model waiters are queued; model
        requests wait while any index request is queued. This gives a just-uploaded PDF priority
        over conversation messages without starving an already-running model.
        """
        if kind not in KINDS:
            raise ValueError("unknown resource kind")
        owner = str(owner or "").strip()[:160]
        if not owner:
            raise ValueError("resource owner is required")
        wait = max(0.0, float(wait_seconds))
        deadline = time.monotonic() + wait
        with cls._condition:
            while True:
                cls._expire_locked()
                if cls._lease is None and (kind == INDEX_KIND or cls._index_waiters == 0):
                    expires = None
                    if kind == MODEL_KIND:
                        ttl = Config.RESOURCE_LEASE_TTL_SECONDS if ttl_seconds is None \
                            else float(ttl_seconds)
                        if ttl <= 0:
                            raise ValueError("model lease ttl must be positive")
                        expires = time.monotonic() + ttl
                    cls._lease = ResourceLease(
                        lease_id=uuid.uuid4().hex, kind=kind, owner=owner,
                        doc_id=doc_id, created_at=time.monotonic(), expires_at=expires,
                    )
                    cls._condition.notify_all()
                    return cls._lease

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if kind == INDEX_KIND:
                        raise ResourceBusy("GPU 资源忙，索引任务稍后重试")
                    raise ResourceLeaseTimeout("等待 GPU 资源超时")
                limit = max(1, int(Config.RESOURCE_QUEUE_LIMIT))
                if cls._waiters >= limit:
                    raise ResourceQueueFull("GPU 资源等待队列已满")
                cls._waiters += 1
                if kind == INDEX_KIND:
                    cls._index_waiters += 1
                try:
                    cls._condition.wait(timeout=min(0.25, remaining))
                finally:
                    cls._waiters -= 1
                    if kind == INDEX_KIND:
                        cls._index_waiters -= 1

    @classmethod
    def release(cls, lease_id: str, owner: str | None = None) -> bool:
        """Release a lease; only the matching lease id (and owner, when supplied) succeeds."""
        with cls._condition:
            lease = cls._lease
            if lease is None or lease.lease_id != str(lease_id or ""):
                return False
            if owner is not None and lease.owner != str(owner):
                return False
            cls._lease = None
            cls._condition.notify_all()
            return True

    @classmethod
    @contextmanager
    def index_lease(cls, task_id: int, doc_id: int, *,
                    wait_seconds: float | None = None):
        """Hold the exclusive lease for image/PDF index work; always release on exit."""
        acquisition = cls.acquire(
            INDEX_KIND, f"index-task:{int(task_id)}", doc_id=int(doc_id),
            wait_seconds=(Config.RESOURCE_INDEX_WAIT_SECONDS
                          if wait_seconds is None else wait_seconds))
        try:
            yield acquisition
        finally:
            cls.release(acquisition.lease_id, acquisition.owner)

    @classmethod
    def status(cls) -> dict:
        """Current lease without owner identity; expired model leases are reclaimed first."""
        with cls._condition:
            cls._expire_locked()
            lease = cls._lease
            return {
                "busy": lease is not None,
                "lease": lease.as_dict() if lease is not None else None,
                "waiters": cls._waiters,
                "index_waiters": cls._index_waiters,
                "queue_limit": max(1, int(Config.RESOURCE_QUEUE_LIMIT)),
            }

    @classmethod
    def reset(cls) -> None:
        """Test/restart helper: drop the in-memory lease and wake waiters."""
        with cls._condition:
            cls._lease = None
            cls._condition.notify_all()
