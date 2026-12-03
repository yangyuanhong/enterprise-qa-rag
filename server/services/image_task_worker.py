"""T27/T28/T29 生图任务后台轮询、原生图片优先投递与链接回退线程。

单进程部署：一个 daemon 线程按 ``IMAGE_TASK_POLL_SECONDS`` 推进 T27 任务，复用
``ImageGenerationService._poll`` 的期限/轮询预算；完成后先尝试一次原生图片
（``SendImgMsg``），只有提交前的确定性失败才回退到同聊天官方链接。图片提交结果
不明时只核对 type-3 出站回执，绝不改发链接。线程不在 ``create_app`` 中启动，只在
``app.run_server`` 中启动，测试可手动调用 ``run_once``。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime

from config import Config
from extensions import db
from models import IntegrationImageTask
from services.image_delivery import ImageDeliveryService
from services.image_generation import ImageGenerationService

logger = logging.getLogger(__name__)

_WORKER_LOCK = threading.Lock()
_WORKER: "ImageTaskWorker | None" = None


class ImageTaskWorker:
    def __init__(self, app, interval: float | None = None):
        self.app = app
        self.interval = max(
            1.0, float(interval if interval is not None
                       else Config.IMAGE_TASK_POLL_SECONDS))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="image-task-worker", daemon=True)
        self._thread.start()

    def stop(self, wait: bool = True) -> None:
        self._stop.set()
        thread = self._thread
        if thread and wait:
            thread.join(timeout=max(2.0, self.interval + 2.0))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with self.app.app_context():
                    try:
                        self.run_once()
                    finally:
                        db.session.remove()
            except Exception as exc:  # noqa: BLE001 不让后台线程退出
                # Do not log prompt/result content or tokens; type only.
                logger.warning("image task worker tick failed: %s",
                               type(exc).__name__)
            self._stop.wait(self.interval)

    def run_once(self) -> None:
        now = datetime.now()
        batch = int(Config.IMAGE_TASK_BATCH)

        # A row left in sending may have reached the native hook before a crash:
        # never resend it. A checking row had not been submitted yet, so it is
        # safe to move back to pending.
        stale = IntegrationImageTask.query.filter(
            IntegrationImageTask.delivery_state.in_(("sending", "checking"))
        ).order_by(IntegrationImageTask.id).limit(batch).all()
        for task in stale:
            ImageDeliveryService.recover_stale(task)

        # A preparing image never reached SendImgMsg; retry is safe. A sending
        # image is ambiguous and must only be receipt-checked, never resent.
        stale_images = IntegrationImageTask.query.filter(
            IntegrationImageTask.image_state.in_(("preparing", "sending"))
        ).order_by(IntegrationImageTask.id).limit(batch).all()
        for task in stale_images:
            ImageDeliveryService.recover_stale_image(task)

        tasks = IntegrationImageTask.query.filter(
            IntegrationImageTask.status.in_((
                IntegrationImageTask.STATUS_SUBMITTING,
                IntegrationImageTask.STATUS_QUEUED,
                IntegrationImageTask.STATUS_PROCESSING,
            )),
            IntegrationImageTask.next_poll_at <= now,
        ).order_by(
            IntegrationImageTask.next_poll_at,
            IntegrationImageTask.id,
        ).limit(batch).all()
        for task in tasks:
            ImageGenerationService.advance(task)

        # A crash can land after the image terminal state but before the link
        # state is settled.  Never let that row fall through to a link send.
        settled_images = IntegrationImageTask.query.filter(
            IntegrationImageTask.image_state.in_((
                "confirmed", "unconfirmed", "skipped",
            )),
            IntegrationImageTask.delivery_state == "pending",
        ).order_by(IntegrationImageTask.id).limit(batch).all()
        for task in settled_images:
            ImageDeliveryService.settle_image_link(task)

        image_tasks = IntegrationImageTask.query.filter(
            IntegrationImageTask.status == IntegrationImageTask.STATUS_COMPLETED,
            IntegrationImageTask.image_state.in_((
                "pending", "preparing", "sending",
            )),
            IntegrationImageTask.result_url != "",
        ).order_by(IntegrationImageTask.id).limit(batch).all()
        for task in image_tasks:
            ImageDeliveryService.deliver_image(task)

        completed = IntegrationImageTask.query.filter(
            IntegrationImageTask.status == IntegrationImageTask.STATUS_COMPLETED,
            IntegrationImageTask.delivery_state == "pending",
            IntegrationImageTask.image_state.in_(("failed", "disabled", "")),
            IntegrationImageTask.result_url != "",
        ).order_by(IntegrationImageTask.id).limit(batch).all()
        for task in completed:
            ImageDeliveryService.deliver(task)


def start_worker(app) -> bool:
    """Start the single process-local worker; never raise into server startup."""
    global _WORKER
    if not Config.IMAGE_TASK_WORKER_ENABLED:
        return False
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return True
        _WORKER = ImageTaskWorker(app)
        _WORKER.start()
    return True


def stop_worker(wait: bool = False) -> None:
    global _WORKER
    with _WORKER_LOCK:
        worker, _WORKER = _WORKER, None
    if worker is not None:
        worker.stop(wait=wait)
