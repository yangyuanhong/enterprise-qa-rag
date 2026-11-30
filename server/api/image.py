"""
图片访问接口：登录用户查看文档解析时导出的原图。

路径严格限制在 ``<UPLOAD_DIR>/images/<doc_id>/`` 内：先解析真实路径并校验其位于
对应文档目录内，再返回文件；越界、穿越或缺失一律 404，不泄露文件系统信息。
任何登录用户都能查看（个人知识库无文档级 ACL，见规划边界）。
"""
from flask import Blueprint, send_from_directory

from config import Config
from utils.decorators import login_required
from utils.response import error

import os

image_bp = Blueprint("image", __name__)


@image_bp.get("/<int:doc_id>/<path:filename>")
@login_required
def get_image(doc_id, filename):
    """返回文档导出的原图；只允许该文档目录内的普通文件。"""
    root = os.path.realpath(os.path.join(Config.IMAGE_DIR, str(doc_id)))
    # filename 由 <path:> 捕获，可能含子目录或 ..；用 realpath + commonpath 拒绝越界。
    try:
        candidate = os.path.realpath(os.path.join(root, filename))
    except (OSError, ValueError):
        return error("图片不存在", code=404, http_status=404)
    if os.path.commonpath([root, candidate]) != root:
        return error("图片不存在", code=404, http_status=404)
    if not os.path.isfile(candidate):
        return error("图片不存在", code=404, http_status=404)
    return send_from_directory(root, os.path.relpath(candidate, root))
