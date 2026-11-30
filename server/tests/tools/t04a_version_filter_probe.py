"""T04a isolated verification: MySQL effective-version mapping + Chroma candidate filtering.

Scope
-----
* Creates only the dedicated database ``db_enterprise_qa_t04a`` and directories
  under ``server/tests/.runtime/t04a``.
* Uses synthetic documents/versions/chunks and fixed 8-dimensional vectors. It
  does not call Ollama, parse real files, read real uploads, or touch the real
  ``db_enterprise_qa`` / ``server/chroma_db``.
* Exercises the current Chroma (1.5.9) vector query path and keyword ``get``
  path with candidate-stage metadata filters: effective chunk-ID allowlists and
  scalar composite version keys (plus a nested doc_id/version alternative).
* Simulates empty effective sets, switch before/after, transaction rollback,
  cross-store failure, concurrent old-version reads, cleanup timing, and a
  metadata-only backfill for existing Chroma rows.

This is a verification probe, not product code. T04b must implement the chosen
design separately.

Usage (from repository root, PowerShell):
    $env:PYTHONIOENCODING='utf-8'
    server\\.venv\\Scripts\\python.exe server\\tests\\tools\\t04a_version_filter_probe.py --reset

The JSON evidence report is written to
``server/tests/.runtime/t04a/t04a_report.json`` by default.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import math
import os
import platform
import re
import shutil
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Must be set before chromadb is imported.
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

SERVER_DIR = Path(__file__).resolve().parents[2]
TESTS_DIR = SERVER_DIR / "tests"
FIXTURE_DIR = TESTS_DIR / "fixtures"
RUNTIME_DIR = TESTS_DIR / ".runtime" / "t04a"
SCENARIO_FILE = FIXTURE_DIR / "t04a_scenario.json"
DEFAULT_REPORT = RUNTIME_DIR / "t04a_report.json"

TEST_DB_NAME = "db_enterprise_qa_t04a"
MAIN_COLLECTION = "t04a_main"
LEGACY_COLLECTION = "t04a_legacy"
SCALE_COLLECTION = "t04a_scale"
SCALE_TOKEN = "T04A_SCALE"


class Evidence:
    """Collect pass/fail/observed checks and print a concise line for each."""

    def __init__(self) -> None:
        self.checks: list[dict] = []

    def add(self, group: str, name: str, status: str, expected, actual,
            detail: str = "") -> bool:
        record = {
            "group": group,
            "name": name,
            "status": status,
            "expected": expected,
            "actual": actual,
            "detail": detail,
        }
        self.checks.append(record)
        mark = {"pass": "PASS", "fail": "FAIL", "observed": "OBS "}.get(status, "????")
        print(f"[{mark}] {group}/{name}: {detail or actual}")
        return status == "pass"

    def check(self, group: str, name: str, condition: bool, expected, actual,
              detail: str = "") -> bool:
        return self.add(group, name, "pass" if condition else "fail",
                        expected, actual, detail)

    def observed(self, group: str, name: str, expected, actual, detail: str = "") -> bool:
        return self.add(group, name, "observed", expected, actual, detail)

    def summary(self) -> dict:
        counts = {"pass": 0, "fail": 0, "observed": 0}
        for check in self.checks:
            counts[check["status"]] = counts.get(check["status"], 0) + 1
        return counts


class MySQLHarness:
    """Small PyMySQL harness. Credentials come from Config and are never printed."""

    def __init__(self, config) -> None:
        self.host = config.DB_HOST
        self.port = config.DB_PORT
        self.user = config.DB_USER
        self.password = config.DB_PASSWORD
        self.mysql_version = ""

    def _connect(self, database: str | None = None, autocommit: bool = True):
        import pymysql

        kwargs = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "charset": "utf8mb4",
            "connect_timeout": 5,
            "autocommit": autocommit,
            "cursorclass": pymysql.cursors.DictCursor,
        }
        if database:
            kwargs["database"] = database
        return pymysql.connect(**kwargs)

    def recreate_database(self) -> str:
        if TEST_DB_NAME == "db_enterprise_qa" or not TEST_DB_NAME.startswith(
                "db_enterprise_qa_t04a"):
            raise SystemExit(f"refusing unsafe test database name: {TEST_DB_NAME}")
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION() AS version")
                self.mysql_version = str(cur.fetchone()["version"])
                cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB_NAME}`")
                cur.execute(
                    f"CREATE DATABASE `{TEST_DB_NAME}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
        finally:
            conn.close()
        return self.mysql_version

    def connect(self, autocommit: bool = True):
        return self._connect(database=TEST_DB_NAME, autocommit=autocommit)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T04a isolated version-filter probe")
    parser.add_argument("--reset", action="store_true",
                        help="required: recreate db_enterprise_qa_t04a and tests/.runtime/t04a")
    parser.add_argument("--report", default=str(DEFAULT_REPORT),
                        help="JSON report path; must stay under tests/.runtime/t04a")
    parser.add_argument("--scale-chunks", type=int, default=1200,
                        help="synthetic chunks for the scale comparison (default 1200)")
    parser.add_argument("--iterations", type=int, default=7,
                        help="timed repetitions for the scale comparison")
    return parser.parse_args()


def prepare_env() -> None:
    # Config.load_dotenv does not override an existing environment variable.
    os.environ["DB_NAME"] = TEST_DB_NAME
    os.environ["ANONYMIZED_TELEMETRY"] = "False"


def load_config():
    sys.path.insert(0, str(SERVER_DIR))
    from config import Config

    if Config.DB_NAME != TEST_DB_NAME:
        raise SystemExit(
            f"isolation guard failed: Config.DB_NAME={Config.DB_NAME!r}, "
            f"expected {TEST_DB_NAME!r}"
        )
    return Config


def resolve_report_path(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    runtime = RUNTIME_DIR.resolve()
    if not resolved.is_relative_to(runtime):
        raise SystemExit(f"refusing report outside isolated runtime dir: {resolved}")
    return resolved


def reset_runtime() -> None:
    runtime = RUNTIME_DIR.resolve()
    tests = TESTS_DIR.resolve()
    if not runtime.is_relative_to(tests) or runtime.name != "t04a":
        raise SystemExit(f"refusing to clear unexpected runtime dir: {runtime}")
    if runtime.exists():
        shutil.rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_scenario() -> dict:
    with SCENARIO_FILE.open(encoding="utf-8") as handle:
        scenario = json.load(handle)
    validate_scenario(scenario)
    return scenario


def validate_scenario(scenario: dict) -> None:
    dim = int(scenario["vector_dim"])
    if dim < 2:
        raise ValueError("vector_dim must be >= 2")
    for key in ("query_vector",):
        if len(scenario[key]) != dim:
            raise ValueError(f"{key} has wrong dimension")
    docs = scenario["documents"]
    if len(docs) < 2:
        raise ValueError("need at least two documents")
    for doc in docs:
        versions = doc["versions"]
        if len(versions) < 2:
            raise ValueError(f"doc {doc['doc_id']} needs at least two versions")
        for version in versions:
            if not version["chunks"]:
                raise ValueError(f"doc {doc['doc_id']} v{version['version']} has no chunks")
            for chunk in version["chunks"]:
                if len(chunk["vector"]) != dim:
                    raise ValueError(f"chunk {chunk['id']} has wrong vector dimension")
    failed = scenario["failed_document"]["versions"][0]["chunks"]
    if not failed:
        raise ValueError("failed document needs residue chunks")
    legacy = scenario["legacy_chunk"]
    if len(legacy["vector"]) != dim:
        raise ValueError("legacy chunk has wrong vector dimension")


def schema_ddl() -> list[str]:
    return [
        """
        CREATE TABLE t04a_document (
            id INT PRIMARY KEY,
            file_name VARCHAR(255) NOT NULL,
            active_version_id INT NULL,
            index_generation INT NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE t04a_doc_version (
            id INT PRIMARY KEY,
            doc_id INT NOT NULL,
            version_no INT NOT NULL,
            status VARCHAR(16) NOT NULL,
            chunk_count INT NOT NULL DEFAULT 0,
            expected_chunk_count INT NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_doc_version (doc_id, version_no),
            KEY idx_doc_status (doc_id, status)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
        """
        CREATE TABLE t04a_chunk (
            id VARCHAR(64) PRIMARY KEY,
            doc_id INT NOT NULL,
            version_id INT NOT NULL,
            seq INT NOT NULL,
            status VARCHAR(16) NOT NULL,
            content TEXT NOT NULL,
            UNIQUE KEY uq_version_seq (version_id, seq),
            KEY idx_version (version_id),
            KEY idx_doc (doc_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """,
    ]


def setup_schema(conn) -> None:
    with conn.cursor() as cur:
        for statement in schema_ddl():
            cur.execute(statement)
    conn.commit()


def version_id(doc_id: int, version_no: int) -> int:
    return doc_id * 100 + version_no


def seed_mysql(conn, scenario: dict) -> dict:
    docs = list(scenario["documents"]) + [scenario["failed_document"]]
    versions: list[dict] = []
    chunks: list[dict] = []
    for doc in docs:
        doc_id = doc["doc_id"]
        for version in doc["versions"]:
            vid = version_id(doc_id, version["version"])
            versions.append({
                "id": vid,
                "doc_id": doc_id,
                "version_no": version["version"],
                "status": version["status"],
                "chunk_count": len(version["chunks"]),
                "expected_chunk_count": len(version["chunks"]),
            })
            for chunk in version["chunks"]:
                chunks.append({
                    "id": chunk["id"],
                    "doc_id": doc_id,
                    "version_id": vid,
                    "seq": chunk["seq"],
                    "status": "ready" if version["status"] == "ready" else "partial",
                    "content": chunk["text"],
                })

    with conn.cursor() as cur:
        for doc in docs:
            cur.execute(
                "INSERT INTO t04a_document (id, file_name, active_version_id, index_generation) "
                "VALUES (%s, %s, NULL, 0)",
                (doc["doc_id"], doc["file_name"]),
            )
        cur.executemany(
            "INSERT INTO t04a_doc_version "
            "(id, doc_id, version_no, status, chunk_count, expected_chunk_count) "
            "VALUES (%(id)s, %(doc_id)s, %(version_no)s, %(status)s, "
            "%(chunk_count)s, %(expected_chunk_count)s)",
            versions,
        )
        cur.executemany(
            "INSERT INTO t04a_chunk (id, doc_id, version_id, seq, status, content) "
            "VALUES (%(id)s, %(doc_id)s, %(version_id)s, %(seq)s, %(status)s, %(content)s)",
            chunks,
        )
        for doc in scenario["documents"]:
            initial = doc["initial_version"]
            cur.execute(
                "UPDATE t04a_document SET active_version_id=%s, index_generation=1 "
                "WHERE id=%s",
                (version_id(doc["doc_id"], initial), doc["doc_id"]),
            )
    conn.commit()
    return {"documents": len(docs), "versions": len(versions), "chunks": len(chunks)}


def read_map(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT d.id AS doc_id, d.file_name, d.active_version_id, d.index_generation,
                   v.id AS version_id, v.version_no,
                   CONCAT(d.id, ':v', v.version_no) AS ver_key
            FROM t04a_document d
            JOIN t04a_doc_version v
              ON v.id = d.active_version_id AND v.doc_id = d.id
            WHERE v.status = 'ready'
              AND v.chunk_count = v.expected_chunk_count
            ORDER BY d.id
            """
        )
        return list(cur.fetchall())


def read_chunks(conn) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id AS chunk_id, c.doc_id, c.version_id, c.seq,
                   CONCAT(d.id, ':v', v.version_no) AS ver_key
            FROM t04a_document d
            JOIN t04a_doc_version v
              ON v.id = d.active_version_id AND v.doc_id = d.id
            JOIN t04a_chunk c
              ON c.version_id = v.id AND c.doc_id = d.id
            WHERE v.status = 'ready'
              AND v.chunk_count = v.expected_chunk_count
              AND c.status = 'ready'
            ORDER BY c.doc_id, c.seq
            """
        )
        return list(cur.fetchall())


def snapshot(conn) -> dict:
    maps = read_map(conn)
    chunks = read_chunks(conn)
    generations = {row["doc_id"]: row["index_generation"] for row in maps}
    return {
        "maps": maps,
        "chunk_ids": [row["chunk_id"] for row in chunks],
        "ver_keys": [row["ver_key"] for row in maps],
        "generations": generations,
        "chunks": chunks,
    }


def switch_version(conn, doc_id: int, target_version_id: int,
                   expected_generation: int) -> int:
    """Optimistic switch. Only a fully written, ready version may be activated."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT status, chunk_count, expected_chunk_count "
            "FROM t04a_doc_version WHERE id=%s AND doc_id=%s",
            (target_version_id, doc_id),
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError(f"version {target_version_id} not found for doc {doc_id}")
        if row["status"] != "ready" or row["chunk_count"] != row["expected_chunk_count"]:
            raise RuntimeError(
                f"version {target_version_id} is not complete/ready: {row}"
            )
        cur.execute(
            "UPDATE t04a_document SET active_version_id=%s, "
            "index_generation=index_generation+1 "
            "WHERE id=%s AND index_generation=%s",
            (target_version_id, doc_id, expected_generation),
        )
        if cur.rowcount != 1:
            conn.rollback()
            raise RuntimeError(
                f"generation conflict for doc {doc_id}: expected {expected_generation}"
            )
    conn.commit()
    return expected_generation + 1


def current_active(db: MySQLHarness, doc_id: int) -> tuple[int | None, int]:
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT active_version_id, index_generation FROM t04a_document WHERE id=%s",
                (doc_id,),
            )
            row = cur.fetchone()
            return row["active_version_id"], row["index_generation"]
    finally:
        conn.close()


def ensure_active(db: MySQLHarness, doc_id: int, target_version_id: int) -> int:
    active, generation = current_active(db, doc_id)
    if active == target_version_id:
        return generation
    conn = db.connect()
    try:
        return switch_version(conn, doc_id, target_version_id, generation)
    finally:
        conn.close()


def make_chroma_client(chroma_dir: Path):
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(
        path=str(chroma_dir),
        settings=Settings(anonymized_telemetry=False),
    )


def chunk_metadata(doc_id: int, version_no: int, chunk: dict, version_status: str) -> dict:
    return {
        "kb_id": 1,
        "doc_id": doc_id,
        "version": version_no,
        "ver_key": f"{doc_id}:v{version_no}",
        "chunk_id": chunk["id"],
        "seq": int(chunk["seq"]),
        "kind": "valid" if version_status == "ready" else "residue",
        "version_status": version_status,
    }


def seed_main_collection(collection, scenario: dict) -> list[dict]:
    """Insert residue first, then v1, then v2, so keyword limit can expose post-filtering."""
    rows: list[dict] = []
    docs = list(scenario["documents"]) + [scenario["failed_document"]]
    for doc in docs:
        for version in doc["versions"]:
            if version["status"] != "ready":
                for chunk in version["chunks"]:
                    rows.append({
                        "id": chunk["id"],
                        "embedding": chunk["vector"],
                        "document": chunk["text"],
                        "metadata": chunk_metadata(
                            doc["doc_id"], version["version"], chunk, version["status"]
                        ),
                    })
    for order in (1, 2):
        for doc in scenario["documents"]:
            for version in doc["versions"]:
                if version["status"] == "ready" and version["version"] == order:
                    for chunk in version["chunks"]:
                        rows.append({
                            "id": chunk["id"],
                            "embedding": chunk["vector"],
                            "document": chunk["text"],
                            "metadata": chunk_metadata(
                                doc["doc_id"], version["version"], chunk, version["status"]
                            ),
                        })
    collection.add(
        ids=[row["id"] for row in rows],
        embeddings=[row["embedding"] for row in rows],
        documents=[row["document"] for row in rows],
        metadatas=[row["metadata"] for row in rows],
    )
    return rows


def query_result(result: dict) -> tuple[list[str], list[dict], list[float]]:
    ids_raw = result.get("ids") or [[]]
    metas_raw = result.get("metadatas") or [[]]
    distances_raw = result.get("distances") or [[]]
    ids = list(ids_raw[0]) if ids_raw and ids_raw[0] else []
    metas = list(metas_raw[0]) if metas_raw and metas_raw[0] else []
    distances = list(distances_raw[0]) if distances_raw and distances_raw[0] else []
    return ids, metas, distances


def get_result(result: dict) -> tuple[list[str], list[dict], list[str]]:
    return (
        list(result.get("ids", [])),
        list(result.get("metadatas", []) or []),
        list(result.get("documents", []) or []),
    )


def meta_keys(result: dict) -> list[str]:
    return [str(meta.get("ver_key")) for meta in result.get("metadatas", []) or []]


def keyword_where(term: str) -> dict:
    return {"$regex": "(?i)" + re.escape(term)}


def keyword_get(collection, term: str, limit: int, where: dict | None = None,
                ids: list[str] | None = None) -> dict:
    kwargs = {
        "where_document": keyword_where(term),
        "include": ["documents", "metadatas"],
        "limit": limit,
    }
    if where is not None:
        kwargs["where"] = where
    if ids is not None:
        kwargs["ids"] = ids
    return collection.get(**kwargs)


def timed_call(func, iterations: int) -> tuple[object, float]:
    times = []
    result = None
    for _ in range(max(1, iterations)):
        started = time.perf_counter()
        result = func()
        times.append((time.perf_counter() - started) * 1000.0)
    return result, round(statistics.median(times), 3)


def build_version_filter(values: list[str]) -> dict | None:
    """Return None for an empty effective set; callers must short-circuit."""
    if not values:
        return None
    return {"ver_key": {"$in": list(values)}}


def short_circuit_empty(values: list[str]) -> list:
    return [] if not values else list(values)


def experiment_safety_and_setup(ev: Evidence, config, chroma_dir: Path,
                                report_path: Path, seeded: dict) -> None:
    ev.check(
        "isolation", "db_name_guard",
        config.DB_NAME == TEST_DB_NAME,
        TEST_DB_NAME, config.DB_NAME,
        f"Config.DB_NAME={config.DB_NAME}",
    )
    ev.check(
        "isolation", "chroma_under_runtime",
        chroma_dir.resolve().is_relative_to(RUNTIME_DIR.resolve()),
        str(RUNTIME_DIR.resolve()), str(chroma_dir.resolve()),
        "Chroma directory is isolated",
    )
    ev.check(
        "isolation", "report_under_runtime",
        report_path.resolve().is_relative_to(RUNTIME_DIR.resolve()),
        str(RUNTIME_DIR.resolve()), str(report_path.resolve()),
        "report path is isolated",
    )
    ev.check(
        "isolation", "mysql_seed_counts",
        seeded["documents"] == 3 and seeded["versions"] == 7 and seeded["chunks"] == 13,
        {"documents": 3, "versions": 7, "chunks": 13},
        seeded,
        "synthetic MySQL rows",
    )


def experiment_mysql_mapping(ev: Evidence, db: MySQLHarness) -> None:
    conn = db.connect()
    try:
        initial = snapshot(conn)
        ev.check(
            "mysql_mapping", "initial_effective_versions",
            initial["ver_keys"] == ["1:v1", "2:v1"],
            ["1:v1", "2:v1"], initial["ver_keys"],
            f"chunks={len(initial['chunk_ids'])}",
        )
        ev.check(
            "mysql_mapping", "initial_effective_chunks_exclude_residue",
            len(initial["chunk_ids"]) == 4
            and all("v3" not in cid and "d3" not in cid for cid in initial["chunk_ids"]),
            "4 chunks, no v3/d3",
            initial["chunk_ids"],
            "failed v3 and doc3 are excluded",
        )
        ev.check(
            "mysql_mapping", "failed_document_has_no_active_version",
            all(row["doc_id"] != 3 for row in initial["maps"]),
            "doc3 absent",
            [row["doc_id"] for row in initial["maps"]],
            "empty effective set for doc3",
        )

        # Candidate v2 is already ready but not active: it must not be selected.
        ev.check(
            "mysql_mapping", "candidate_v2_not_effective_before_switch",
            all(row["version_no"] == 1 for row in initial["maps"]),
            "all active version_no=1",
            [(row["doc_id"], row["version_no"]) for row in initial["maps"]],
            "v2 chunks exist but active pointer is v1",
        )

        # Switch doc1 only; doc2 remains on v1.
        generation = initial["generations"][1]
        new_generation = switch_version(conn, 1, version_id(1, 2), generation)
        after_a = snapshot(conn)
        ev.check(
            "mysql_mapping", "switch_doc1_to_v2",
            after_a["ver_keys"] == ["1:v2", "2:v1"]
            and after_a["generations"][1] == new_generation,
            ["1:v2", "2:v1"], after_a["ver_keys"],
            f"generation={new_generation}",
        )
        ev.check(
            "mysql_mapping", "old_v1_chunks_not_in_effective_set",
            all(not cid.startswith("t04a-d1-v1") for cid in after_a["chunk_ids"]),
            "no t04a-d1-v1*",
            after_a["chunk_ids"],
            "effective chunk IDs follow the active pointer",
        )

        # Rollback while old chunks are retained.
        rollback_generation = switch_version(
            conn, 1, version_id(1, 1), after_a["generations"][1]
        )
        rolled_back = snapshot(conn)
        ev.check(
            "mysql_mapping", "rollback_doc1_to_v1_with_retained_chunks",
            rolled_back["ver_keys"] == ["1:v1", "2:v1"]
            and all("t04a-d1-v1" in cid for cid in rolled_back["chunk_ids"]
                    if cid.startswith("t04a-d1")),
            ["1:v1", "2:v1"], rolled_back["ver_keys"],
            f"generation={rollback_generation}",
        )
    finally:
        conn.close()


def snapshot_db(db: MySQLHarness) -> dict:
    conn = db.connect()
    try:
        return snapshot(conn)
    finally:
        conn.close()


def experiment_transaction_failure(ev: Evidence, db: MySQLHarness) -> None:
    ensure_active(db, 1, version_id(1, 1))
    before_active, before_generation = current_active(db, 1)
    conn = db.connect(autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE t04a_document SET active_version_id=%s, "
                "index_generation=index_generation+1 WHERE id=%s",
                (version_id(1, 2), 1),
            )
        # Simulate a failure between the pointer update and commit.
        conn.rollback()
    finally:
        conn.close()

    active, generation = current_active(db, 1)
    ev.check(
        "failure", "switch_transaction_rollback_keeps_v1",
        active == before_active and generation == before_generation,
        {"active_version_id": before_active, "generation": before_generation},
        {"active_version_id": active, "generation": generation},
        "uncommitted switch is invisible after rollback",
    )

    # A stale executor must not be able to switch after another switch commits.
    stale_generation = generation
    conn1 = db.connect()
    try:
        switch_version(conn1, 1, version_id(1, 2), stale_generation)
    finally:
        conn1.close()
    conn2 = db.connect()
    conflict = ""
    try:
        switch_version(conn2, 1, version_id(1, 1), stale_generation)
    except RuntimeError as exc:
        conflict = str(exc)
    finally:
        conn2.close()
    active_after_conflict, _ = current_active(db, 1)
    ev.check(
        "failure", "stale_executor_switch_rejected",
        bool(conflict) and active_after_conflict == version_id(1, 2),
        "generation conflict; active stays v2",
        {"active_version_id": active_after_conflict, "conflict": conflict[:160]},
        "optimistic generation guard",
    )
    ensure_active(db, 1, version_id(1, 1))


def experiment_concurrent_snapshots(ev: Evidence, db: MySQLHarness) -> None:
    ensure_active(db, 1, version_id(1, 1))
    base_generation = current_active(db, 1)[1]

    read_conn = db.connect()
    try:
        with read_conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute("START TRANSACTION")
        before = snapshot(read_conn)
        writer = db.connect()
        try:
            switch_version(writer, 1, version_id(1, 2), base_generation)
        finally:
            writer.close()
        during = snapshot(read_conn)
        read_conn.commit()
        after = snapshot(read_conn)
    finally:
        read_conn.close()

    ev.check(
        "concurrency", "repeatable_read_snapshot_keeps_old_version",
        before["ver_keys"] == during["ver_keys"] == ["1:v1", "2:v1"]
        and after["ver_keys"] == ["1:v2", "2:v1"],
        {"during": ["1:v1", "2:v1"], "after_commit": ["1:v2", "2:v1"]},
        {"during": during["ver_keys"], "after_commit": after["ver_keys"]},
        "REPEATABLE READ snapshot",
    )
    ensure_active(db, 1, version_id(1, 1))

    rc_generation = current_active(db, 1)[1]
    rc_conn = db.connect()
    try:
        with rc_conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("START TRANSACTION")
        rc_before = snapshot(rc_conn)
        writer = db.connect()
        try:
            switch_version(writer, 1, version_id(1, 2), rc_generation)
        finally:
            writer.close()
        rc_after = snapshot(rc_conn)
        rc_conn.commit()
    finally:
        rc_conn.close()

    ev.check(
        "concurrency", "read_committed_sees_new_version",
        rc_before["ver_keys"] == ["1:v1", "2:v1"]
        and rc_after["ver_keys"] == ["1:v2", "2:v1"],
        {"before": ["1:v1", "2:v1"], "after": ["1:v2", "2:v1"]},
        {"before": rc_before["ver_keys"], "after": rc_after["ver_keys"]},
        "READ COMMITTED sees committed switch",
    )
    ensure_active(db, 1, version_id(1, 1))


def experiment_vector_candidate_filtering(ev: Evidence, db: MySQLHarness,
                                          collection, chroma_client,
                                          scenario: dict) -> None:
    ensure_active(db, 1, version_id(1, 1))
    ensure_active(db, 2, version_id(2, 1))
    conn = db.connect()
    try:
        snap = snapshot(conn)
    finally:
        conn.close()
    active_keys = snap["ver_keys"]
    active_ids = snap["chunk_ids"]
    query_vector = scenario["query_vector"]

    ev.check(
        "vector", "effective_mapping_count",
        len(active_keys) == 2 and len(active_ids) == 4,
        {"ver_keys": 2, "chunk_ids": 4},
        {"ver_keys": len(active_keys), "chunk_ids": len(active_ids)},
        f"active_keys={active_keys}",
    )

    unfiltered = collection.query(
        query_embeddings=[query_vector], n_results=2,
        include=["metadatas", "documents", "distances"],
    )
    unfiltered_ids, unfiltered_metas, unfiltered_distances = query_result(unfiltered)
    ev.check(
        "vector", "unfiltered_top2_are_residue",
        len(unfiltered_ids) == 2
        and all(meta["kind"] == "residue" for meta in unfiltered_metas),
        "2 residue chunks at distance ~0",
        {"ids": unfiltered_ids, "distances": [round(d, 4) for d in unfiltered_distances]},
        "residue dominates the raw candidate list",
    )

    post_filtered = [
        cid for cid, meta in zip(unfiltered_ids, unfiltered_metas)
        if meta["ver_key"] in active_keys
    ]
    ev.check(
        "vector", "post_filtering_prefix_would_be_empty",
        post_filtered == [],
        [],
        post_filtered,
        "post-filter after top-k loses recall",
    )

    key_result = collection.query(
        query_embeddings=[query_vector], n_results=4,
        where={"ver_key": {"$in": active_keys}},
        include=["metadatas", "documents", "distances"],
    )
    key_ids, key_metas, key_distances = query_result(key_result)
    ev.check(
        "vector", "composite_version_key_candidate_filter",
        len(key_ids) == 4 and all(meta["ver_key"] in active_keys for meta in key_metas)
        and set(meta["ver_key"] for meta in key_metas) == set(active_keys),
        "4 valid chunks across both active version keys",
        {"ids": key_ids, "ver_keys": sorted(set(meta["ver_key"] for meta in key_metas))},
        f"distances={[round(d, 4) for d in key_distances]}",
    )

    id_result = collection.query(
        query_embeddings=[query_vector], n_results=4,
        where={"chunk_id": {"$in": active_ids}},
        include=["metadatas", "documents", "distances"],
    )
    id_ids, id_metas, id_distances = query_result(id_result)
    ev.check(
        "vector", "chunk_id_allowlist_candidate_filter",
        len(id_ids) == 4 and all(meta["chunk_id"] in active_ids for meta in id_metas),
        "4 valid chunks from the ID allowlist",
        {"ids": id_ids, "distances": [round(d, 4) for d in id_distances]},
        "metadata chunk_id $in filter",
    )
    ev.check(
        "vector", "id_allowlist_and_version_key_return_same_set",
        sorted(id_ids) == sorted(key_ids),
        sorted(key_ids), sorted(id_ids),
        "same candidate pool, same top-k",
    )

    combined_result = collection.query(
        query_embeddings=[query_vector], n_results=4,
        where={"$and": [
            {"kb_id": 1},
            {"ver_key": {"$in": active_keys}},
        ]},
        include=["metadatas"],
    )
    combined_ids, _, _ = query_result(combined_result)
    ev.check(
        "vector", "combined_kb_and_version_filter",
        sorted(combined_ids) == sorted(key_ids),
        sorted(key_ids), sorted(combined_ids),
        "keeps the existing kb_id filter and adds the version filter",
    )

    or_result = collection.query(
        query_embeddings=[query_vector], n_results=4,
        where={"$or": [{"ver_key": key} for key in active_keys]},
        include=["metadatas"],
    )
    or_ids, _, _ = query_result(or_result)
    ev.check(
        "vector", "or_of_scalar_keys_equivalent",
        sorted(or_ids) == sorted(key_ids),
        sorted(key_ids), sorted(or_ids),
        "$or form is an alternative",
    )

    nested_result = collection.query(
        query_embeddings=[query_vector], n_results=4,
        where={"$or": [
            {"$and": [{"doc_id": row["doc_id"]}, {"version": row["version_no"]}]}
            for row in snap["maps"]
        ]},
        include=["metadatas"],
    )
    nested_ids, _, _ = query_result(nested_result)
    ev.check(
        "vector", "nested_doc_id_version_equivalent",
        sorted(nested_ids) == sorted(key_ids),
        sorted(key_ids), sorted(nested_ids),
        "two-field nested filter alternative",
    )

    # The product uses langchain_chroma.Chroma.similarity_search_with_relevance_scores.
    from langchain_chroma import Chroma

    class FixedEmbeddings:
        def embed_documents(self, texts):
            return [list(query_vector) for _ in texts]

        def embed_query(self, text):
            return list(query_vector)

    store = Chroma(
        client=chroma_client,
        collection_name=MAIN_COLLECTION,
        embedding_function=FixedEmbeddings(),
        create_collection_if_not_exists=False,
    )
    docs_scores = store.similarity_search_with_relevance_scores(
        "ignored", k=4, filter={"ver_key": {"$in": active_keys}},
    )
    ev.check(
        "vector", "langchain_wrapper_candidate_filter",
        len(docs_scores) == 4
        and all(doc.metadata.get("ver_key") in active_keys for doc, _ in docs_scores),
        "4 valid docs through langchain wrapper",
        [doc.metadata.get("ver_key") for doc, _ in docs_scores],
        "mirrors current VectorStore.search filter path",
    )

    # Full active row set from Chroma must equal the MySQL effective chunk IDs.
    chroma_active = collection.get(
        where={"ver_key": {"$in": active_keys}}, include=["metadatas"]
    )
    chroma_ids = list(chroma_active.get("ids", []))
    ev.check(
        "consistency", "mysql_effective_ids_equal_chroma_active_rows",
        sorted(chroma_ids) == sorted(active_ids),
        sorted(active_ids), sorted(chroma_ids),
        "MySQL mapping and Chroma metadata agree",
    )


def experiment_keyword_candidate_filtering(ev: Evidence, db: MySQLHarness,
                                           collection, chroma_client,
                                           scenario: dict) -> None:
    ensure_active(db, 1, version_id(1, 1))
    ensure_active(db, 2, version_id(2, 1))
    conn = db.connect()
    try:
        snap = snapshot(conn)
    finally:
        conn.close()
    active_keys = snap["ver_keys"]
    active_ids = snap["chunk_ids"]
    term = scenario["keyword"]["term"]

    unfiltered = keyword_get(collection, term, 2)
    unfiltered_ids, unfiltered_metas, _ = get_result(unfiltered)
    ev.check(
        "keyword", "unfiltered_limit2_are_residue",
        len(unfiltered_ids) == 2
        and all(meta["kind"] == "residue" for meta in unfiltered_metas),
        "2 residue rows",
        {"ids": unfiltered_ids, "ver_keys": meta_keys(unfiltered)},
        "insertion order exposes post-filtering",
    )
    prefix_filtered = [
        cid for cid, meta in zip(unfiltered_ids, unfiltered_metas)
        if meta["ver_key"] in active_keys
    ]
    ev.check(
        "keyword", "post_filtering_prefix_would_be_empty",
        prefix_filtered == [],
        [],
        prefix_filtered,
        "limit applied before post-filter would lose recall",
    )

    key_filtered = keyword_get(
        collection, term, 2, where={"ver_key": {"$in": active_keys}}
    )
    key_ids, _, _ = get_result(key_filtered)
    ev.check(
        "keyword", "composite_version_key_candidate_filter",
        len(key_ids) == 2 and all(key in active_keys for key in meta_keys(key_filtered)),
        "2 valid rows from active version keys",
        {"ids": key_ids, "ver_keys": meta_keys(key_filtered)},
        "metadata where + where_document regex",
    )

    id_filtered = keyword_get(
        collection, term, 2, where={"chunk_id": {"$in": active_ids}}
    )
    id_ids, _, _ = get_result(id_filtered)
    ev.check(
        "keyword", "chunk_id_allowlist_candidate_filter",
        len(id_ids) == 2 and all(key in active_keys for key in meta_keys(id_filtered)),
        "2 valid rows from the ID allowlist",
        {"ids": id_ids, "ver_keys": meta_keys(id_filtered)},
        "chunk_id $in + regex",
    )
    ev.check(
        "keyword", "id_allowlist_and_version_key_return_same_set",
        sorted(id_ids) == sorted(key_ids),
        sorted(key_ids), sorted(id_ids),
        "same keyword candidate set",
    )

    combined_keyword = keyword_get(
        collection, term, 2,
        where={"$and": [
            {"kb_id": 1},
            {"ver_key": {"$in": active_keys}},
        ]},
    )
    combined_keyword_ids, _, _ = get_result(combined_keyword)
    ev.check(
        "keyword", "combined_kb_and_version_filter",
        len(combined_keyword_ids) == 2
        and all(key in active_keys for key in meta_keys(combined_keyword)),
        "2 valid rows",
        {"ids": combined_keyword_ids,
         "ver_keys": meta_keys(combined_keyword)},
        "keyword path keeps kb_id and adds the version filter",
    )

    ids_filtered = keyword_get(collection, term, 2, ids=active_ids)
    ids_ids, _, _ = get_result(ids_filtered)
    ev.check(
        "keyword", "direct_ids_parameter_candidate_filter",
        len(ids_ids) == 2 and all(key in active_keys for key in meta_keys(ids_filtered)),
        "2 valid rows via get(ids=...)",
        {"ids": ids_ids, "ver_keys": meta_keys(ids_filtered)},
        "direct IDs plus regex",
    )
    ev.check(
        "keyword", "direct_ids_and_metadata_allowlist_same_set",
        sorted(ids_ids) == sorted(id_ids),
        sorted(id_ids), sorted(ids_ids),
        "direct ids equivalent to chunk_id $in for this collection",
    )

    ci_term = scenario["keyword"]["case_insensitive_term"]
    ci_filtered = keyword_get(
        collection, ci_term, 2, where={"ver_key": {"$in": active_keys}}
    )
    ci_ids, _, _ = get_result(ci_filtered)
    ev.check(
        "keyword", "case_insensitive_regex_works",
        len(ci_ids) == 2 and all(key in active_keys for key in meta_keys(ci_filtered)),
        "2 valid rows for lowercase term",
        {"ids": ci_ids, "ver_keys": meta_keys(ci_filtered)},
        "(?i) inline flag",
    )

    residue_term = scenario["keyword"]["residue_only_term"]
    residue_filtered = keyword_get(
        collection, residue_term, 2, where={"ver_key": {"$in": active_keys}}
    )
    residue_ids, _, _ = get_result(residue_filtered)
    ev.check(
        "keyword", "residue_only_term_filtered_out",
        residue_ids == [],
        [],
        residue_ids,
        "effective version filter removes failed-version text",
    )
    residue_unfiltered = keyword_get(collection, residue_term, 2)
    residue_unfiltered_ids, _, _ = get_result(residue_unfiltered)
    ev.check(
        "keyword", "residue_only_term_present_without_filter",
        len(residue_unfiltered_ids) == 2,
        "2 residue rows",
        residue_unfiltered_ids,
        "same text is only hidden by the version filter",
    )

    beta_filtered = keyword_get(
        collection, "T04A_BETA", 2, where={"ver_key": {"$in": active_keys}}
    )
    beta_ids, _, _ = get_result(beta_filtered)
    ev.check(
        "keyword", "second_document_keyword_included",
        len(beta_ids) == 2 and all(key == "2:v1" for key in meta_keys(beta_filtered)),
        "2 rows from doc2 v1",
        {"ids": beta_ids, "ver_keys": meta_keys(beta_filtered)},
        "multi-document effective set",
    )

    from langchain_chroma import Chroma

    class FixedEmbeddings:
        def embed_documents(self, texts):
            return [list(scenario["query_vector"]) for _ in texts]

        def embed_query(self, text):
            return list(scenario["query_vector"])

    store = Chroma(
        client=chroma_client,
        collection_name=MAIN_COLLECTION,
        embedding_function=FixedEmbeddings(),
        create_collection_if_not_exists=False,
    )
    wrapper_result = store.get(
        where={"ver_key": {"$in": active_keys}},
        where_document={"$regex": "(?i)" + re.escape(term)},
        include=["documents", "metadatas"],
        limit=2,
    )
    wrapper_ids, _, _ = get_result(wrapper_result)
    ev.check(
        "keyword", "langchain_wrapper_get_candidate_filter",
        len(wrapper_ids) == 2
        and all(meta["ver_key"] in active_keys for meta in wrapper_result["metadatas"]),
        "2 valid rows through langchain wrapper",
        {"ids": wrapper_ids, "ver_keys": meta_keys(wrapper_result)},
        "mirrors current VectorStore.keyword_search path",
    )


def experiment_switch_and_cleanup(ev: Evidence, db: MySQLHarness, collection,
                                  scenario: dict) -> None:
    ensure_active(db, 1, version_id(1, 1))
    ensure_active(db, 2, version_id(2, 1))
    conn = db.connect()
    try:
        before = snapshot(conn)
    finally:
        conn.close()
    query_vector = scenario["query_vector"]

    def vector(keys, k=4):
        result = collection.query(
            query_embeddings=[query_vector], n_results=k,
            where={"ver_key": {"$in": keys}},
            include=["metadatas", "distances"],
        )
        ids, metas, distances = query_result(result)
        return ids, metas, distances

    before_ids, before_metas, _ = vector(before["ver_keys"])
    ev.check(
        "switch", "before_switch_returns_v1",
        len(before_ids) == 4 and all(meta["version"] == 1 for meta in before_metas),
        "4 v1 chunks",
        {"ids": before_ids, "versions": [meta["version"] for meta in before_metas]},
        "pre-switch",
    )

    before_generation_a = before["generations"][1]
    before_generation_b = before["generations"][2]
    generation_a = ensure_active(db, 1, version_id(1, 2))
    generation_b = ensure_active(db, 2, version_id(2, 2))
    conn = db.connect()
    try:
        after = snapshot(conn)
    finally:
        conn.close()
    ev.check(
        "switch", "after_switch_both_docs_to_v2",
        after["ver_keys"] == ["1:v2", "2:v2"]
        and generation_a == before_generation_a + 1
        and generation_b == before_generation_b + 1,
        {"ver_keys": ["1:v2", "2:v2"],
         "generations": [before_generation_a + 1, before_generation_b + 1]},
        {"ver_keys": after["ver_keys"], "generations": [generation_a, generation_b]},
        "single-row pointer switches increment generation",
    )
    after_ids, after_metas, _ = vector(after["ver_keys"])
    ev.check(
        "switch", "after_switch_only_v2",
        len(after_ids) == 4 and all(meta["version"] == 2 for meta in after_metas),
        "4 v2 chunks",
        {"ids": after_ids, "versions": [meta["version"] for meta in after_metas]},
        "retired v1 is not selected by current keys",
    )
    keyword_after = keyword_get(
        collection, "T04A_ALPHA", 2,
        where={"ver_key": {"$in": after["ver_keys"]}},
    )
    keyword_after_ids, keyword_after_metas, _ = get_result(keyword_after)
    ev.check(
        "switch", "keyword_after_switch_only_v2",
        len(keyword_after_ids) == 2
        and all(meta["version"] == 2 for meta in keyword_after_metas),
        "2 v2 keyword rows",
        {"ids": keyword_after_ids,
         "versions": [meta["version"] for meta in keyword_after_metas]},
        "keyword path follows the switched effective keys",
    )

    old_ids, old_metas, _ = vector(before["ver_keys"])
    ev.check(
        "switch", "retired_v1_still_readable_with_old_keys",
        len(old_ids) == 4 and all(meta["version"] == 1 for meta in old_metas),
        "4 v1 chunks",
        {"ids": old_ids, "versions": [meta["version"] for meta in old_metas]},
        "in-flight old-key query before cleanup",
    )

    doc1_before_delete = collection.get(
        where={"$and": [{"doc_id": 1}, {"kind": "valid"}]},
        include=["metadatas"],
    )
    ev.check(
        "cleanup", "doc_id_wide_delete_would_remove_active",
        len(doc1_before_delete.get("ids", [])) == 4,
        "doc1 has 4 valid rows before targeted cleanup (v1+v2)",
        len(doc1_before_delete.get("ids", [])),
        "must not delete by doc_id alone",
    )

    # Targeted cleanup of the retired generation only.
    collection.delete(where={"$and": [{"doc_id": 1}, {"ver_key": "1:v1"}]})
    collection.delete(where={"$and": [{"doc_id": 2}, {"ver_key": "2:v1"}]})
    cleaned_old_ids, _, _ = vector(before["ver_keys"])
    ev.check(
        "cleanup", "after_retired_cleanup_old_keys_empty",
        cleaned_old_ids == [],
        [],
        cleaned_old_ids,
        "old-key query returns no rows, not stale data",
    )
    keyword_cleaned = keyword_get(
        collection, "T04A_ALPHA", 2,
        where={"ver_key": {"$in": before["ver_keys"]}},
    )
    keyword_cleaned_ids, _, _ = get_result(keyword_cleaned)
    ev.check(
        "cleanup", "keyword_old_keys_empty_after_cleanup",
        keyword_cleaned_ids == [],
        [],
        keyword_cleaned_ids,
        "keyword path also loses only the retired generation",
    )
    current_ids, current_metas, _ = vector(after["ver_keys"])
    ev.check(
        "cleanup", "active_v2_survives_targeted_cleanup",
        len(current_ids) == 4 and all(meta["version"] == 2 for meta in current_metas),
        "4 v2 chunks",
        current_ids,
        "targeted delete by doc_id + ver_key",
    )
    doc1_after = collection.get(
        where={"$and": [{"doc_id": 1}, {"kind": "valid"}]},
        include=["metadatas"],
    )
    ev.check(
        "cleanup", "doc1_active_rows_remain",
        len(doc1_after.get("ids", [])) == 2
        and all(meta["ver_key"] == "1:v2" for meta in doc1_after["metadatas"]),
        "2 rows, ver_key 1:v2",
        {"ids": doc1_after.get("ids", []),
         "ver_keys": meta_keys(doc1_after)},
        "targeted cleanup leaves active rows",
    )

    # Rollback after old chunks were deleted: the DB pointer can move back, but
    # the Chroma rows are gone, so rollback needs a reindex. Record the limit.
    generation = current_active(db, 1)[1]
    conn = db.connect()
    try:
        switch_version(conn, 1, version_id(1, 1), generation)
    finally:
        conn.close()
    rollback_ids, _, _ = vector(["1:v1"])
    ev.observed(
        "cleanup", "rollback_after_cleanup_requires_reindex",
        "rollback returns old rows",
        {"ids_after_rollback": rollback_ids},
        "doc1 v1 rows were already deleted; DB rollback alone yields missing results",
    )
    ensure_active(db, 1, version_id(1, 2))

    # Remove failed-version residue only after all filtering evidence is collected.
    residue_before = collection.get(where={"kind": "residue"}, include=["metadatas"])
    collection.delete(where={"ver_key": "1:v3"})
    collection.delete(where={"ver_key": "2:v3"})
    collection.delete(where={"ver_key": "3:v1"})
    residue_after = collection.get(where={"kind": "residue"}, include=["metadatas"])
    ev.check(
        "cleanup", "failed_residue_cleanup_by_version_key",
        len(residue_before.get("ids", [])) == 5 and residue_after.get("ids", []) == [],
        {"before": 5, "after": 0},
        {"before": len(residue_before.get("ids", [])),
         "after": len(residue_after.get("ids", []))},
        "residue is identifiable by ver_key and never selected",
    )
    final_ids, final_metas, _ = vector(["1:v2", "2:v2"])
    ev.check(
        "cleanup", "active_v2_after_residue_cleanup",
        len(final_ids) == 4 and all(meta["version"] == 2 for meta in final_metas),
        "4 v2 chunks",
        final_ids,
        "residue cleanup does not touch active version",
    )


def experiment_empty_set(ev: Evidence, db: MySQLHarness, collection) -> None:
    conn = db.connect()
    try:
        snap = snapshot(conn)
    finally:
        conn.close()
    ev.check(
        "empty", "failed_document_contributes_no_effective_ids",
        all("d3" not in cid for cid in snap["chunk_ids"])
        and all(row["doc_id"] != 3 for row in snap["maps"]),
        "doc3 absent",
        {"ver_keys": snap["ver_keys"], "chunk_ids": snap["chunk_ids"]},
        "empty effective set for doc3",
    )
    ev.check(
        "empty", "empty_filter_guard_short_circuits",
        build_version_filter([]) is None and short_circuit_empty([]) == [],
        {"filter": None, "result": []},
        {"filter": build_version_filter([]), "result": short_circuit_empty([])},
        "caller must return [] without querying Chroma",
    )

    try:
        collection.query(
            query_embeddings=[[1.0] + [0.0] * 7], n_results=2,
            where={"chunk_id": {"$in": []}}, include=["metadatas"],
        )
        error = ""
    except Exception as exc:  # noqa: BLE001 - record exact Chroma behavior
        error = f"{type(exc).__name__}: {exc}"
    ev.check(
        "empty", "chroma_query_empty_in_raises",
        "non-empty list" in error or "Expected" in error,
        "ValueError for empty $in",
        error[:220],
        "empty $in is not a valid filter",
    )

    try:
        collection.get(ids=[], include=["metadatas"])
        error_ids = ""
    except Exception as exc:  # noqa: BLE001
        error_ids = f"{type(exc).__name__}: {exc}"
    ev.check(
        "empty", "chroma_get_empty_ids_raises",
        "non-empty list" in error_ids or "Expected" in error_ids,
        "ValueError for empty ids",
        error_ids[:220],
        "empty ids is not a valid get",
    )

    try:
        collection.get(where={"ver_key": {"$in": []}}, include=["metadatas"])
        error_where = ""
    except Exception as exc:  # noqa: BLE001
        error_where = f"{type(exc).__name__}: {exc}"
    ev.check(
        "empty", "chroma_get_empty_in_raises",
        "non-empty list" in error_where or "Expected" in error_where,
        "ValueError for empty $in",
        error_where[:220],
        "keyword path must also short-circuit",
    )


def experiment_cross_store_failure(ev: Evidence, db: MySQLHarness, collection,
                                   scenario: dict) -> None:
    ensure_active(db, 1, version_id(1, 1))
    poison_vector = scenario["query_vector"]
    v4_ids = ["t04a-d1-v4-c0", "t04a-d1-v4-c1"]
    v4_metadatas = [
        {
            "kb_id": 1, "doc_id": 1, "version": 4, "ver_key": "1:v4",
            "chunk_id": cid, "seq": index, "kind": "residue",
            "version_status": "writing",
        }
        for index, cid in enumerate(v4_ids)
    ]
    collection.add(
        ids=v4_ids,
        embeddings=[poison_vector, poison_vector],
        documents=["ALPHA v4 poison c0", "ALPHA v4 poison c1"],
        metadatas=v4_metadatas,
    )

    # Chroma write succeeded, then the MySQL transaction fails and rolls back.
    conn = db.connect(autocommit=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO t04a_doc_version "
                "(id, doc_id, version_no, status, chunk_count, expected_chunk_count) "
                "VALUES (104, 1, 4, 'writing', 1, 2)"
            )
            cur.execute(
                "INSERT INTO t04a_chunk (id, doc_id, version_id, seq, status, content) "
                "VALUES (%s, 1, 104, 0, 'partial', %s)",
                (v4_ids[0], "ALPHA v4 poison c0"),
            )
        conn.rollback()
    finally:
        conn.close()

    check_conn = db.connect()
    try:
        with check_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS count FROM t04a_doc_version WHERE id=104")
            db_v4_count = int(cur.fetchone()["count"])
        snap = snapshot(check_conn)
    finally:
        check_conn.close()
    chroma_v4 = collection.get(where={"ver_key": "1:v4"}, include=["metadatas"])
    ev.check(
        "failure", "cross_store_rollback_leaves_chroma_residue",
        db_v4_count == 0 and len(chroma_v4.get("ids", [])) == 2,
        {"mysql_rows": 0, "chroma_rows": 2},
        {"mysql_rows": db_v4_count, "chroma_rows": len(chroma_v4.get("ids", []))},
        "no cross-store atomic transaction",
    )
    ev.check(
        "failure", "cross_store_residue_not_effective",
        snap["ver_keys"] == ["1:v1", "2:v1"]
        and all("t04a-d1-v4" not in cid for cid in snap["chunk_ids"]),
        ["1:v1", "2:v1"],
        snap["ver_keys"],
        "effective mapping ignores residue",
    )
    unfiltered = collection.query(
        query_embeddings=[poison_vector], n_results=2,
        include=["metadatas"],
    )
    _, unfiltered_metas, _ = query_result(unfiltered)
    ev.check(
        "failure", "cross_store_residue_appears_without_filter",
        len(unfiltered_metas) == 2
        and all(meta.get("kind") == "residue" for meta in unfiltered_metas),
        "2 residue rows (any failed generation; v4 presence checked separately)",
        [meta.get("ver_key") for meta in unfiltered_metas],
        "residue is hidden only by the effective filter",
    )
    collection.delete(where={"ver_key": "1:v4"})
    ev.check(
        "failure", "cross_store_residue_cleanup",
        collection.get(where={"ver_key": "1:v4"}, include=[]).get("ids", []) == []
        and collection.get(where={"ver_key": "1:v1"}, include=[]).get("ids", []) != [],
        {"v4": 0, "v1": ">0"},
        {"v4": len(collection.get(where={"ver_key": "1:v4"}, include=[]).get("ids", [])),
         "v1": len(collection.get(where={"ver_key": "1:v1"}, include=[]).get("ids", []))},
        "delete by ver_key leaves active v1",
    )

    # Partial Chroma write: one row written, then the writer fails.
    collection.add(
        ids=[v4_ids[0]], embeddings=[poison_vector],
        documents=["ALPHA v4 poison c0"], metadatas=[v4_metadatas[0]],
    )
    partial_count = len(collection.get(where={"ver_key": "1:v4"}, include=[]).get("ids", []))
    ev.check(
        "failure", "partial_chroma_write_leaves_single_residue",
        partial_count == 1,
        1, partial_count,
        "simulated writer failure after one row",
    )
    collection.delete(where={"ver_key": "1:v4"})

    # A committed 'writing' version (simulated crash before cleanup) is not effective.
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO t04a_doc_version "
                "(id, doc_id, version_no, status, chunk_count, expected_chunk_count) "
                "VALUES (104, 1, 4, 'writing', 1, 2)"
            )
            cur.execute(
                "INSERT INTO t04a_chunk (id, doc_id, version_id, seq, status, content) "
                "VALUES (%s, 1, 104, 0, 'partial', %s)",
                (v4_ids[0], "ALPHA v4 poison c0"),
            )
    finally:
        conn.commit()
        conn.close()
    conn = db.connect()
    try:
        snap = snapshot(conn)
    finally:
        conn.close()
    ev.check(
        "failure", "persisted_writing_version_not_effective",
        snap["ver_keys"] == ["1:v1", "2:v1"]
        and all("v4" not in cid for cid in snap["chunk_ids"]),
        ["1:v1", "2:v1"],
        snap["ver_keys"],
        "status/chunk-count guard hides crashed candidate",
    )
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM t04a_chunk WHERE version_id=104")
            cur.execute("DELETE FROM t04a_doc_version WHERE id=104")
    finally:
        conn.commit()
        conn.close()
    cleaned = snapshot_db(db)
    ev.check(
        "failure", "crashed_candidate_db_cleanup",
        cleaned["ver_keys"] == ["1:v1", "2:v1"],
        ["1:v1", "2:v1"],
        cleaned["ver_keys"],
        "cleanup removed only the v4 candidate; the v1 pointer was never moved",
    )
    ensure_active(db, 1, version_id(1, 1))


def experiment_inflight_stale_read(ev: Evidence, db: MySQLHarness, collection,
                                   scenario: dict) -> None:
    ensure_active(db, 1, version_id(1, 1))
    ensure_active(db, 2, version_id(2, 1))
    conn = db.connect()
    try:
        old = snapshot(conn)
    finally:
        conn.close()

    def vector(keys):
        result = collection.query(
            query_embeddings=[scenario["query_vector"]], n_results=4,
            where={"ver_key": {"$in": keys}}, include=["metadatas"],
        )
        ids, metas, _ = query_result(result)
        return ids, metas

    old_ids, old_metas = vector(old["ver_keys"])
    generation_a = old["generations"][1]
    generation_b = old["generations"][2]
    conn = db.connect()
    try:
        switch_version(conn, 1, version_id(1, 2), generation_a)
    finally:
        conn.close()
    conn = db.connect()
    try:
        switch_version(conn, 2, version_id(2, 2), generation_b)
    finally:
        conn.close()
    conn = db.connect()
    try:
        latest = snapshot(conn)
    finally:
        conn.close()

    stale_ids, stale_metas = vector(old["ver_keys"])
    fresh_ids, fresh_metas = vector(latest["ver_keys"])
    ev.check(
        "concurrency", "inflight_query_can_read_old_version",
        len(old_ids) == 4 and all(meta["version"] == 1 for meta in old_metas)
        and len(stale_ids) == 4 and all(meta["version"] == 1 for meta in stale_metas),
        "old-key query returns v1 before and after switch",
        {"old": [meta["version"] for meta in old_metas],
         "stale": [meta["version"] for meta in stale_metas]},
        "old generation remains readable until cleanup",
    )
    ev.check(
        "concurrency", "generation_change_detected",
        latest["generations"][1] != old["generations"][1],
        {"old_generation": old["generations"][1],
         "new_generation": latest["generations"][1]},
        {"old_generation": old["generations"][1],
         "new_generation": latest["generations"][1]},
        "optimistic recheck can discard the stale result",
    )
    ev.check(
        "concurrency", "retry_with_new_generation_returns_v2",
        len(fresh_ids) == 4 and all(meta["version"] == 2 for meta in fresh_metas)
        and set(meta["ver_key"] for meta in fresh_metas) == {"1:v2", "2:v2"},
        "4 v2 chunks across both docs",
        {"ids": fresh_ids, "versions": [meta["version"] for meta in fresh_metas]},
        "retry uses latest effective snapshot",
    )
    keyword_stale = keyword_get(
        collection, "T04A_ALPHA", 2,
        where={"ver_key": {"$in": old["ver_keys"]}},
    )
    keyword_fresh = keyword_get(
        collection, "T04A_ALPHA", 2,
        where={"ver_key": {"$in": latest["ver_keys"]}},
    )
    keyword_stale_ids, keyword_stale_metas, _ = get_result(keyword_stale)
    keyword_fresh_ids, keyword_fresh_metas, _ = get_result(keyword_fresh)
    ev.check(
        "concurrency", "keyword_inflight_old_and_retry",
        len(keyword_stale_ids) == 2
        and all(meta["version"] == 1 for meta in keyword_stale_metas)
        and len(keyword_fresh_ids) == 2
        and all(meta["version"] == 2 for meta in keyword_fresh_metas),
        {"stale": 2, "fresh": 2},
        {"stale_ids": keyword_stale_ids, "stale_versions":
         [meta["version"] for meta in keyword_stale_metas],
         "fresh_ids": keyword_fresh_ids,
         "fresh_versions": [meta["version"] for meta in keyword_fresh_metas]},
        "keyword path has the same old-generation visibility",
    )
    ensure_active(db, 1, version_id(1, 1))
    ensure_active(db, 2, version_id(2, 1))


def experiment_legacy_backfill(ev: Evidence, chroma_client, scenario: dict) -> None:
    try:
        chroma_client.delete_collection(LEGACY_COLLECTION)
    except Exception:  # noqa: BLE001 - collection may not exist
        pass
    collection = chroma_client.get_or_create_collection(
        name=LEGACY_COLLECTION, metadata={"hnsw:space": "cosine"},
    )
    legacy = scenario["legacy_chunk"]
    collection.add(
        ids=[legacy["id"]],
        embeddings=[legacy["vector"]],
        documents=[legacy["text"]],
        metadatas=[{
            "doc_id": legacy["doc_id"],
            "kb_id": 1,
            "file_name": legacy["file_name"],
            "kind": "legacy",
        }],
    )
    before_filter = collection.get(
        where={"ver_key": {"$in": ["1:v1"]}}, include=["metadatas"]
    )
    before = collection.get(ids=[legacy["id"]], include=["documents", "embeddings"])
    collection.update(
        ids=[legacy["id"]],
        metadatas=[{
            "doc_id": legacy["doc_id"],
            "kb_id": 1,
            "file_name": legacy["file_name"],
            "kind": "legacy",
            "ver_key": "1:v1",
            "chunk_id": legacy["id"],
            "version": 1,
        }],
    )
    after_filter = collection.get(
        where={"ver_key": {"$in": ["1:v1"]}}, include=["metadatas"]
    )
    after = collection.get(ids=[legacy["id"]], include=["documents", "embeddings"])
    before_embedding = before["embeddings"][0]
    after_embedding = after["embeddings"][0]
    same_embedding = all(
        math.isclose(float(a), float(b), rel_tol=0.0, abs_tol=1e-6)
        for a, b in zip(before_embedding, after_embedding)
    )
    ev.check(
        "migration", "legacy_row_not_selected_before_metadata_backfill",
        before_filter.get("ids", []) == [],
        [], before_filter.get("ids", []),
        "legacy row has no ver_key",
    )
    ev.check(
        "migration", "metadata_update_makes_legacy_row_selectable",
        after_filter.get("ids", []) == [legacy["id"]],
        [legacy["id"]], after_filter.get("ids", []),
        "collection.update metadata only",
    )
    ev.check(
        "migration", "backfill_preserves_document_and_embedding",
        before["documents"] == after["documents"] and same_embedding,
        {"document_same": True, "embedding_same": True},
        {"document_same": before["documents"] == after["documents"],
         "embedding_same": same_embedding},
        "no re-embedding needed for existing rows",
    )


def experiment_scale(ev: Evidence, chroma_client, scenario: dict,
                     chunk_count: int, iterations: int) -> None:
    try:
        chroma_client.delete_collection(SCALE_COLLECTION)
    except Exception:  # noqa: BLE001
        pass
    collection = chroma_client.get_or_create_collection(
        name=SCALE_COLLECTION, metadata={"hnsw:space": "cosine"},
    )
    total = max(20, int(chunk_count))
    ids = [f"t04a-scale-{index:05d}" for index in range(total)]
    metadatas = []
    embeddings = []
    documents = []
    for index, cid in enumerate(ids):
        doc_id = index // 2
        a = (index % 97) / 97.0
        b = (index % 31) / 31.0
        embeddings.append([1.0 - a, a, b, 0.01, 0.0, 0.0, 0.0, 0.0])
        metadatas.append({
            "kb_id": 1,
            "doc_id": doc_id,
            "version": 1,
            "ver_key": f"{doc_id}:v1",
            "chunk_id": cid,
            "kind": "valid",
        })
        documents.append(f"{SCALE_TOKEN} chunk {index}")
    for start in range(0, total, 200):
        collection.add(
            ids=ids[start:start + 200],
            embeddings=embeddings[start:start + 200],
            documents=documents[start:start + 200],
            metadatas=metadatas[start:start + 200],
        )
    ver_keys = []
    for index in range(total):
        key = f"{index // 2}:v1"
        if key not in ver_keys:
            ver_keys.append(key)
    query_vector = scenario["query_vector"]

    id_result, id_ms = timed_call(
        lambda: collection.query(
            query_embeddings=[query_vector], n_results=2,
            where={"chunk_id": {"$in": ids}}, include=["metadatas"],
        ),
        iterations,
    )
    key_result, key_ms = timed_call(
        lambda: collection.query(
            query_embeddings=[query_vector], n_results=2,
            where={"ver_key": {"$in": ver_keys}}, include=["metadatas"],
        ),
        iterations,
    )
    id_ids, id_metas, _ = query_result(id_result)
    key_ids, key_metas, _ = query_result(key_result)
    ev.check(
        "scale", "large_chunk_id_allowlist_works",
        len(id_ids) == 2 and all(meta["kind"] == "valid" for meta in id_metas),
        "2 valid rows",
        {"ids": id_ids, "count": total, "median_ms": id_ms},
        f"chunk_id $in n={total}",
    )
    ev.check(
        "scale", "large_version_key_allowlist_works",
        len(key_ids) == 2 and all(meta["kind"] == "valid" for meta in key_metas),
        "2 valid rows",
        {"ids": key_ids, "count": len(ver_keys), "median_ms": key_ms},
        f"ver_key $in n={len(ver_keys)}",
    )
    ev.check(
        "scale", "allowlist_size_ratio",
        len(ver_keys) * 2 == total,
        {"chunk_id_values": total, "ver_key_values": total // 2},
        {"chunk_id_values": len(ids), "ver_key_values": len(ver_keys)},
        f"version keys are {len(ver_keys)} vs {len(ids)} chunk IDs",
    )
    keyword_id, keyword_id_ms = timed_call(
        lambda: keyword_get(collection, SCALE_TOKEN, 2,
                            where={"chunk_id": {"$in": ids}}),
        iterations,
    )
    keyword_direct, keyword_direct_ms = timed_call(
        lambda: keyword_get(collection, SCALE_TOKEN, 2, ids=ids),
        iterations,
    )
    keyword_ids, _, _ = get_result(keyword_id)
    direct_ids, _, _ = get_result(keyword_direct)
    ev.check(
        "scale", "large_keyword_allowlist_works",
        len(keyword_ids) == 2 and len(direct_ids) == 2,
        {"metadata_where": 2, "direct_ids": 2},
        {"metadata_where": len(keyword_ids), "direct_ids": len(direct_ids),
         "where_ms": keyword_id_ms, "ids_ms": keyword_direct_ms},
        "regex + large candidate allowlist",
    )
    ev.check(
        "scale", "scale_collection_count",
        collection.count() == total,
        total, collection.count(),
        "synthetic scale collection",
    )
    ev.observed(
        "scale", "production_scale_not_measured",
        "production embedding dimension and collection size",
        {"chunks": total, "docs": len(ver_keys), "vector_dim": scenario["vector_dim"]},
        "8-d fixed vectors; indicative only, not a production benchmark",
    )


def write_report(report_path: Path, ev: Evidence, config, chroma_dir: Path,
                 mysql_version: str, seeded: dict, scenario: dict) -> None:
    try:
        import chromadb
        chromadb_version = chromadb.__version__
    except Exception:  # noqa: BLE001
        chromadb_version = "unknown"
    try:
        langchain_chroma_version = metadata.version("langchain-chroma")
    except metadata.PackageNotFoundError:
        langchain_chroma_version = "not-installed"

    report = {
        "scenario_id": scenario["scenario_id"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "mysql": mysql_version,
            "chromadb": chromadb_version,
            "langchain_chroma": langchain_chroma_version,
            "fixed_vectors": True,
            "vector_dim": scenario["vector_dim"],
            "ollama_used": False,
        },
        "isolation": {
            "db_name": TEST_DB_NAME,
            "chroma_dir": str(chroma_dir),
            "report": str(report_path),
            "real_db_touched": False,
            "real_chroma_touched": False,
            "real_uploads_touched": False,
        },
        "safety_guard": {
            "config_db_name": config.DB_NAME,
            "runtime_dir": str(RUNTIME_DIR),
            "reset_only_isolated_targets": True,
        },
        "scenario": {
            "path": str(SCENARIO_FILE),
            "sha256": sha256_file(SCENARIO_FILE),
            "documents": len(scenario["documents"]) + 1,
            "versions": sum(len(doc["versions"]) for doc in scenario["documents"])
                        + len(scenario["failed_document"]["versions"]),
            "seeded": seeded,
            "query_vector": scenario["query_vector"],
        },
        "checks": ev.checks,
        "summary": ev.summary(),
        "limitations": [
            "Local PersistentClient only; no multi-process or networked Chroma contention was tested.",
            "The scale check uses 8-dimensional fixed vectors and 1200 synthetic chunks; it is not a production embedding or latency benchmark.",
            "No real product code path was modified; the langchain_chroma wrapper call mirrors VectorStore.search/keyword_search but runs against the synthetic collection.",
            "Failure and concurrency are simulated with separate MySQL connections and exceptions/rollbacks; no process was killed and no OS crash was induced.",
            "Only Chroma 1.5.9 and langchain-chroma 1.1.0 were verified; other versions may change filter or empty-set behavior.",
            "Empty $in and empty ids currently raise ValueError, so callers must short-circuit before issuing a query.",
            "The metadata-only backfill was verified on one legacy row; batch migration performance and idempotency are not measured.",
            "No migration, rollback, cleanup, or product schema change was applied outside the isolated t04a database.",
        ],
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main() -> int:
    args = parse_args()
    if not args.reset:
        raise SystemExit(
            "refusing to run without --reset: this probe recreates only "
            f"{TEST_DB_NAME} and {RUNTIME_DIR}"
        )
    prepare_env()
    config = load_config()
    report_path = resolve_report_path(args.report)
    reset_runtime()
    chroma_dir = RUNTIME_DIR / "chroma"
    chroma_dir.mkdir(parents=True, exist_ok=True)

    scenario = load_scenario()
    ev = Evidence()
    db = MySQLHarness(config)
    mysql_version = db.recreate_database()
    conn = db.connect()
    try:
        setup_schema(conn)
        seeded = seed_mysql(conn, scenario)
    finally:
        conn.close()

    experiment_safety_and_setup(ev, config, chroma_dir, report_path, seeded)

    chroma_client = make_chroma_client(chroma_dir)
    collection = chroma_client.get_or_create_collection(
        name=MAIN_COLLECTION, metadata={"hnsw:space": "cosine"},
    )
    seed_main_collection(collection, scenario)

    experiment_mysql_mapping(ev, db)
    experiment_vector_candidate_filtering(ev, db, collection, chroma_client, scenario)
    experiment_keyword_candidate_filtering(ev, db, collection, chroma_client, scenario)
    experiment_transaction_failure(ev, db)
    experiment_concurrent_snapshots(ev, db)
    experiment_inflight_stale_read(ev, db, collection, scenario)
    experiment_cross_store_failure(ev, db, collection, scenario)
    experiment_switch_and_cleanup(ev, db, collection, scenario)
    experiment_empty_set(ev, db, collection)
    experiment_legacy_backfill(ev, chroma_client, scenario)
    experiment_scale(ev, chroma_client, scenario, args.scale_chunks, args.iterations)

    write_report(report_path, ev, config, chroma_dir,
                 mysql_version, seeded, scenario)
    summary = ev.summary()
    print(
        f"T04a: {summary['pass']} pass / {summary['fail']} fail / "
        f"{summary['observed']} observed; report={report_path}"
    )
    return 0 if summary["fail"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
