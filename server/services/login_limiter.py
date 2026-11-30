"""
登录防暴力破解：按账号与来源 IP 计数，窗口内连续失败达到上限后短时锁定。

计数保存在进程内存中（本系统为单进程部署）；进程重启后计数清零。锁定窗口本身
只有几分钟，重启清零是可接受的。阈值从 Config 实时读取，便于离线测试用 patch 覆盖。
"""
import threading
import time

from config import Config


class LoginRateLimiter:
    """线程安全的登录失败计数与短时锁定。

    ``record_failure`` / ``retry_after`` 从 ``Config`` 读取阈值
    （``LOGIN_MAX_FAILURES`` / ``LOGIN_WINDOW_SECONDS`` / ``LOGIN_LOCKOUT_SECONDS``）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    def retry_after(self, key: str) -> int | None:
        """返回还需等待的秒数（向上取整）；未锁定时返回 None。"""
        with self._lock:
            until = self._locked_until.get(key)
            if until is None:
                return None
            remaining = until - self._now()
            if remaining <= 0:
                self._locked_until.pop(key, None)
                return None
            return max(1, int(remaining) + 1)

    def record_failure(self, key: str) -> int:
        """记录一次失败，返回当前窗口内累计失败次数。

        达到 ``LOGIN_MAX_FAILURES`` 时进入锁定并清空计数，之后必须等待锁定结束。
        """
        now = self._now()
        with self._lock:
            cutoff = now - Config.LOGIN_WINDOW_SECONDS
            bucket = self._failures.setdefault(key, [])
            bucket = [t for t in bucket if t > cutoff]
            bucket.append(now)
            self._failures[key] = bucket
            count = len(bucket)
            if count >= Config.LOGIN_MAX_FAILURES:
                self._locked_until[key] = now + Config.LOGIN_LOCKOUT_SECONDS
                self._failures[key] = []
            return count

    def record_success(self, key: str) -> None:
        """登录成功后清除该 key 的失败计数与锁定。"""
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


# 模块级单例：登录接口与离线测试共用；测试可在 setUp 里清空其内部状态。
login_limiter = LoginRateLimiter()
