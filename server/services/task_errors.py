"""持久化索引任务的异常类型。

放在独立模块里，避免 ``index_task`` 与 ``document_service`` 互相导入形成循环。
所有异常都是业务异常，接口层可以转换成统一 JSON；其中 ``TaskOwnershipLost``
表示当前执行代次已失去任务所有权，调用方必须停止写入和发布，不能把旧结果
写回任务或文档。
"""


class TaskError(RuntimeError):
    """任务模块的业务异常基类。"""


class QueueFullError(TaskError):
    """排队任务数达到容量上限，拒绝新的入队请求。"""


class TaskConflictError(TaskError):
    """同一文档已有未完成任务，或当前状态不允许该操作。"""


class TaskNotFoundError(TaskError):
    """任务或关联文档不存在。"""


class TaskOwnershipLost(TaskError):
    """租约已过期、代次已被接管或 worker 不匹配，当前执行者不得再写状态/发布。"""
