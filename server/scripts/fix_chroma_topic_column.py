"""一次性运维修复：为被新版 chromadb 迁移过的本地库补回 0.4.x 需要的 topic 列。

背景：本地 chroma.sqlite3 曾被 chromadb>=0.5 打开并执行到 sysdb 迁移
00005-remove-topic（删除 collections/segments 的 topic 列）；而本项目锁定
chromadb 0.4.24，其 sysdb 查询仍 SELECT collections.topic / segments.topic，
导致列出集合报 "no such column: collections.topic"，/runtime/bootstrap 降级。

本脚本按 0.4.24 的期望补回两列并回填 topic 值（格式与
chromadb.ingest.impl.utils.create_topic_name 一致：
persistent://<tenant>/<database>/<collection_id>）。

用法（先停掉后端三进程，避免 SQLite 锁竞争）：
    python server/scripts/fix_chroma_topic_column.py [chroma_dir ...]

不带参数时默认扫描：data/vectors、data/memories、server/data/vectors、
server/data/memories（相对仓库根）。修复前会在同目录生成
chroma.sqlite3.bak-<时间戳> 备份（含 -wal/-shm 伴随文件）。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_DIRS = [
    "data/vectors",
    "data/memories",
    "server/data/vectors",
    "server/data/memories",
]

TENANT = "default_tenant"
DATABASE = "default_database"


def _columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in con.execute(f"PRAGMA table_info({table})")]


def _backup(db_file: Path) -> list[Path]:
    stamp = time.strftime("%Y%m%d%H%M%S")
    copied: list[Path] = []
    for suffix in ("", "-wal", "-shm"):
        src = db_file.parent / (db_file.name + suffix)
        if src.exists():
            dst = db_file.parent / f"{db_file.name}.bak-{stamp}{suffix}"
            shutil.copy2(src, dst)
            copied.append(dst)
    return copied


def repair(chroma_dir: Path) -> str:
    db_file = chroma_dir / "chroma.sqlite3"
    if not db_file.exists():
        return "skip (no chroma.sqlite3)"

    con = sqlite3.connect(db_file)
    try:
        cols = _columns(con, "collections")
        if "topic" in cols:
            return "skip (topic column already present)"

        sysdb_version = 0
        try:
            row = con.execute(
                "SELECT MAX(version) FROM migrations WHERE dir = 'sysdb'"
            ).fetchone()
            sysdb_version = int(row[0] or 0)
        except sqlite3.Error:
            pass
        if sysdb_version < 5:
            return f"skip (sysdb version {sysdb_version} < 5, not the remove-topic migration)"

        backups = _backup(db_file)

        con.execute("ALTER TABLE collections ADD COLUMN topic TEXT NOT NULL DEFAULT ''")
        con.execute(
            "UPDATE collections SET topic = 'persistent://' || ? || '/' || ? || '/' || id",
            (TENANT, DATABASE),
        )
        n_collections = con.execute("SELECT changes()").fetchone()[0]

        n_segments = 0
        if "topic" not in _columns(con, "segments"):
            con.execute("ALTER TABLE segments ADD COLUMN topic TEXT")
            n_segments = -1  # nullable, no backfill needed

        con.commit()
        detail = (
            f"repaired: collections.topic backfilled for {n_collections} rows, "
            f"segments.topic added ({'nullable' if n_segments == -1 else 'backfilled'})"
        )
        return f"{detail}; backups: {', '.join(p.name for p in backups) or 'none'}"
    finally:
        con.close()


def main(argv: list[str]) -> int:
    root = Path(__file__).resolve().parents[2]
    dirs = [Path(a) for a in argv[1:]] or [root / d for d in DEFAULT_DIRS]
    failed = False
    for d in dirs:
        try:
            print(f"{d}: {repair(d)}")
        except Exception as exc:  # noqa: BLE001 - 运维脚本逐目录报告
            failed = True
            print(f"{d}: ERROR {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
