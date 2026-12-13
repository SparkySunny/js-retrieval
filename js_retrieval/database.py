from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


EXTRACTOR_VERSION = "api-v5"


SCHEMA = """
CREATE TABLE IF NOT EXISTS roots (
    root_path TEXT PRIMARY KEY,
    last_scan TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    root_path TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    parser TEXT NOT NULL,
    parse_error TEXT NOT NULL DEFAULT '',
    extractor_version TEXT NOT NULL DEFAULT '',
    indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS files_root_idx ON files(root_path);
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    root_path TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    module_id TEXT NOT NULL,
    chunk_ids TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    start_offset_utf16 INTEGER NOT NULL,
    end_offset_utf16 INTEGER NOT NULL,
    parser TEXT NOT NULL,
    doc TEXT NOT NULL,
    refs_json TEXT NOT NULL,
    code TEXT NOT NULL,
    search_text TEXT NOT NULL,
    embedding BLOB,
    embedding_dims INTEGER,
    embedding_model TEXT
);
CREATE INDEX IF NOT EXISTS chunks_path_idx ON chunks(path);
CREATE INDEX IF NOT EXISTS chunks_root_module_idx ON chunks(root_path, module_id);
CREATE INDEX IF NOT EXISTS chunks_symbol_idx ON chunks(symbol);
CREATE TABLE IF NOT EXISTS api_candidates (
    id TEXT PRIMARY KEY,
    chunk_id TEXT NOT NULL,
    path TEXT NOT NULL,
    root_path TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    method TEXT NOT NULL,
    url TEXT NOT NULL,
    api_path TEXT NOT NULL,
    host TEXT NOT NULL,
    base_url TEXT NOT NULL,
    kind TEXT NOT NULL,
    params_json TEXT NOT NULL,
    body_fields_json TEXT NOT NULL,
    response_fields_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    start_offset_utf16 INTEGER NOT NULL,
    end_offset_utf16 INTEGER NOT NULL,
    evidence TEXT NOT NULL,
    search_text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS api_candidates_path_idx ON api_candidates(api_path);
CREATE INDEX IF NOT EXISTS api_candidates_method_idx ON api_candidates(method);
CREATE INDEX IF NOT EXISTS api_candidates_root_idx ON api_candidates(root_path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    path,
    rel_path,
    symbol,
    module_id,
    kind,
    doc,
    search_text,
    tokenize='unicode61 remove_diacritics 2'
);
CREATE VIRTUAL TABLE IF NOT EXISTS api_fts USING fts5(
    api_id UNINDEXED,
    method,
    url,
    api_path,
    host,
    base_url,
    kind,
    params,
    body_fields,
    response_fields,
    search_text,
    tokenize='unicode61 remove_diacritics 2'
);
"""


_ENSURED: set[str] = set()   # 建库/迁移每进程每路径一次: 查询工具每次调用都重连, DDL 不能跟着跑


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path).expanduser().resolve()
    key = str(path)
    fresh = key not in _ENSURED
    if fresh:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")   # 连接级, 每连接都要
    if fresh:
        # WAL 落在库文件头一次成型; DDL 全 IF NOT EXISTS, 幂等
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
        if "extractor_version" not in columns:
            conn.execute("ALTER TABLE files ADD COLUMN extractor_version TEXT NOT NULL DEFAULT ''")
            conn.commit()
        _ENSURED.add(key)
    return conn


def require_known_root(conn: sqlite3.Connection, root_path: str | None) -> None:
    """查询侧 root_path 硬门槛: 不在 roots 表就报错, 不返回静默空结果。"""
    if not root_path:
        return
    hit = conn.execute("SELECT 1 FROM roots WHERE root_path=?", (root_path,)).fetchone()
    if not hit:
        # 列 project_dir 短形态: 全路径列 22 个根要 2KB+, 且 agent 寻址用的本来就是短形态
        from . import config
        known = sorted(config.project_dir(row[0]) for row in conn.execute("SELECT root_path FROM roots"))
        raise ValueError(f"root_path {root_path!r} matches no indexed root; indexed roots: {known}")


def replace_file(
    conn: sqlite3.Connection,
    *,
    root_path: str,
    path: str,
    rel_path: str,
    sha256: str,
    size_bytes: int,
    mtime_ns: int,
    parser: str,
    parse_error: str,
    extractor_version: str,
    chunks: list[dict[str, Any]],
) -> None:
    with conn:
        old_ids = [row[0] for row in conn.execute("SELECT id FROM chunks WHERE path=?", (path,))]
        old_api_ids = [row[0] for row in conn.execute("SELECT id FROM api_candidates WHERE path=?", (path,))]
        if old_ids:
            conn.executemany("DELETE FROM chunks_fts WHERE chunk_id=?", ((chunk_id,) for chunk_id in old_ids))
            conn.execute("DELETE FROM chunks WHERE path=?", (path,))
        if old_api_ids:
            conn.executemany("DELETE FROM api_fts WHERE api_id=?", ((api_id,) for api_id in old_api_ids))
            conn.execute("DELETE FROM api_candidates WHERE path=?", (path,))

        conn.execute(
            """INSERT INTO files(path, root_path, rel_path, sha256, size_bytes, mtime_ns, parser, parse_error, extractor_version, indexed_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(path) DO UPDATE SET root_path=excluded.root_path, rel_path=excluded.rel_path,
                 sha256=excluded.sha256, size_bytes=excluded.size_bytes, mtime_ns=excluded.mtime_ns,
                 parser=excluded.parser, parse_error=excluded.parse_error, extractor_version=excluded.extractor_version,
                 indexed_at=CURRENT_TIMESTAMP""",
            (path, root_path, rel_path, sha256, size_bytes, mtime_ns, parser, parse_error, extractor_version),
        )

        # parse_error 文件也走这里: indexer 为它们生成整文件 raw 兜底切片
        for chunk in chunks:
            conn.execute(
                """INSERT INTO chunks(
                    id, path, root_path, rel_path, source_hash, kind, symbol, module_id, chunk_ids,
                    start_line, end_line, start_offset_utf16, end_offset_utf16, parser, doc, refs_json,
                    code, search_text, embedding, embedding_dims, embedding_model
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chunk["id"], path, root_path, rel_path, sha256, chunk["kind"], chunk["symbol"],
                    chunk["module_id"], chunk["chunk_ids"], chunk["start_line"], chunk["end_line"],
                    chunk["start_offset_utf16"], chunk["end_offset_utf16"], chunk["parser"], chunk["doc"],
                    chunk["refs_json"], chunk["code"], chunk["search_text"], chunk.get("embedding"),
                    chunk.get("embedding_dims"), chunk.get("embedding_model"),
                ),
            )
            conn.execute(
                """INSERT INTO chunks_fts(chunk_id, path, rel_path, symbol, module_id, kind, doc, search_text)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                (chunk["id"], path, rel_path, chunk["symbol"], chunk["module_id"], chunk["kind"], chunk["doc"], chunk["search_text"]),
            )
            for api in chunk.get("apis", []):
                conn.execute(
                    """INSERT INTO api_candidates(
                        id, chunk_id, path, root_path, rel_path, source_hash, method, url, api_path, host, base_url,
                        kind, params_json, body_fields_json, response_fields_json, confidence,
                        start_offset_utf16, end_offset_utf16, evidence, search_text
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        api["id"], chunk["id"], path, root_path, rel_path, sha256, api["method"], api["url"],
                        api["path"], api["host"], api["base_url"], api["kind"], api["params_json"],
                        api["body_fields_json"], api["response_fields_json"], api["confidence"],
                        api["start_offset_utf16"], api["end_offset_utf16"], api["evidence"], api["search_text"],
                    ),
                )
                conn.execute(
                    """INSERT INTO api_fts(api_id, method, url, api_path, host, base_url, kind, params,
                       body_fields, response_fields, search_text) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        api["id"], api["method"], api["url"], api["path"], api["host"], api["base_url"],
                        api["kind"], api["params_text"], api["body_fields_text"], api["response_fields_text"], api["search_text"],
                    ),
                )


def relocate_root(conn: sqlite3.Connection, source_root: str, target_root: str) -> dict[str, int]:
    """Fix stored paths after a root directory moved on disk.

    The caller moves the files first; this rewrites ``path``/``root_path`` in
    files, chunks, api_candidates and chunks_fts, and swaps the roots row.
    Chunk ids are left as-is (they stay unique per stable material), so this
    is metadata-only and reversible by relocating back.
    """
    rows = conn.execute("SELECT path, rel_path FROM files WHERE root_path=?", (source_root,)).fetchall()
    if not rows:
        raise ValueError(f"no indexed files under root: {source_root}")
    moved = 0
    with conn:
        for row in rows:
            old_full = row["path"]
            new_full = str(Path(target_root) / row["rel_path"])
            conn.execute("UPDATE files SET path=?, root_path=? WHERE path=?", (new_full, target_root, old_full))
            conn.execute("UPDATE chunks SET path=?, root_path=? WHERE path=?", (new_full, target_root, old_full))
            conn.execute("UPDATE api_candidates SET path=?, root_path=? WHERE path=?", (new_full, target_root, old_full))
            conn.execute("UPDATE chunks_fts SET path=? WHERE path=?", (new_full, old_full))
            moved += 1
        conn.execute("DELETE FROM roots WHERE root_path=?", (source_root,))
        conn.execute(
            "INSERT INTO roots(root_path, last_scan) VALUES(?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(root_path) DO UPDATE SET last_scan=CURRENT_TIMESTAMP",
            (target_root,),
        )
    return {"files_relocated": moved, "from_root": source_root, "to_root": target_root}


def remove_missing_files(conn: sqlite3.Connection, root_path: str, present_paths: set[str]) -> int:
    rows = conn.execute("SELECT path FROM files WHERE root_path=?", (root_path,)).fetchall()
    missing = [row[0] for row in rows if row[0] not in present_paths]
    with conn:
        for path in missing:
            ids = [row[0] for row in conn.execute("SELECT id FROM chunks WHERE path=?", (path,))]
            if ids:
                conn.executemany("DELETE FROM chunks_fts WHERE chunk_id=?", ((chunk_id,) for chunk_id in ids))
                conn.execute("DELETE FROM chunks WHERE path=?", (path,))
            api_ids = [row[0] for row in conn.execute("SELECT id FROM api_candidates WHERE path=?", (path,))]
            if api_ids:
                conn.executemany("DELETE FROM api_fts WHERE api_id=?", ((api_id,) for api_id in api_ids))
                conn.execute("DELETE FROM api_candidates WHERE path=?", (path,))
            conn.execute("DELETE FROM files WHERE path=?", (path,))
        conn.execute(
            "INSERT INTO roots(root_path, last_scan) VALUES(?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(root_path) DO UPDATE SET last_scan=CURRENT_TIMESTAMP",
            (root_path,),
        )
    return len(missing)

