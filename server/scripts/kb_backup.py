"""停机一致性备份 / 恢复工具：覆盖 MySQL、原始上传文件与 Chroma 向量库。

设计目标：个人知识库的日常停机备份，简单、可维护、可验证。

一致性前提（backup 子命令强制）：
  1. 备份前先确认没有在途写任务：连接 MySQL，统计 ``t_index_task`` 中
     ``queued`` / ``running`` 的活动任务；存在时可 ``--wait`` 等待其结束，
     超时仍存在则拒绝备份。
  2. 部署层需先阻止新的上传/删除/重建（设置 MAINTENANCE_MODE=1 或停止唯一业务
     进程），再运行本工具；本工具只做“没有在途写任务”的数据库层校验，不能替代
     停机本身。详见 docs/停机备份与恢复.md。

安全边界：
  * 数据库密码通过环境变量 ``MYSQL_PWD`` 传给 mysqldump/mysql，不出现在命令行
    参数或日志中；本工具自身也从不打印密码。
  * restore 是破坏性操作（重建数据库、覆盖上传/Chroma 目录），必须显式 ``--force``，
    否则只打印将要执行的动作。
  * ``--db-name`` 始终显式传入，不悄悄回退到 .env 的库名，避免误操作真实库。

用法（在仓库根目录执行）：
  python server/scripts/kb_backup.py backup \
      --db-name db_enterprise_qa_t08 --backup-dir server/tests/.runtime/t08/backups \
      --uploads-dir server/tests/.runtime/t08/uploads \
      --chroma-dir server/tests/.runtime/t08/chroma

  python server/scripts/kb_backup.py restore \
      --db-name db_enterprise_qa_t08 --backup-dir server/tests/.runtime/t08/backups/xxx \
      --uploads-dir server/tests/.runtime/t08/restored/uploads \
      --chroma-dir server/tests/.runtime/t08/restored/chroma --force

生产部署时，``--uploads-dir`` / ``--chroma-dir`` 省略即取 Config 默认值；数据库名
仍建议显式传入。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

MANIFEST_NAME = "manifest.json"
DUMP_NAME = "mysql_dump.sql"
UPLOADS_NAME = "uploads"
CHROMA_NAME = "chroma"


# ----------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def dir_digest(root: Path) -> dict:
    """统计目录下的文件数、总字节数与确定性摘要，用于恢复后精确比对。"""
    files: list[tuple[str, int, str]] = []
    if root.exists():
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                size = path.stat().st_size
                files.append((rel, size, sha256_file(path)))
    hasher = hashlib.sha256()
    for rel, size, digest in files:
        hasher.update(f"{rel}\0{size}\0{digest}\n".encode("utf-8"))
    return {
        "file_count": len(files),
        "total_bytes": sum(size for _, size, _ in files),
        "digest": hasher.hexdigest(),
    }


def load_config():
    """导入 Config；允许调用方先通过 DB_NAME 等环境变量覆盖隔离目标。"""
    from config import Config
    return Config


def mysql_connect(config, database: str | None = None):
    import pymysql

    kwargs = {
        "host": config.DB_HOST, "port": config.DB_PORT, "user": config.DB_USER,
        "password": config.DB_PASSWORD, "charset": "utf8mb4",
        "connect_timeout": 5, "autocommit": True,
    }
    if database:
        kwargs["database"] = database
    return pymysql.connect(**kwargs)


def active_task_count(config, db_name: str) -> int:
    """统计还在写入的 queued/running 活动任务；表不存在视为 0。"""
    conn = mysql_connect(config, db_name)
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "SELECT COUNT(*) FROM t_index_task "
                    "WHERE status IN ('queued','running') AND active_slot = 1")
                return int(cur.fetchone()[0])
            except Exception as exc:  # noqa: BLE001 全新库没有任务表
                if "doesn't exist" in str(exc) or "no such table" in str(exc).lower():
                    return 0
                raise
    finally:
        conn.close()


def mysql_env(config) -> dict:
    env = os.environ.copy()
    env["MYSQL_PWD"] = config.DB_PASSWORD
    return env


def run_mysqldump(config, db_name: str, dump_path: Path,
                  mysqldump_bin: str) -> None:
    dump_path.parent.mkdir(parents=True, exist_ok=True)
    err_path = dump_path.with_suffix(".err")
    cmd = [
        mysqldump_bin,
        f"--host={config.DB_HOST}",
        f"--port={config.DB_PORT}",
        f"--user={config.DB_USER}",
        "--single-transaction",
        "--routines",
        "--triggers",
        "--set-gtid-purged=OFF",
        "--default-character-set=utf8mb4",
        db_name,
    ]
    with open(dump_path, "wb") as out, open(err_path, "wb") as err:
        result = subprocess.run(cmd, stdout=out, stderr=err, env=mysql_env(config))
    if result.returncode != 0:
        raise RuntimeError(
            f"mysqldump 失败（exit={result.returncode}），详见 {err_path}")


def run_mysql_load(config, db_name: str, dump_path: Path,
                   mysql_bin: str) -> None:
    log_path = dump_path.with_suffix(".load.log")
    cmd = [
        mysql_bin,
        f"--host={config.DB_HOST}",
        f"--port={config.DB_PORT}",
        f"--user={config.DB_USER}",
        "--default-character-set=utf8mb4",
        db_name,
    ]
    with open(dump_path, "rb") as src, open(log_path, "wb") as log:
        result = subprocess.run(cmd, stdin=src, stdout=log, stderr=log,
                                env=mysql_env(config))
    if result.returncode != 0:
        raise RuntimeError(
            f"mysql 导入失败（exit={result.returncode}），详见 {log_path}")


def recreate_database(config, db_name: str) -> None:
    conn = mysql_connect(config)
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{db_name}`")
            cur.execute(
                f"CREATE DATABASE `{db_name}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally:
        conn.close()


def resolve_path(raw: str) -> Path:
    return Path(raw).resolve()


# ----------------------------------------------------------------------
# backup / restore
# ----------------------------------------------------------------------
def do_backup(args, config) -> int:
    db_name = args.db_name
    if not db_name:
        raise SystemExit("必须用 --db-name 指定要备份的数据库名")
    uploads_dir = resolve_path(args.uploads_dir or config.UPLOAD_DIR)
    chroma_dir = resolve_path(args.chroma_dir or config.CHROMA_DIR)
    backup_root = resolve_path(args.backup_dir)

    for name, path in (("uploads", uploads_dir), ("chroma", chroma_dir)):
        if not path.exists():
            raise SystemExit(f"{name} 目录不存在：{path}")

    # 一致性前提：没有在途写任务。
    deadline = time.time() + args.wait_seconds
    while True:
        count = active_task_count(config, db_name)
        if count == 0:
            break
        if time.time() >= deadline:
            raise SystemExit(
                f"仍有 {count} 个 queued/running 写任务在途，拒绝备份；"
                "请等待任务结束或先安全停止唯一业务进程")
        print(f"检测到 {count} 个在途写任务，等待 {args.wait_seconds}s 后重试…")
        time.sleep(2)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = backup_root / f"kb_backup_{stamp}"
    if backup_dir.exists():
        raise SystemExit(f"备份目录已存在：{backup_dir}")
    backup_dir.mkdir(parents=True, exist_ok=False)

    dump_path = backup_dir / DUMP_NAME
    run_mysqldump(config, db_name, dump_path, args.mysqldump)
    shutil.copytree(uploads_dir, backup_dir / UPLOADS_NAME)
    shutil.copytree(chroma_dir, backup_dir / CHROMA_NAME)

    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "db_name": db_name,
        "source_uploads": str(uploads_dir),
        "source_chroma": str(chroma_dir),
        "dump": {"file": DUMP_NAME, "sha256": sha256_file(dump_path)},
        "uploads": dir_digest(backup_dir / UPLOADS_NAME),
        "chroma": dir_digest(backup_dir / CHROMA_NAME),
        "active_write_tasks": 0,
    }
    (backup_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"备份完成：{backup_dir}")
    print(f"  MySQL      ：{manifest['dump']['sha256'][:16]}…（{DUMP_NAME}）")
    print(f"  uploads    ：{manifest['uploads']['file_count']} 个文件")
    print(f"  chroma     ：{manifest['chroma']['file_count']} 个文件")
    print(f"  manifest   ：{MANIFEST_NAME}")
    return 0


def do_restore(args, config) -> int:
    db_name = args.db_name
    if not db_name:
        raise SystemExit("restore 必须用 --db-name 显式指定目标数据库名")
    backup_dir = resolve_path(args.backup_dir)
    manifest_path = backup_dir / MANIFEST_NAME
    if not manifest_path.exists():
        raise SystemExit(f"备份目录缺少 {MANIFEST_NAME}：{backup_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    uploads_target = resolve_path(args.uploads_dir or config.UPLOAD_DIR)
    chroma_target = resolve_path(args.chroma_dir or config.CHROMA_DIR)
    dump_path = backup_dir / DUMP_NAME
    if not dump_path.exists():
        raise SystemExit(f"备份目录缺少 {DUMP_NAME}")

    if manifest["dump"]["sha256"] != sha256_file(dump_path):
        raise SystemExit("备份的 MySQL dump 校验和不匹配，拒绝恢复")

    actions = [
        f"重建数据库 {db_name} 并导入 {DUMP_NAME}",
        f"用备份覆盖 uploads 目录：{uploads_target}",
        f"用备份覆盖 chroma 目录：{chroma_target}",
    ]
    if not args.force:
        print("restore 为破坏性操作，以下是将会执行的动作（加 --force 才真正执行）：")
        for line in actions:
            print(f"  - {line}")
        return 0

    recreate_database(config, db_name)
    run_mysql_load(config, db_name, dump_path, args.mysql)

    for target, source_name in ((uploads_target, UPLOADS_NAME),
                                (chroma_target, CHROMA_NAME)):
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(backup_dir / source_name, target)

    # 恢复后精确比对文件。
    restored = {
        UPLOADS_NAME: dir_digest(uploads_target),
        CHROMA_NAME: dir_digest(chroma_target),
    }
    ok = True
    for key in (UPLOADS_NAME, CHROMA_NAME):
        match = restored[key]["digest"] == manifest[key]["digest"]
        ok = ok and match
        print(f"  {key}：{'一致' if match else '不一致'} "
              f"({restored[key]['file_count']} 个文件)")
    if not ok:
        raise SystemExit("恢复后的文件与备份不一致，请检查并重新恢复")

    print(f"恢复完成并校验一致：数据库 {db_name} / uploads / chroma")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="停机一致性备份/恢复工具")
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backup", help="备份 MySQL + uploads + chroma")
    b.add_argument("--db-name", required=True)
    b.add_argument("--backup-dir", required=True)
    b.add_argument("--uploads-dir", default="")
    b.add_argument("--chroma-dir", default="")
    b.add_argument("--wait-seconds", type=int, default=0,
                   help="存在在途写任务时的最长等待秒数，0 表示立即拒绝")
    b.add_argument("--mysqldump", default="mysqldump")

    r = sub.add_parser("restore", help="从备份恢复（破坏性，需 --force）")
    r.add_argument("--db-name", required=True)
    r.add_argument("--backup-dir", required=True)
    r.add_argument("--uploads-dir", default="")
    r.add_argument("--chroma-dir", default="")
    r.add_argument("--mysql", default="mysql")
    r.add_argument("--force", action="store_true")

    return parser


def main() -> int:
    args = build_parser().parse_args()
    config = load_config()
    if args.command == "backup":
        return do_backup(args, config)
    if args.command == "restore":
        return do_restore(args, config)
    raise SystemExit(f"未知子命令：{args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
