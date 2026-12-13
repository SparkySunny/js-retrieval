from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from .config import extractor_path
from .database import EXTRACTOR_VERSION, connect, remove_missing_files, replace_file
from .embeddings import DEFAULT_MODEL, LocalEmbedder, MAX_EMBED_CHARS, pack_vector


EXTENSIONS = {".js", ".mjs", ".cjs", ".ts", ".tsx"}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".next", "coverage"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def iter_sources(root: Path, include_node_modules: bool):
    skipped = SKIP_DIRS - ({"node_modules"} if include_node_modules else set())
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skipped and not (Path(current) / d).is_symlink())
        for name in sorted(names):
            path = Path(current) / name
            if path.suffix.lower() in EXTENSIONS and not path.is_symlink() and path.is_file():
                yield path


def _extractor_process() -> subprocess.Popen[str]:
    return subprocess.Popen(
        ["node", str(extractor_path())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )


def _read_extraction(process: subprocess.Popen[str], path: Path, request_id: int) -> dict[str, Any]:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(json.dumps({"request_id": request_id, "path": str(path.resolve())}, ensure_ascii=False) + "\n")
    process.stdin.flush()
    line = process.stdout.readline()
    if not line:
        stderr = process.stderr.read() if process.stderr else ""
        raise RuntimeError(f"AST extractor exited unexpectedly: {stderr.strip()}")
    result = json.loads(line)
    if result.get("request_id") != request_id:
        raise RuntimeError(f"AST extractor response mismatch for {path}")
    return result


def index_root(
    root: str | Path,
    db_path: str | Path,
    *,
    with_embeddings: bool = True,
    include_node_modules: bool = False,
    force: bool = False,
    embedder: LocalEmbedder | None = None,
) -> dict[str, int | str | list[str]]:
    """Incrementally index one source root.

    ``embedder`` lets a long-lived caller (the MCP server) reuse an already
    loaded model instance instead of paying the ONNX load on every call; it
    must use the same model as JS_RETRIEVAL_MODEL.
    """
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise ValueError(f"source root is not a directory: {root_path}")
    canonical_root = str(root_path)
    conn = connect(db_path)
    model_name = os.environ.get("JS_RETRIEVAL_MODEL", DEFAULT_MODEL)
    files_seen = files_changed = chunks_written = parse_errors = skipped = 0
    encoding_warnings: list[str] = []
    present: set[str] = set()
    process = _extractor_process()
    try:
        for request_id, path in enumerate(iter_sources(root_path, include_node_modules), start=1):
            files_seen += 1
            full_path = str(path.resolve())
            present.add(full_path)
            rel_path = path.relative_to(root_path).as_posix()
            stat = path.stat()
            digest = sha256_file(path)
            existing = conn.execute("SELECT sha256, parse_error, extractor_version FROM files WHERE path=?", (full_path,)).fetchone()
            embedding_incomplete = False
            if with_embeddings:
                embedding_incomplete = conn.execute(
                    "SELECT 1 FROM chunks WHERE path=? AND (embedding IS NULL OR embedding_model<>?) LIMIT 1",
                    (full_path, model_name),
                ).fetchone() is not None
            if not force and existing and existing["sha256"] == digest and existing["extractor_version"] == EXTRACTOR_VERSION:
                if not existing["parse_error"] and not embedding_incomplete:
                    skipped += 1
                    continue
                if existing["parse_error"] and conn.execute(
                        "SELECT 1 FROM chunks WHERE path=? LIMIT 1", (full_path,)).fetchone() is not None:
                    skipped += 1  # 解析失败文件已有 raw 兜底切片且内容未变, 不重跑
                    continue

            # 非 UTF-8 源码(实测现场存在 GBK 编码源码): 中文以 mojibake 入索引, grep 必假阴性。
            # 只警告不转码(真值规则: 原文件只读), 处置是 <原名>.utf8.js 副本入索引; 只探新/变更文件。
            try:
                path.read_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                encoding_warnings.append(
                    f"{rel_path}: 非 UTF-8({exc})——中文将以 mojibake 入索引(grep 假阴性); "
                    "建议做 <原名>.utf8.js 转码副本入索引(原文件不动)")

            result = _read_extraction(process, path, request_id)
            error = result.get("parse_error", "")
            rows: list[dict[str, Any]] = []
            if not error:
                raw_chunks = result.get("chunks", [])
                vectors = None
                if with_embeddings and raw_chunks:
                    if embedder is None:
                        embedder = LocalEmbedder(model_name)
                    texts = [str(chunk.get("search_text", ""))[:MAX_EMBED_CHARS] for chunk in raw_chunks]
                    vectors = embedder.embed(texts)
                    if vectors.shape[0] != len(raw_chunks):
                        raise RuntimeError(f"embedding count mismatch while indexing {rel_path}")

                for number, chunk in enumerate(raw_chunks):
                    stable_material = "\0".join((canonical_root, rel_path, chunk.get("kind", ""), chunk.get("symbol", ""),
                                                   chunk.get("module_id", ""), str(chunk.get("start_offset_utf16", 0)),
                                                   str(chunk.get("end_offset_utf16", 0))))
                    chunk_id = hashlib.sha256(stable_material.encode("utf-8")).hexdigest()
                    vector_blob = dims = vector_model = None
                    if vectors is not None:
                        vector_blob, dims = pack_vector(vectors[number])
                        vector_model = model_name
                    api_rows = []
                    for api_number, api in enumerate(chunk.get("apis", [])):
                        api_material = "\0".join((chunk_id, api.get("method", ""), api.get("url", ""),
                                                   api.get("path", ""), str(api.get("start_offset_utf16", 0)),
                                                   str(api_number)))
                        api_id = hashlib.sha256(api_material.encode("utf-8")).hexdigest()
                        params = sorted(set(str(value) for value in api.get("params", [])))
                        body_fields = sorted(set(str(value) for value in api.get("body_fields", [])))
                        response_fields = sorted(set(str(value) for value in api.get("response_fields", [])))
                        api_search_text = "\n".join(filter(None, (
                            api.get("method", ""), api.get("url", ""), api.get("path", ""), api.get("host", ""),
                            api.get("base_url", ""), api.get("kind", ""), chunk.get("symbol", ""),
                            chunk.get("module_id", ""), " ".join(params), " ".join(body_fields),
                            " ".join(response_fields), api.get("evidence", ""),
                        )))
                        api_rows.append({
                            "id": api_id,
                            "method": str(api.get("method", "")).upper(),
                            "url": str(api.get("url", "")),
                            "path": str(api.get("path", "")),
                            "host": str(api.get("host", "")),
                            "base_url": str(api.get("base_url", "")),
                            "kind": str(api.get("kind", "")),
                            "params_json": json.dumps(params, ensure_ascii=False),
                            "body_fields_json": json.dumps(body_fields, ensure_ascii=False),
                            "response_fields_json": json.dumps(response_fields, ensure_ascii=False),
                            "params_text": " ".join(params),
                            "body_fields_text": " ".join(body_fields),
                            "response_fields_text": " ".join(response_fields),
                            "confidence": float(api.get("confidence", 0.0)),
                            "start_offset_utf16": int(api.get("start_offset_utf16", 0)),
                            "end_offset_utf16": int(api.get("end_offset_utf16", 0)),
                            "evidence": str(api.get("evidence", ""))[:4000],
                            "search_text": api_search_text,
                        })
                    rows.append({
                        "id": chunk_id,
                        "kind": chunk.get("kind", ""),
                        "symbol": chunk.get("symbol", ""),
                        "module_id": str(chunk.get("module_id", "")),
                        "chunk_ids": json.dumps(chunk.get("chunk_ids", []), ensure_ascii=False),
                        "start_line": int(chunk.get("start_line", 1)),
                        "end_line": int(chunk.get("end_line", 1)),
                        "start_offset_utf16": int(chunk.get("start_offset_utf16", 0)),
                        "end_offset_utf16": int(chunk.get("end_offset_utf16", 0)),
                        "parser": chunk.get("parser", result.get("parser", "")),
                        "doc": chunk.get("doc", ""),
                        "refs_json": json.dumps(chunk.get("refs", []), ensure_ascii=False),
                        "code": chunk.get("code", ""),
                        "search_text": chunk.get("search_text", ""),
                        "embedding": vector_blob,
                        "embedding_dims": dims,
                        "embedding_model": vector_model,
                        "apis": api_rows,
                    })
            else:
                # 解析失败不再整文件失明: 存整文件 raw 兜底切片, 字面量/grep/api 检索都可见
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    text = ""
                if text:
                    stable_material = "\0".join((canonical_root, rel_path, "raw", digest))
                    rows.append({
                        "id": hashlib.sha256(stable_material.encode("utf-8")).hexdigest(),
                        "kind": "raw",
                        "symbol": "",
                        "module_id": "",
                        "chunk_ids": "[]",
                        "start_line": 1,
                        "end_line": text.count("\n") + 1,
                        "start_offset_utf16": 0,
                        "end_offset_utf16": len(text.encode("utf-16-le")) // 2,
                        "parser": result.get("parser", "unknown"),
                        "doc": "",
                        "refs_json": "[]",
                        "code": text,
                        "search_text": "",
                        "embedding": None,
                        "embedding_dims": None,
                        "embedding_model": None,
                        "apis": [],
                    })
            replace_file(
                conn,
                root_path=canonical_root,
                path=full_path,
                rel_path=rel_path,
                sha256=digest,
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                parser=result.get("parser", "unknown"),
                parse_error=error,
                extractor_version=EXTRACTOR_VERSION,
                chunks=rows,
            )
            files_changed += 1
            chunks_written += len(rows)
            parse_errors += bool(error)
    finally:
        if process.stdin:
            process.stdin.close()
        if process.stdout:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream and not stream.closed:
                stream.close()

    files_removed = remove_missing_files(conn, canonical_root, present)
    errors = conn.execute("SELECT rel_path, parse_error FROM files WHERE root_path=? AND parse_error<>'' ORDER BY rel_path", (canonical_root,)).fetchall()
    # 语义澄清(渗透现场反馈): 这是该 root 下 api_candidates 的存量总数, 不是本次扫描写入数——
    # 增量扫描 files_changed=0 时它仍是全量数, 旧名 api_candidates_written 会让人以为在重写
    api_candidates_in_root = conn.execute("SELECT COUNT(*) FROM api_candidates WHERE root_path=?", (canonical_root,)).fetchone()[0]
    conn.close()
    return {
        "root": canonical_root,
        "files_seen": files_seen,
        "files_changed": files_changed,
        "files_skipped": skipped,
        "files_removed": files_removed,
        "chunks_written": chunks_written,
        "api_candidates_in_root": api_candidates_in_root,
        "parse_errors": parse_errors,
        "total_parse_errors": len(errors),
        "encoding_warnings": encoding_warnings,
        "embedding_model": model_name if with_embeddings else "disabled",
    }

