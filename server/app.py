"""
应用入口：创建 Flask 应用、注册扩展和蓝图。
启动：uv run python app.py，默认监听 http://127.0.0.1:5000
"""
import os
from typing import cast

from flask import Flask
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
from werkzeug.exceptions import HTTPException

from api import register_blueprints
from config import Config
from extensions import db
from utils.logging import configure_logging
from utils.response import error
from utils.text_splitter import SplitConfig


def create_app() -> Flask:
    """
    应用工厂函数

    :return: 配置完成的 Flask应用
    """
    app = Flask(__name__)
    app.config.from_object(Config)
    # 中文JSON不转义
    cast(DefaultJSONProvider, app.json).ensure_ascii = False
    # 统一日志：级别、格式、按天滚动写文件（幂等，见 utils/logging.py）。
    configure_logging()

    # T08：生产部署安全前置校验（默认密钥、debug、Web 来源），不满足直接阻止启动。
    Config.validate_security()
    # 启动时校验正文/表格切分参数，长度或重叠非法直接报错，避免带着错误配置入库
    SplitConfig.from_config(Config)
    # T05：租约/心跳/容量/重试配置非法时直接阻止启动，避免执行器互相接管。
    from services.index_task import IndexTaskService
    IndexTaskService.validate_config()
    # T09：集成开启时凭据文件必须存在且结构合法，配置错误直接阻止启动。
    from services.integration_auth import IntegrationAuthService
    IntegrationAuthService.validate_config()

    os.makedirs(Config.UPLOAD_DIR, exist_ok=True)

    db.init_app(app)
    # 开发环境未配置 WEB_ORIGINS 时前端走 Vite 代理，放开 /api 跨域方便调试；
    # 生产环境由 validate_security 强制要求明确来源，禁止 *。
    origins = Config.web_origins_list() or ["*"]
    CORS(app, resources={r"/api/*": {"origins": origins}})
    register_blueprints(app)
    register_error_handlers(app)

    @app.get("/api/health")
    def health():
        """健康检查接口。"""
        return {"status": "ok"}

    return app


def register_error_handlers(app: Flask) -> None:
    """
    注册全局异常处理，所有错误都返回统一 JSON 格式。

    :param app: Flask 应用
    """

    @app.errorhandler(HTTPException)
    def handle_http_error(e: HTTPException):
        """处理 404、405、413 等 HTTP 异常。"""
        if e.code == 413:
            limit_mb = Config.MAX_CONTENT_LENGTH / (1024 * 1024)
            msg = f"文件大小超过限制：最大 {limit_mb:g}MB"
        else:
            msg = e.description
        return error(msg, code=e.code, http_status=e.code)

    @app.errorhandler(Exception)
    def handle_exception(e: Exception):
        """处理未捕获的异常：回滚事务，详情进日志，响应不泄露内部信息。"""
        db.session.rollback()
        # 详情（含堆栈）写入日志，供运维排查；客户端只收到通用提示。
        app.logger.exception("未捕获的服务器内部错误")
        return error("服务器内部错误，请稍后重试", code=500, http_status=500)


finalApp = create_app()


def run_server(app: Flask = finalApp) -> None:
    """
    以单进程 waitress 启动服务，并保留索引任务执行器的完整生命周期。

    受单执行器约束不能用多 worker；waitress 在单进程内用多线程处理请求，
    比 Werkzeug 开发服务器更适合长期运行。执行器在服务前恢复并启动，
    服务停止后关闭执行器（等待当前任务收尾）。
    """
    # T05：恢复 MySQL 中 queued/中断的任务，并启动唯一执行器。
    # 不放在 create_app 中，避免脚本/测试仅创建应用就后台改数据或抢任务。
    from services.index_task import recover_and_start, stop_worker

    if not recover_and_start(app):
        if Config.INDEX_TASK_WORKER_ENABLED:
            raise SystemExit("索引任务执行器启动失败：另一个执行器正在运行或执行器锁不可用")
        # 显式关闭执行器时仍允许提供只读/人工管理页面。

    # T28：单进程后台推进 T27 生图任务，并在已完成私聊任务上做 at-most-once
    # 官方链接投递。线程只在真实服务启动时存在；create_app/测试不会启动它。
    from services.image_task_worker import start_worker as start_image_worker
    from services.image_task_worker import stop_worker as stop_image_worker
    try:
        start_image_worker(app)
    except Exception as exc:  # noqa: BLE001 生图后台不是启动硬依赖
        app.logger.warning("生图后台线程启动失败：%s", type(exc).__name__)
    try:
        # 单执行器部署：waitress 单进程多线程，不产生第二个执行器；
        # 流式问答期间其它请求仍能被其它线程处理。
        from waitress import serve
        serve(app, host=Config.APP_HOST, port=Config.APP_PORT,
              threads=Config.WAITRESS_THREADS)
    finally:
        stop_image_worker(wait=True)
        stop_worker(wait=True)


if __name__ == "__main__":
    run_server()
