from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np

from . import config
from .database import require_known_root
from .embeddings import DEFAULT_MODEL, LocalEmbedder, cosine, unpack_vector


TOKEN_RE = re.compile(r"[A-Za-z_$][\w$]*|\d+|[\u3400-\u9fff]+")
IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def _filters(
    *,
    path_prefix: str | None,
    module_id: str | None,
    root_path: str | None,
) -> tuple[str, list[Any]]:
    clauses = ["c.source_hash=f.sha256"]
    params: list[Any] = []
    if path_prefix:
        # 语义: rel_path 前缀 OR prefix 出现在任一路径段开头(目录名/文件名前缀都命中)。
        # 平铺根(文件直接在项目根)里 rel_path==文件名, 两条合一; 嵌套根传裸文件名靠第三条命中。
        clauses.append("(c.rel_path LIKE ? ESCAPE '\\' OR c.path LIKE ? ESCAPE '\\' OR c.rel_path LIKE '%/' || ? ESCAPE '\\')")
        escaped = path_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.extend((escaped + "%", escaped + "%", escaped + "%"))
    if module_id:
        clauses.append("c.module_id=?")
        params.append(str(module_id))
    if root_path:
        clauses.append("c.root_path=?")
        params.append(root_path)
    return " AND ".join(clauses), params


def _scope_note(conn: sqlite3.Connection, path_prefix: str | None,
                root_path: str | None) -> dict[str, Any]:
    """圈定可见性: scope_files 报告前缀/根实际命中的文件数(独立于 query 词)。
    前缀命中 0 文件 → 大声警告并给出可用形态——绝不静默空集(渗透现场假阴性的最危险失败模式)。"""
    if not (path_prefix or root_path):
        return {}
    scope_sql, scope_params = _filters(path_prefix=path_prefix, module_id=None, root_path=root_path)
    out: dict[str, Any] = {"scope_files": conn.execute(
        "SELECT COUNT(DISTINCT c.path) FROM chunks c JOIN files f ON c.path=f.path WHERE " + scope_sql,
        scope_params).fetchone()[0]}
    if path_prefix and out["scope_files"] == 0:
        projects = ", ".join(config.project_dir(r[0]) for r in conn.execute(
            "SELECT root_path FROM roots ORDER BY root_path"))
        out["warning"] = (
            "path_prefix %r 匹配 0 个已索引文件——已拦截静默空集。"
            "path_prefix 匹配 rel_path 前缀或任一路径段开头(平铺根等于文件名前缀, 如 48afed1.js; "
            "嵌套根裸文件名也命中); 项目圈定请传 root_path(project_dir 形态自动解析)。"
            "已索引项目: %s" % (path_prefix, projects))
    return out


CJK_RUN_RE = re.compile(r"[㐀-鿿]+")


def _cjk_terms(token: str) -> list[str]:
    """unicode61 把整段汉字当一个 token, 整句意图词永远匹配不上; 展开成二元组参与召回。"""
    if CJK_RUN_RE.fullmatch(token):
        return [token[i:i + 2] for i in range(len(token) - 1)] or [token]
    return [token]


def _fts_query(query: str) -> str:
    terms: list[str] = []
    for token in dict.fromkeys(TOKEN_RE.findall(query)):
        terms.extend(_cjk_terms(token))
    terms = list(dict.fromkeys(terms))
    if not terms:
        return ""
    return " OR ".join('"' + term.replace('"', '""') + '"' for term in terms[:24])


def _summary(row: sqlite3.Row, excerpt_chars: int = 520) -> dict[str, Any]:
    code = row["code"] or ""
    excerpt = code[:excerpt_chars]
    if len(code) > excerpt_chars:
        excerpt += "…"
    return {
        "chunk_id": row["id"],
        "path": row["rel_path"],
        "root": row["root_path"],
        "kind": row["kind"],
        "symbol": row["symbol"],
        "module_id": row["module_id"] or None,
        "chunk_ids": json.loads(row["chunk_ids"]),
        "lines": [row["start_line"], row["end_line"]],
        "offset_utf16": [row["start_offset_utf16"], row["end_offset_utf16"]],
        "doc": row["doc"][:800],
        "excerpt": excerpt,
    }


def search_modules(
    conn: sqlite3.Connection,
    query: str,
    *,
    symbol: str | None = None,
    module_id: str | None = None,
    path_prefix: str | None = None,
    root_path: str | None = None,
    limit: int = 10,
    embedder: LocalEmbedder | None = None,
    vector: bool = True,
) -> dict[str, Any]:
    limit = min(max(int(limit), 1), 50)
    require_known_root(conn, root_path)
    filter_sql, filter_params = _filters(path_prefix=path_prefix, module_id=module_id, root_path=root_path)
    base = f"""SELECT c.* FROM chunks c JOIN files f ON f.path=c.path WHERE {filter_sql}"""
    candidates: dict[str, dict[str, Any]] = {}

    exact_symbol = symbol
    if not exact_symbol and IDENTIFIER_RE.fullmatch(query.strip()):
        exact_symbol = query.strip()
    exact_clauses: list[str] = []
    exact_params: list[Any] = []
    if exact_symbol:
        escaped = exact_symbol.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        exact_clauses.append("c.symbol=?")
        exact_params.append(exact_symbol)
        # 多符号逗号串的首/中/尾三种位次(整串相等由上面的 = 覆盖)
        for pattern in (escaped + ",%", "%," + escaped + ",%", "%," + escaped):
            exact_clauses.append("c.symbol LIKE ? ESCAPE '\\'")
            exact_params.append(pattern)
    if module_id:
        exact_clauses.append("c.module_id=?")
        exact_params.append(str(module_id))
    if path_prefix:
        exact_clauses.append("c.rel_path=?")
        exact_params.append(path_prefix)

    if exact_clauses:
        rows = conn.execute(base + " AND (" + " OR ".join(exact_clauses) + ") ORDER BY c.rel_path, c.start_offset_utf16 LIMIT 250",
                            (*filter_params, *exact_params)).fetchall()
        for row in rows:
            candidates[row["id"]] = {"row": row, "ranks": {"exact": 1}}

    fts = _fts_query(query)
    fts_error = None
    if fts:
        try:
            rows = conn.execute(
                """SELECT c.*, bm25(chunks_fts, 0, 1.5, 1.5, 4.0, 3.5, 1.0, 0.7, 0.3) AS rank_value
                   FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.chunk_id
                   JOIN files f ON f.path=c.path
                   WHERE chunks_fts MATCH ? AND """ + filter_sql +
                " ORDER BY rank_value LIMIT ?",
                (fts, *filter_params, max(limit * 12, 60)),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # 降级继续(其余召回臂照常), 但拒因带出——FTS 挂掉等于无声丢召回
            rows = []
            fts_error = f"{type(exc).__name__}: {exc}"
        for rank, row in enumerate(rows, start=1):
            item = candidates.setdefault(row["id"], {"row": row, "ranks": {}})
            item["ranks"]["fts"] = rank

    literal = query.strip()
    if IDENTIFIER_RE.fullmatch(literal) and len(literal) >= 4:
        # FTS 不吃代码体字面量: 单标识符查询补一路 instr() 召回,
        # 否则真正含该字面量的模块缺席, 只剩向量噪音
        rows = conn.execute(
            base + " AND instr(c.code, ?) > 0 ORDER BY c.rel_path, c.start_offset_utf16 LIMIT 250",
            (*filter_params, literal),
        ).fetchall()
        for rank, row in enumerate(rows, start=1):
            item = candidates.setdefault(row["id"], {"row": row, "ranks": {}})
            item["ranks"]["literal"] = rank

    vector_state = "disabled"
    if vector and embedder is not None and query.strip():
        # 打分期只取 id+向量(top 命中再取整行): c.* 会把圈内全部 code+embedding blob 拖回
        vrows = conn.execute(
            "SELECT c.id, c.embedding, c.embedding_dims FROM chunks c JOIN files f ON f.path=c.path WHERE "
            + filter_sql + " AND c.embedding_model=? AND c.embedding IS NOT NULL",
            (*filter_params, embedder.model_name),
        ).fetchall()
        if vrows:
            query_vector = embedder.embed([query])[0]
            vectors = np.stack([unpack_vector(r["embedding"], r["embedding_dims"]) for r in vrows])
            scores = cosine(query_vector, vectors)
            order = np.argsort(-scores)[: max(limit * 12, 60)]
            ids = [vrows[int(i)]["id"] for i in order]
            placeholders = ",".join("?" for _ in ids)
            full = {r["id"]: r for r in conn.execute(
                "SELECT c.* FROM chunks c JOIN files f ON f.path=c.path "
                "WHERE c.source_hash=f.sha256 AND c.id IN (" + placeholders + ")", ids).fetchall()}
            for rank, index in enumerate(order, start=1):
                row = full.get(vrows[int(index)]["id"])
                if row is None:
                    continue  # 打分与取行之间被并发索引顶掉, 弃该命中
                item = candidates.setdefault(row["id"], {"row": row, "ranks": {}})
                item["ranks"]["vector"] = rank
                item["vector_score"] = float(scores[int(index)])
            vector_state = "active"
        else:
            # 圈内无向量要区分: 全库无此模型向量(模型错配) vs 库里有但圈定太窄
            has_any = conn.execute("SELECT 1 FROM chunks WHERE embedding_model=? LIMIT 1",
                                   (embedder.model_name,)).fetchone()
            vector_state = "no_vectors_in_scope" if has_any else "no_vectors_for_model"
    elif vector and embedder is not None:
        # 模型在, query 无有效词, 向量臂无从嵌入——不是模型故障
        vector_state = "empty_query"
    elif vector:
        model_name = os.environ.get("JS_RETRIEVAL_MODEL", DEFAULT_MODEL)
        has_vectors = conn.execute("SELECT 1 FROM chunks WHERE embedding_model=? LIMIT 1", (model_name,)).fetchone()
        vector_state = "embedder_not_loaded" if has_vectors else "no_vectors_for_model"

    def fused(item: dict[str, Any]) -> float:
        ranks = item["ranks"]
        return (3.0 / (60 + ranks["exact"]) if "exact" in ranks else 0.0) + \
               (2.0 / (60 + ranks["literal"]) if "literal" in ranks else 0.0) + \
               (1.0 / (60 + ranks["fts"]) if "fts" in ranks else 0.0) + \
               (1.2 / (60 + ranks["vector"]) if "vector" in ranks else 0.0)

    ordered = sorted(candidates.values(), key=lambda item: (-fused(item), item["row"]["rel_path"], item["row"]["start_offset_utf16"]))
    results = []
    for item in ordered[:limit]:
        result = _summary(item["row"])
        result["score"] = round(fused(item), 6)
        result["matched_by"] = sorted(item["ranks"])
        if "vector_score" in item:
            result["vector_similarity"] = round(item["vector_score"], 4)
        results.append(result)

    followup = None
    if not root_path and len(results) > 1:
        spread: dict[str, int] = {}
        for r in results:
            spread[r["root"]] = spread.get(r["root"], 0) + 1
        # 观察项(2026-12-04): 纯意图查询不限项目时, 别项目的字面/符号命中会压住语义真身 — 只提示, 不改排序
        if len(spread) > 1 and not IDENTIFIER_RE.fullmatch(query.strip()):
            followup = {
                "needs_root_path": True,
                "roots_in_top": spread,
                "note": "top 命中横跨多个索引项目, 跨资产噪声可能压住语义真身; 带 root_path 重查(项目清单见 index_status)",
            }

    return {
        "query": query,
        "count": len(results),
        "vector": vector_state,
        "fusion": "weighted reciprocal-rank fusion (exact 3.0, literal 2.0, FTS5 1.0, vector 1.2)",
        "results": results,
        **({"fts_error": fts_error} if fts_error else {}),
        **({"followup": followup} if followup else {}),
        **_scope_note(conn, path_prefix, root_path),
    }


def get_module(
    conn: sqlite3.Connection,
    *,
    path: str | None = None,
    module_id: str | None = None,
    symbol: str | None = None,
    chunk_id: str | None = None,
    max_chars: int = 20000,
) -> dict[str, Any]:
    max_chars = min(max(int(max_chars), 500), 80000)
    sql = "SELECT c.* FROM chunks c JOIN files f ON f.path=c.path WHERE c.source_hash=f.sha256"
    params: list[Any] = []
    if chunk_id:
        sql += " AND c.id=?"
        params.append(chunk_id)
    path_is_absolute = False
    if path:
        # 绝对路径按盘符/前导斜杠判定, resolve() 归一成存库的 OS 原生分隔符形态
        p = Path(path)
        path_is_absolute = p.is_absolute() or path.startswith("/")
        if path_is_absolute:
            sql += " AND c.path=?"
            params.append(str(p.resolve()))
        else:
            sql += " AND c.rel_path=?"
            params.append(path)
    if module_id is not None:
        sql += " AND c.module_id=?"
        params.append(str(module_id))
    if symbol:
        sql += " AND (c.symbol=? OR c.symbol LIKE ?)"
        params.extend((symbol, f"%{symbol}%"))
    sql += " ORDER BY c.rel_path, c.start_offset_utf16 LIMIT 20"
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return {"found": False, "reason": "no indexed chunk matched those identifiers"}
    if len(rows) > 1 and not chunk_id and not path_is_absolute:
        return {"found": False, "reason": "ambiguous; add path, module_id, or chunk_id", "matches": [_summary(row, 0) for row in rows[:10]]}
    row = rows[0]
    code = row["code"]
    truncated = len(code) > max_chars
    return {
        "found": True,
        **_summary(row, 0),
        "refs": json.loads(row["refs_json"]),
        "code": code[:max_chars],
        "truncated": truncated,
        "original_chars": len(code),
        "source_hash": row["source_hash"],
    }


def module_refs(conn: sqlite3.Connection, module_id: str, path: str | None = None) -> dict[str, Any]:
    if not str(module_id).strip():
        # 空 module_id 会命中全部 raw/residue 切片(module_id=''), 当 definitions 返回纯噪声
        return {"found": False, "module_id": str(module_id),
                "reason": "module_id is empty; pass a webpack module ID (search_modules 带 module_id 可查)"}
    sql = "SELECT c.* FROM chunks c JOIN files f ON f.path=c.path WHERE c.source_hash=f.sha256 AND c.module_id=?"
    params: list[Any] = [str(module_id)]
    if path:
        # 绝对路径 resolve() 成存库形态再比 c.path; 相对名两臂原样都试
        p = Path(path)
        path_value = str(p.resolve()) if (p.is_absolute() or path.startswith("/")) else path
        sql += " AND (c.path=? OR c.rel_path=?)"
        params.extend((path_value, path))
    targets = conn.execute(sql + " ORDER BY c.rel_path LIMIT 100", params).fetchall()
    if not targets:
        return {"found": False, "module_id": str(module_id), "reason": "module ID is not indexed"}
    root_paths = {row["root_path"] for row in targets}
    # json_each 让 SQLite 在 C 层做反查: 免整库 refs_json 拉回 Python 逐行解析
    placeholders = ",".join("?" for _ in root_paths)
    dependents = conn.execute(
        f"""SELECT c.rel_path, c.module_id FROM chunks c JOIN files f ON f.path=c.path
            WHERE c.source_hash=f.sha256 AND c.module_id<>'' AND c.root_path IN ({placeholders})
              AND json_valid(c.refs_json)
              AND EXISTS (SELECT 1 FROM json_each(c.refs_json) WHERE json_each.value=?)
            ORDER BY c.rel_path, c.module_id LIMIT 200""",
        (*root_paths, str(module_id)),
    ).fetchall()
    definitions = [{"path": row["rel_path"], "chunk_id": row["id"], "refs": json.loads(row["refs_json"])} for row in targets]
    return {"found": True, "module_id": str(module_id), "definitions": definitions,
            "referenced_by": [{"path": r["rel_path"], "module_id": r["module_id"]} for r in dependents]}


def grep_source(
    conn: sqlite3.Connection,
    query: str,
    *,
    path_prefix: str | None = None,
    root_path: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    if not query or len(query) > 200:
        return {"query": query, "count": 0, "matches": [], "error": "query must contain 1-200 characters"}
    limit = min(max(int(limit), 1), 100)
    offset = max(int(offset), 0)
    require_known_root(conn, root_path)
    filter_sql, filter_params = _filters(path_prefix=path_prefix, module_id=None, root_path=root_path)
    # 扫描窗固定(与 limit/offset 无关): 否则深页数出更大的 total, 翻页一致性破掉。
    # 显式列名: c.* 会把每行 6KB 的 embedding blob 一起拖回来, 2000 行就是 12MB。
    scan_cap = 2000
    rows = conn.execute(
        "SELECT c.id, c.rel_path, c.root_path, c.kind, c.symbol, c.module_id, "
        "c.start_line, c.start_offset_utf16, c.code "
        "FROM chunks c JOIN files f ON f.path=c.path WHERE " + filter_sql +
        " AND instr(c.code, ?) > 0 ORDER BY c.rel_path, c.start_offset_utf16 LIMIT ?",
        (*filter_params, query, scan_cap),
    ).fetchall()
    want = offset + limit
    matches: list[dict[str, Any]] = []
    total_matches = 0
    chunks_with_match = 0
    # 先全量数完再截断: 计数绝不能与 limit 早退耦合, 否则 total 只报页内数
    for row in rows:
        occurrences = row["code"].count(query)
        if occurrences:
            chunks_with_match += 1
            total_matches += occurrences
    for row in rows:
        code = row["code"]
        cursor = 0
        while len(matches) < want:
            index = code.find(query, cursor)
            if index < 0:
                break
            before = code[:index]
            global_offset = row["start_offset_utf16"] + len(before.encode("utf-16-le")) // 2
            line = row["start_line"] + before.count("\n")
            start = max(0, index - 110)
            end = min(len(code), index + len(query) + 110)
            matches.append({
                "path": row["rel_path"],
                "root": row["root_path"],
                "kind": row["kind"],
                "symbol": row["symbol"],
                "module_id": row["module_id"] or None,
                "line": line,
                "offset_utf16": global_offset,
                "chunk_id": row["id"],
                "excerpt": code[start:end],
            })
            cursor = index + max(len(query), 1)
        if len(matches) >= want:
            break
    page = matches[offset:]
    return {
        "query": query,
        "count": len(page),
        "offset": offset,
        "total_matches": total_matches,
        "chunks_with_match": chunks_with_match,
        "truncated": total_matches > offset + len(page) or len(rows) >= scan_cap,
        "matches": page,
        "scope": path_prefix or root_path or "all indexed roots",
        **_scope_note(conn, path_prefix, root_path),
    }

