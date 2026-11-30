"""
会话生成状态注册表：限制同会话并发，并协调取消与删除。

设计要点：

* 本项目是单进程业务服务（见规划与 T05），内存注册表就是权威并发锁；
  ``acquire`` 成功表示本进程内该会话没有其它生成在跑，失败则拒绝新的提问。
* ``cancelled`` 是协作式取消标记：生成循环在 token 边界检查它，删除/取消接口
  只会置位标记并（如消息已落库）立即把 generating 消息改成 cancelled，不会去
  强杀正在阻塞在模型调用上的线程——单进程服务无法安全中止一个阻塞的 Ollama 调用。
* 进程崩溃后注册表自然清空，数据库里残留的 generating 消息在读取历史时按
  ``failed`` 归一化（见 ``api.chat.list_messages``），不会永远显示“生成中”。
"""
import threading


class ChatGeneration:
    """一次进行中的回答生成。"""

    def __init__(self, session_id: int):
        self.session_id = session_id
        # 助手消息在生成开始时落库后才写入；取消接口据此立即改状态。
        self.message_id: int | None = None
        self.cancelled = False


class ChatGenerationRegistry:
    """进程内会话生成注册表，用锁保证并发安全。"""

    _lock = threading.RLock()
    _active: dict[int, ChatGeneration] = {}

    @classmethod
    def acquire(cls, session_id: int) -> ChatGeneration | None:
        """尝试占用会话的生成槽；已有生成在跑时返回 None。"""
        with cls._lock:
            if session_id in cls._active:
                return None
            generation = ChatGeneration(session_id)
            cls._active[session_id] = generation
            return generation

    @classmethod
    def get(cls, session_id: int) -> ChatGeneration | None:
        """读取会话当前的生成对象，无则返回 None。"""
        with cls._lock:
            return cls._active.get(session_id)

    @classmethod
    def is_generating(cls, session_id: int) -> bool:
        """会话是否正在生成。"""
        with cls._lock:
            return session_id in cls._active

    @classmethod
    def cancel(cls, session_id: int) -> bool:
        """标记取消；返回是否有进行中的生成。"""
        with cls._lock:
            generation = cls._active.get(session_id)
            if generation is None:
                return False
            generation.cancelled = True
            return True

    @classmethod
    def release(cls, session_id: int) -> None:
        """释放会话的生成槽（幂等）。"""
        with cls._lock:
            cls._active.pop(session_id, None)

    @classmethod
    def active_ids(cls) -> set[tuple[int, int]]:
        """返回仍在进行中的 (session_id, message_id) 集合，用于 stale 判定。"""
        with cls._lock:
            return {(gen.session_id, gen.message_id)
                    for gen in cls._active.values()
                    if gen.message_id is not None}
