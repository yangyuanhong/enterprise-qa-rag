"""索引任务查询与人工重试接口（仅管理员）。

Web 文档页通过这些接口查看任务代次、尝试次数、租约/心跳和失败原因；
失败任务的重试会创建一条新的持久化任务，旧任务记录保留供排查。
"""
from flask import Blueprint, request

from models import IndexTask
from services.index_task import IndexTaskService
from services.task_errors import (
    QueueFullError,
    TaskConflictError,
    TaskError,
    TaskNotFoundError,
)
from utils.decorators import admin_required
from utils.response import clamp_page, error, page_data, success

index_task_bp = Blueprint("index_task", __name__)

_TASK_STATUSES = set(IndexTask.ACTIVE_STATUSES) | set(IndexTask.TERMINAL_STATUSES)


@index_task_bp.get("")
@admin_required
def list_tasks():
    """分页查询任务；可按 doc_id、status 筛选，默认按任务 ID 倒序。"""
    page, size = clamp_page(request.args.get("page", 1, type=int),
                            request.args.get("size", 20, type=int),
                            default_size=20, max_size=100)
    doc_id = request.args.get("doc_id", type=int)
    status = (request.args.get("status") or "").strip()

    query = IndexTask.query
    if doc_id:
        query = query.filter(IndexTask.doc_id == doc_id)
    if status:
        if status not in _TASK_STATUSES:
            return error("任务状态不合法")
        query = query.filter(IndexTask.status == status)
    pagination = query.order_by(IndexTask.id.desc()).paginate(
        page=page, per_page=size, error_out=False)
    return success(page_data(
        [task.to_dict() for task in pagination.items],
        pagination.total, page, size))


@index_task_bp.get("/<int:task_id>")
@admin_required
def get_task(task_id: int):
    """查询单个任务的完整状态，包括尝试次数、代次和租约时间。"""
    task = IndexTask.query.filter_by(id=task_id).first()
    if task is None:
        return error("任务不存在")
    return success(task.to_dict())


@index_task_bp.post("/<int:task_id>/retry")
@admin_required
def retry_task(task_id: int):
    """人工重试终态任务：创建新任务，尝试次数从 0 开始。"""
    try:
        task = IndexTaskService.retry(task_id)
    except TaskNotFoundError as exc:
        return error(str(exc))
    except TaskConflictError as exc:
        return error(str(exc))
    except QueueFullError as exc:
        return error(str(exc))
    except TaskError as exc:
        return error(str(exc))
    return success(task.to_dict(), f"已重新加入处理队列（任务 #{task.id}）")
