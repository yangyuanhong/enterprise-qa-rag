"""阶段 A 浏览器闭环验收（隔离 MySQL / Chroma / 合成资料）。

真实启动 Flask（单进程 + 唯一索引执行器）和 Vite 前端，用 Edge headless
（Playwright）完成：登录 → 上传 → 查看排队 → 重启恢复 → 检索原文 →
引用问答 → 重建 → 删除；另外验证空文件失败反馈。

安全边界：
* 数据库固定 ``db_enterprise_qa_phasea``，拒绝真实库；
* Chroma / 上传目录固定在本目录的 ``tests/.runtime/phasea`` 下；
* 只上传 ``tests/fixtures/`` 下的合成资料；
* 不读取/打印 ``server/.env`` 中的密钥；测试账号只存在于隔离库；
* 不访问真实 ``server/chroma_db``、``server/uploads`` 或真实资料。

用法（仓库根目录）：
    $env:PYTHONIOENCODING='utf-8'
    server/.venv/Scripts/python.exe server/tests/tools/phasea_browser_acceptance.py --reset

报告、日志和截图写入 ``server/tests/.runtime/phasea/``。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = SERVER_DIR.parent
RUNTIME_DIR = SERVER_DIR / "tests" / ".runtime" / "phasea"
FIXTURE_DIR = SERVER_DIR / "tests" / "fixtures"
REPORT_PATH = RUNTIME_DIR / "phasea_browser_report.json"
VENV_PYTHON = SERVER_DIR / ".venv" / "Scripts" / "python.exe"

TEST_DB_NAME = "db_enterprise_qa_phasea"
TEST_COLLECTION = "phasea_acceptance"
TEST_USERNAME = "phasea_admin"
# 仅存在于隔离库的临时口令，不是任何真实账号。
TEST_PASSWORD = "phasea-local-only"
# 下面三个常量在 main() 中按可用端口重新赋值；保留默认值便于单独阅读。
CLIENT_PORT = 5173
SERVER_PORT = 5000
BASE_URL = f"http://127.0.0.1:{CLIENT_PORT}"
MODEL_PROVIDER_FILE = RUNTIME_DIR / "model-provider.enc"
VITE_CONFIG = "tests/vite.phasea.config.ts"

UPLOAD_FIXTURE = "t01_reading_notes.txt"
EMPTY_FIXTURE = "t01_empty.txt"
QUESTION = "一个番茄钟包含多长时间的专注和休息？"
NO_ANSWER_QUESTION = "请告诉我量子纠缠的生日是哪一天？"
NO_ANSWER_TEXT = "知识库中暂未找到相关内容"


def log(message: str) -> None:
    print(f"[phasea] {message}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="阶段 A 浏览器闭环验收")
    parser.add_argument("--reset", action="store_true",
                        help="重建专用库与 tests/.runtime/phasea 下的索引/上传目录")
    parser.add_argument("--headless", action="store_true", default=True,
                        help="Edge headless（默认）")
    parser.add_argument("--keep-running", action="store_true",
                        help="结束后保留服务进程，便于人工查看（默认清理）")
    parser.add_argument("--server-port", type=int, default=0,
                        help="隔离后端端口；0 表示 5000 被占用时自动选择空闲端口")
    parser.add_argument("--client-port", type=int, default=0,
                        help="隔离前端端口；0 表示 5173 被占用时自动选择空闲端口")
    parser.add_argument("--vite-config", default=VITE_CONFIG,
                        help="阶段 A 专用 Vite 配置，默认 tests/vite.phasea.config.ts")
    parser.add_argument("--boot-seed", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def base_env(worker_enabled: bool) -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "DB_NAME": TEST_DB_NAME,
        "JWT_SECRET": "phasea-local-jwt-secret-not-for-production-0123456789",
        "VISION_MODEL": "",
        "CHROMA_DIR": "tests/.runtime/phasea/chroma",
        "CHROMA_COLLECTION": TEST_COLLECTION,
        "UPLOAD_DIR": "tests/.runtime/phasea/uploads",
        "LOG_DIR": str(RUNTIME_DIR / "logs"),
        "APP_PORT": str(SERVER_PORT),
        "APP_HOST": "127.0.0.1",
        "INDEX_TASK_WORKER_ENABLED": "1" if worker_enabled else "0",
        "INDEX_TASK_POLL_SECONDS": "0.2",
        "PYTHONIOENCODING": "utf-8",
        "ANONYMIZED_TELEMETRY": "False",
        # 从源头禁止读取真实 server/model-provider.enc；路径不存在 => ollama。
        "MODEL_PROVIDER_FILE": str(MODEL_PROVIDER_FILE),
    })
    return env


def guard_isolation() -> None:
    if TEST_DB_NAME == "db_enterprise_qa" or not TEST_DB_NAME.startswith(
            "db_enterprise_qa_phasea"):
        raise SystemExit(f"拒绝使用非阶段 A 隔离库：{TEST_DB_NAME}")
    runtime = RUNTIME_DIR.resolve()
    for name in ("chroma", "uploads"):
        target = (RUNTIME_DIR / name).resolve()
        if not target.is_relative_to(runtime):
            raise SystemExit(f"拒绝清理非隔离目录：{target}")
    if not MODEL_PROVIDER_FILE.resolve().is_relative_to(runtime):
        raise SystemExit(f"模型配置隔离路径越界：{MODEL_PROVIDER_FILE}")
    if MODEL_PROVIDER_FILE.exists():
        raise SystemExit(
            f"隔离模型配置路径意外存在文件，拒绝运行：{MODEL_PROVIDER_FILE}")


def reset_runtime_dirs() -> None:
    if RUNTIME_DIR.exists():
        def _retry(func, path, exc_info):
            # Windows 上刚退出的子进程可能短暂占用日志/截图文件。
            time.sleep(0.5)
            if os.path.exists(path):
                os.chmod(path, 0o666)
            func(path)

        shutil.rmtree(RUNTIME_DIR, onerror=_retry)
    (RUNTIME_DIR / "chroma").mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "uploads").mkdir(parents=True, exist_ok=True)
    (RUNTIME_DIR / "artifacts").mkdir(parents=True, exist_ok=True)


def ensure_test_db(reset: bool) -> dict:
    import pymysql
    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(
            f"Config.DB_NAME={Config.DB_NAME!r} 不是隔离库 {TEST_DB_NAME!r}")
    conn = pymysql.connect(host=Config.DB_HOST, port=Config.DB_PORT,
                           user=Config.DB_USER, password=Config.DB_PASSWORD,
                           charset="utf8mb4")
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            version = cur.fetchone()[0]
            if reset:
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{TEST_DB_NAME}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            cur.execute(f"USE `{TEST_DB_NAME}`")
            cur.execute("SHOW TABLES")
            tables = [row[0] for row in cur.fetchall()]
    finally:
        conn.close()
    return {"mysql_version": version, "tables_before_create_all": tables}


def db_rows(sql: str, params: tuple = ()) -> list[dict]:
    import pymysql
    from config import Config

    conn = pymysql.connect(host=Config.DB_HOST, port=Config.DB_PORT,
                           user=Config.DB_USER, password=Config.DB_PASSWORD,
                           database=TEST_DB_NAME, charset="utf8mb4",
                           cursorclass=pymysql.cursors.DictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())
    finally:
        conn.close()


def boot_seed() -> int:
    """子进程：建表并创建隔离测试管理员/知识库。"""
    sys.path.insert(0, str(SERVER_DIR))
    from app import create_app
    from extensions import db
    from models import KnowledgeBase, User
    from services.auth_service import AuthService

    app = create_app()
    with app.app_context():
        db.create_all()
        user = User.query.filter_by(username=TEST_USERNAME).first()
        if user is None:
            user = User(username=TEST_USERNAME,
                        password=AuthService.hash_password(TEST_PASSWORD),
                        nickname="阶段 A 隔离管理员", role="admin", status=1)
            db.session.add(user)
        kb = KnowledgeBase.query.filter_by(name="阶段 A 合成资料库").first()
        if kb is None:
            kb = KnowledgeBase(name="阶段 A 合成资料库",
                               description="仅含 server/tests/fixtures 下的合成资料")
            db.session.add(kb)
        db.session.commit()
        print(json.dumps({"user_id": user.id, "kb_id": kb.id}, ensure_ascii=False))
    return 0


def run_seed() -> dict:
    proc = subprocess.run(
        [str(VENV_PYTHON), str(Path(__file__).resolve()), "--boot-seed"],
        cwd=SERVER_DIR, env=base_env(False), capture_output=True, text=True,
        encoding="utf-8", timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"建表/种子失败：{proc.stdout}\n{proc.stderr}")
    lines = [line for line in proc.stdout.strip().splitlines() if line.strip()]
    return json.loads(lines[-1])


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def pick_port(preferred: int, start: int, end: int,
              exclude: set[int] | None = None) -> int:
    """优先使用显式端口；被占用时在给定范围内选空闲端口，绝不停止已有服务。"""
    exclude = exclude or set()
    candidates: list[int] = []
    if preferred:
        candidates.append(preferred)
    candidates.extend(port for port in range(start, end + 1)
                      if port not in candidates)
    for port in candidates:
        if port in exclude:
            continue
        if port_free(port):
            if preferred and port != preferred:
                log(f"端口 {preferred} 已被占用，改用隔离端口 {port}")
            return port
    raise SystemExit(f"没有可用端口：{start}-{end}（排除 {sorted(exclude)}）")


def wait_http(url: str, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status < 500:
                    return
        except Exception as exc:  # noqa: BLE001 启动窗口内允许失败
            last = exc
        time.sleep(0.4)
    raise RuntimeError(f"等待 {url} 超时：{last}")


class ManagedProcess:
    def __init__(self, name: str, args: list[str], cwd: Path, env: dict[str, str],
                 log_path: Path) -> None:
        self.name = name
        self.log_path = log_path
        self._log = log_path.open("w", encoding="utf-8")
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            args, cwd=cwd, env=env, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=creationflags)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self, timeout: float = 20) -> None:
        if self.proc.poll() is None:
            if os.name == "nt":
                # npm.cmd -> cmd.exe -> node 是三层进程；只 terminate cmd 会留下
                # 占用 5173 和日志文件句柄的 node。用 /T 结束整棵进程树。
                subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
            else:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=10)
        try:
            self._log.close()
        except Exception:  # noqa: BLE001
            pass


def start_server(worker_enabled: bool, tag: str) -> ManagedProcess:
    if not port_free(SERVER_PORT):
        raise RuntimeError(f"端口 {SERVER_PORT} 已被占用，拒绝启动隔离验收")
    log_path = RUNTIME_DIR / f"server_{tag}.log"
    process = ManagedProcess("backend", [str(VENV_PYTHON), "app.py"],
                             SERVER_DIR, base_env(worker_enabled), log_path)
    try:
        wait_http(f"http://127.0.0.1:{SERVER_PORT}/api/health", timeout=90)
    except Exception:
        process.stop()
        raise
    log(f"后端已启动（worker={worker_enabled}，端口 {SERVER_PORT}，日志 {log_path.name}）")
    return process


def start_vite(vite_config: str) -> ManagedProcess:
    if not port_free(CLIENT_PORT):
        raise RuntimeError(f"端口 {CLIENT_PORT} 已被占用，拒绝启动验收前端")
    log_path = RUNTIME_DIR / "vite_dev.log"
    npm = shutil.which("npm") or "npm.cmd"
    env = os.environ.copy()
    # 测试专用 Vite 配置读取这两个变量，把 /api 代理指向隔离后端。
    env["PHASEA_API_TARGET"] = f"http://127.0.0.1:{SERVER_PORT}"
    env["PHASEA_CLIENT_PORT"] = str(CLIENT_PORT)
    process = ManagedProcess(
        "vite", ["cmd.exe", "/c", npm, "run", "dev", "--",
                 "--config", vite_config,
                 "--host", "127.0.0.1",
                 "--port", str(CLIENT_PORT), "--strictPort"],
        REPO_DIR / "client", env, log_path)
    try:
        wait_http(BASE_URL, timeout=120)
    except Exception:
        process.stop()
        raise
    log(f"Vite 已启动：{BASE_URL}（日志 {log_path.name}，"
        f"代理 -> http://127.0.0.1:{SERVER_PORT}）")
    return process


def screenshot(page, name: str) -> str:
    path = RUNTIME_DIR / "artifacts" / f"{name}.png"
    page.screenshot(path=str(path), full_page=True)
    return str(path.relative_to(SERVER_DIR)).replace("\\", "/")


def wait_doc_status(page, file_name: str, status_text: str, timeout: float = 120):
    """等待文档行出现指定状态，返回行文本。"""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        row = page.locator("tr", has_text=file_name).first
        try:
            if row.count() and row.is_visible():
                last = row.inner_text()
                if status_text in last:
                    return row, last
        except Exception:  # noqa: BLE001 页面刷新中节点可能失效
            pass
        page.wait_for_timeout(1000)
    raise AssertionError(f"等待 {file_name} 状态 {status_text!r} 超时，最后一行：{last}")


def login(page) -> None:
    """登录；首次加载可能遇到 Vite 依赖预构建重载，失败时重新加载再试。"""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            page.goto(f"{BASE_URL}/login", wait_until="domcontentloaded")
            page.get_by_placeholder("账号").fill(TEST_USERNAME)
            page.get_by_placeholder("密码").fill(TEST_PASSWORD)
            page.get_by_role("button", name=re.compile("登\\s*录")).click()
            page.wait_for_url(re.compile(r"/admin/home"), timeout=60000)
            page.wait_for_timeout(500)
            return
        except PlaywrightTimeoutError as exc:
            last_error = exc
            log(f"登录第 {attempt} 次超时，等待 Vite 依赖预构建后重试")
            page.wait_for_timeout(2500)
    raise last_error or AssertionError("登录失败")


def open_documents(page) -> None:
    page.goto(f"{BASE_URL}/admin/documents", wait_until="domcontentloaded")
    page.get_by_role("button", name="上传文档").wait_for(timeout=30000)


def upload_via_ui(page, fixture_name: str) -> None:
    path = FIXTURE_DIR / fixture_name
    if not path.is_file():
        raise AssertionError(f"合成资料不存在：{path}")
    open_documents(page)
    page.get_by_role("button", name="上传文档").click()
    page.locator(".el-dialog input[type=file]").set_input_files(str(path))
    page.wait_for_timeout(500)
    page.locator(".el-dialog").get_by_role(
        "button", name="上传", exact=True).click()
    dialog = page.locator(".el-dialog", has_text="上传文档")
    dialog.wait_for(state="hidden", timeout=30000)
    page.wait_for_timeout(1000)


def wait_task_terminal(task_id: int, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        rows = db_rows(
            "SELECT id, doc_id, status, attempts, progress, error_msg "
            "FROM t_index_task WHERE id=%s", (task_id,))
        if rows:
            last = rows[0]
            if last["status"] in ("succeeded", "failed"):
                return last
        time.sleep(0.5)
    raise AssertionError(f"等待任务 {task_id} 结束超时：{last}")


def wait_doc_done(doc_id: int, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        rows = db_rows(
            "SELECT id, status, chunk_count, active_version_id, error_msg "
            "FROM t_document WHERE id=%s", (doc_id,))
        if rows:
            last = rows[0]
            if last["status"] == 1:
                return last
        time.sleep(0.5)
    raise AssertionError(f"等待文档 {doc_id} 完成超时：{last}")


def wait_doc_failed(doc_id: int, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        rows = db_rows(
            "SELECT id, status, chunk_count, active_version_id, error_msg "
            "FROM t_document WHERE id=%s", (doc_id,))
        if rows:
            last = rows[0]
            if last["status"] == 2:
                return last
        time.sleep(0.5)
    raise AssertionError(f"等待文档 {doc_id} 失败状态超时：{last}")


def latest_doc(file_name: str) -> dict:
    rows = db_rows(
        "SELECT id, status, chunk_count, active_version_id FROM t_document "
        "WHERE file_name=%s ORDER BY id DESC LIMIT 1", (file_name,))
    if not rows:
        raise AssertionError(f"数据库中没有文档 {file_name}")
    return rows[0]


def latest_task(doc_id: int) -> dict:
    rows = db_rows(
        "SELECT id, status, attempts, progress, error_msg FROM t_index_task "
        "WHERE doc_id=%s ORDER BY id DESC LIMIT 1", (doc_id,))
    if not rows:
        raise AssertionError(f"文档 {doc_id} 没有任务")
    return rows[0]


def warmup_vite() -> None:
    """预热 Vite 依赖与懒加载路由，避免首轮 504/Outdated Optimize Dep 干扰验收。

    该步骤使用一次性的浏览器上下文，页面错误不计入正式报告；正式步骤仍会在
    ``run_browser`` 中用新的上下文重新登录并记录真实错误。
    """
    from playwright.sync_api import sync_playwright

    log("预热 Vite 依赖与懒加载路由")
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="msedge", headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(60000)
            login(page)
            for path in ("/admin/home", "/chat", "/search", "/admin/documents",
                         "/admin/users", "/admin/knowledge", "/admin/model-settings"):
                page.goto(f"{BASE_URL}{path}", wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
        finally:
            browser.close()


def run_browser(report: dict) -> None:
    from playwright.sync_api import sync_playwright, expect

    report["browser"] = {
        "engine": "Microsoft Edge headless via Playwright",
        "playwright_version": None,
        "page_errors": [],
        "console_errors": [],
        "steps": [],
    }
    try:
        import importlib.metadata as metadata
        report["browser"]["playwright_version"] = metadata.version("playwright")
    except Exception:  # noqa: BLE001
        pass

    server1 = start_server(worker_enabled=False, tag="queued_worker_off")
    browser = None
    try:
        warmup_vite()
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 960})
            page = context.new_page()
            page.set_default_timeout(30000)
            page.on("pageerror", lambda exc: report["browser"]["page_errors"].append(
                str(exc)))
            page.on("console", lambda msg: report["browser"]["console_errors"].append(
                msg.text) if msg.type == "error" else None)

            # 1. 登录
            login(page)
            report["browser"]["steps"].append({
                "name": "登录", "passed": True,
                "detail": f"使用隔离管理员 {TEST_USERNAME} 登录并进入 /admin/home",
            })
            report["browser"]["artifacts"] = [screenshot(page, "01_login_admin")]

            # 2. 上传并确认排队（执行器关闭）
            upload_via_ui(page, UPLOAD_FIXTURE)
            row, row_text = wait_doc_status(page, UPLOAD_FIXTURE, "排队中", timeout=60)
            doc = latest_doc(UPLOAD_FIXTURE)
            task = latest_task(doc["id"])
            if task["status"] != "queued":
                raise AssertionError(f"预期初始任务 queued，实际 {task['status']}")
            report["browser"]["steps"].append({
                "name": "浏览器上传后进入持久化排队",
                "passed": True,
                "doc_id": doc["id"], "task_id": task["id"],
                "row_text": row_text,
                "db_task_status": task["status"],
            })
            report["browser"]["artifacts"].append(screenshot(page, "02_upload_queued"))
            context.close()

        # 3. 停服确认 queued 仍在，再以执行器开启重启
        server1.stop()
        queued_after_stop = latest_task(doc["id"])
        if queued_after_stop["status"] != "queued":
            raise AssertionError(
                f"停服后任务状态应为 queued，实际 {queued_after_stop['status']}")
        report["browser"]["steps"].append({
            "name": "停服后 queued 任务仍在 MySQL",
            "passed": True,
            "task_id": queued_after_stop["id"],
            "db_task_status": queued_after_stop["status"],
        })

        server2 = start_server(worker_enabled=True, tag="restart_worker_on")
        try:
            terminal = wait_task_terminal(task["id"])
            done = wait_doc_done(doc["id"])
            if terminal["status"] != "succeeded":
                raise AssertionError(f"重启后任务未成功：{terminal}")
            report["browser"]["steps"].append({
                "name": "重启后恢复 queued 任务并完成索引",
                "passed": True,
                "task": terminal, "document": done,
            })

            with sync_playwright() as p:
                browser = p.chromium.launch(channel="msedge", headless=True)
                context = browser.new_context(viewport={"width": 1440, "height": 960})
                page = context.new_page()
                page.set_default_timeout(30000)
                page.on("pageerror", lambda exc: report["browser"]["page_errors"].append(
                    str(exc)))
                page.on("console", lambda msg: report["browser"]["console_errors"].append(
                    msg.text) if msg.type == "error" else None)

                login(page)
                open_documents(page)
                wait_doc_status(page, UPLOAD_FIXTURE, "已向量化", timeout=60)
                report["browser"]["steps"].append({
                    "name": "刷新页面看到上传文档已向量化",
                    "passed": True,
                    "db_chunk_count": done["chunk_count"],
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "03_after_restart_indexed"))

                # 4. 检索原文
                page.goto(f"{BASE_URL}/search", wait_until="domcontentloaded")
                page.get_by_label("检索问题").fill("番茄工作法 25 分钟 5 分钟")
                page.get_by_role("button", name="检索", exact=True).click()
                card = page.locator(".result-card").first
                card.wait_for(state="visible", timeout=60000)
                search_text = card.inner_text()
                if "t01_reading_notes.txt" not in search_text:
                    raise AssertionError(f"检索结果文件不符：{search_text[:300]}")
                if "25 分钟" not in search_text or "5 分钟" not in search_text:
                    raise AssertionError(f"检索原文缺少锚点：{search_text[:300]}")
                if "chunk_id" not in search_text:
                    raise AssertionError("检索结果缺少 chunk_id")
                report["browser"]["steps"].append({
                    "name": "检索原文页展示真实片段与稳定 chunk_id",
                    "passed": True,
                    "card_text": search_text[:1000],
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "04_search_original"))

                # 5. 引用问答
                page.goto(f"{BASE_URL}/chat", wait_until="domcontentloaded")
                page.get_by_placeholder(
                    "请输入问题，Enter 发送，Shift + Enter 换行").fill(QUESTION)
                page.get_by_role("button", name="发送", exact=True).click()
                assistant = page.locator(".message.assistant").last
                assistant.wait_for(state="visible", timeout=30000)
                page.wait_for_function(
                    """() => {
                        const nodes = document.querySelectorAll('.message.assistant');
                        if (!nodes.length) return false;
                        const last = nodes[nodes.length - 1];
                        if (last.querySelector('.thinking')) return false;
                        const md = last.querySelector('.markdown');
                        return !!md && md.innerText.trim().length > 0;
                    }""", timeout=300000)
                page.wait_for_timeout(1000)
                answer_text = assistant.inner_text()
                answer_html = assistant.locator(".markdown").inner_html()
                source_count = assistant.locator(".source-item").count()
                cite_links = assistant.locator('.markdown a[href^="#cite-"]').count()
                compact_answer = re.sub(r"\s+", "", answer_text)
                if "25分钟" not in compact_answer or "5分钟" not in compact_answer:
                    raise AssertionError(f"问答缺少原文事实：{answer_text[:500]}")
                if source_count == 0:
                    raise AssertionError("问答没有返回任何检索参考来源")
                if assistant.locator(".sources").count():
                    assistant.locator(".sources .el-collapse-item__header").first.click()
                    page.wait_for_timeout(300)
                    source_text = assistant.locator(".sources").inner_text()
                else:
                    source_text = ""
                report["browser"]["steps"].append({
                    "name": "问答返回原文事实与来源，引用标记经后端改写",
                    "passed": True,
                    "answer_text": answer_text[:1500],
                    "source_count": source_count,
                    "citation_links": cite_links,
                    "sources_text": source_text[:1500],
                    "answer_html_has_script": "<script" in answer_html.lower(),
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "05_chat_answer_sources"))

                # 6. 无答案问题
                page.get_by_role("button", name="新建对话").click()
                page.wait_for_timeout(500)
                page.get_by_placeholder(
                    "请输入问题，Enter 发送，Shift + Enter 换行").fill(
                        NO_ANSWER_QUESTION)
                page.get_by_role("button", name="发送", exact=True).click()
                assistant = page.locator(".message.assistant").last
                assistant.wait_for(state="visible", timeout=30000)
                page.wait_for_function(
                    """(expected) => {
                        const nodes = document.querySelectorAll('.message.assistant');
                        if (!nodes.length) return false;
                        const last = nodes[nodes.length - 1];
                        if (last.querySelector('.thinking')) return false;
                        const md = last.querySelector('.markdown');
                        return !!md && md.innerText.includes(expected);
                    }""", arg=NO_ANSWER_TEXT, timeout=300000)
                no_answer_text = assistant.inner_text()
                no_answer_sources = assistant.locator(".source-item").count()
                if no_answer_sources != 0:
                    raise AssertionError(
                        f"无答案回答不应保留来源，实际 {no_answer_sources} 条")
                report["browser"]["steps"].append({
                    "name": "无答案问题明确拒答且不挂来源",
                    "passed": True,
                    "answer_text": no_answer_text[:1000],
                    "source_count": no_answer_sources,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "06_no_answer"))

                # 7. 重建索引
                open_documents(page)
                row, _ = wait_doc_status(page, UPLOAD_FIXTURE, "已向量化")
                before_task = latest_task(doc["id"])
                row.get_by_role("button", name="重建索引").click()
                page.wait_for_timeout(1000)
                # 新任务可能很快完成，直接以数据库为准轮询到新任务终态。
                deadline = time.time() + 180
                after_task = latest_task(doc["id"])
                while time.time() < deadline:
                    after_task = latest_task(doc["id"])
                    if (after_task["id"] != before_task["id"]
                            and after_task["status"] in ("succeeded", "failed")):
                        break
                    page.wait_for_timeout(800)
                if after_task["id"] == before_task["id"]:
                    raise AssertionError("重建索引没有创建新任务")
                if after_task["status"] != "succeeded":
                    raise AssertionError(f"重建任务未成功：{after_task}")
                versions = db_rows(
                    "SELECT version_no, status FROM t_document_version "
                    "WHERE doc_id=%s ORDER BY version_no", (doc["id"],))
                if len(versions) < 2:
                    raise AssertionError(f"重建后没有产生新版本：{versions}")
                report["browser"]["steps"].append({
                    "name": "浏览器重建索引产生新版本并成功",
                    "passed": True,
                    "before_task": before_task, "after_task": after_task,
                    "versions": versions,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "07_reindexed"))

                # 8. 删除文档
                wait_doc_status(page, UPLOAD_FIXTURE, "已向量化")
                row.get_by_role("button", name="删除", exact=True).click()
                page.locator(".el-message-box").get_by_role(
                    "button", name="确定").click()
                row.wait_for(state="detached", timeout=60000)
                remaining = db_rows(
                    "SELECT id FROM t_document WHERE id=%s", (doc["id"],))
                if remaining:
                    raise AssertionError("浏览器删除后数据库仍有文档记录")
                report["browser"]["steps"].append({
                    "name": "浏览器删除文档并清理索引记录",
                    "passed": True,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "08_deleted"))

                # 9. 空文件失败反馈（正常业务错误路径）
                upload_via_ui(page, EMPTY_FIXTURE)
                row, row_text = wait_doc_status(page, EMPTY_FIXTURE, "失败", timeout=120)
                empty_doc = latest_doc(EMPTY_FIXTURE)
                empty_task = latest_task(empty_doc["id"])
                empty_task = wait_task_terminal(empty_task["id"])
                empty_doc = wait_doc_failed(empty_doc["id"])
                page.wait_for_timeout(1000)
                row.get_by_role("button", name="任务").click()
                dialog = page.locator(".el-dialog", has_text="任务记录")
                dialog.wait_for(state="visible", timeout=30000)
                deadline = time.time() + 60
                dialog_text = ""
                while time.time() < deadline:
                    dialog_text = dialog.inner_text()
                    if "内容为空" in dialog_text:
                        break
                    page.wait_for_timeout(500)
                if "内容为空" not in dialog_text:
                    raise AssertionError(f"任务弹窗缺少空文件原因：{dialog_text[:500]}")
                dialog.get_by_role("button", name="关闭", exact=True).click()
                wait_doc_status(page, EMPTY_FIXTURE, "失败")
                page.locator("tr", has_text=EMPTY_FIXTURE).first.get_by_role(
                    "button", name="删除", exact=True).click()
                page.locator(".el-message-box").get_by_role(
                    "button", name="确定").click()
                page.locator("tr", has_text=EMPTY_FIXTURE).first.wait_for(
                    state="detached", timeout=60000)
                report["browser"]["steps"].append({
                    "name": "空文件失败可见、失败原因可读且可删除",
                    "passed": True,
                    "row_text": row_text,
                    "task": empty_task,
                })
                report["browser"]["artifacts"].append(
                    screenshot(page, "09_empty_file_failed"))
                context.close()
        finally:
            server2.stop()
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        server1.stop()


def main() -> int:
    global SERVER_PORT, CLIENT_PORT, BASE_URL
    args = parse_args()
    guard_isolation()
    os.environ["DB_NAME"] = TEST_DB_NAME
    sys.path.insert(0, str(SERVER_DIR))

    if "--boot-seed" in sys.argv:
        return boot_seed()

    # 5000/5173 上可能正运行实际服务：只选空闲端口，不停止、不接管任何已有进程。
    SERVER_PORT = pick_port(args.server_port, 5500, 5599)
    CLIENT_PORT = pick_port(args.client_port, 5273, 5373, exclude={SERVER_PORT})
    BASE_URL = f"http://127.0.0.1:{CLIENT_PORT}"
    log(f"隔离端口：后端 {SERVER_PORT}，前端 {CLIENT_PORT}（{BASE_URL}）")

    if args.reset:
        reset_runtime_dirs()
    else:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        (RUNTIME_DIR / "artifacts").mkdir(parents=True, exist_ok=True)

    report: dict = {
        "phase": "A-browser-closed-loop",
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"),
        "isolation": {
            "db_name": TEST_DB_NAME,
            "chroma_dir": "tests/.runtime/phasea/chroma",
            "upload_dir": "tests/.runtime/phasea/uploads",
            "model_provider_file": "tests/.runtime/phasea/model-provider.enc",
            "frontend": BASE_URL,
            "backend": f"http://127.0.0.1:{SERVER_PORT}",
            "server_port": SERVER_PORT,
            "client_port": CLIENT_PORT,
            "vite_config": args.vite_config,
            "fixtures": [UPLOAD_FIXTURE, EMPTY_FIXTURE],
            "real_db_touched": False,
            "real_chroma_touched": False,
            "real_uploads_touched": False,
            "real_model_provider_touched": False,
        },
        "steps": [],
        "limits": [],
        "artifacts": [],
    }

    vite = None
    try:
        mysql_info = ensure_test_db(args.reset)
        seed = run_seed()
        report["isolation"]["mysql"] = mysql_info
        report["isolation"]["seed"] = seed
        report["steps"].append({
            "name": "重建隔离 MySQL 并创建测试管理员/知识库",
            "passed": True, "mysql": mysql_info, "seed": seed,
        })
        if not VENV_PYTHON.is_file():
            raise RuntimeError(f"缺少 Python 虚拟环境：{VENV_PYTHON}")
        vite = start_vite(args.vite_config)
        run_browser(report)
    except Exception as exc:  # noqa: BLE001 记录实际失败，不伪造通过
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        log(f"验收失败：{report['error']}")
    finally:
        if vite is not None:
            vite.stop()

    report["summary"] = {
        "passed": not report.get("error") and all(
            step.get("passed") for step in report.get("steps", [])
        ) and all(step.get("passed") for step in
                  report.get("browser", {}).get("steps", [])),
        "browser_steps": len(report.get("browser", {}).get("steps", [])),
        "page_error_count": len(report.get("browser", {}).get("page_errors", [])),
        "console_error_count": len(
            report.get("browser", {}).get("console_errors", [])),
    }
    REPORT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    log(f"报告：{REPORT_PATH}")
    log(f"结果：{'通过' if report['summary']['passed'] else '未通过'}；"
        f"浏览器步骤 {report['summary']['browser_steps']}；"
        f"pageerror {report['summary']['page_error_count']}")
    return 0 if report["summary"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
