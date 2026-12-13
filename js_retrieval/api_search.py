"""API call-site retrieval over the index.

Consumes the canonical selector dict from api_input.normalize_api_request,
finds matching api_candidates rows (exact selectors + FTS + module prefilter),
scores them, and returns call-site evidence with original source locations.
Explicit method/path/host/module/symbol/field selectors are hard constraints:
non-matching candidates are never returned.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from .api_input import TOKEN_RE
from .database import require_known_root

_CJK_RUN_RE = re.compile(r"[㐀-鿿]+")


def _tokens(value: str) -> set[str]:
    out: set[str] = set()
    for token in TOKEN_RE.findall(value or ""):
        if _CJK_RUN_RE.fullmatch(token):
            # 整段汉字一个 token 匹配不上任何东西, 展开成二元组
            out.update(token[i:i + 2].lower() for i in range(len(token) - 1))
            if len(token) == 1:
                out.add(token.lower())
        else:
            out.add(token.lower())
    return out


def _json_list(value: str) -> list[str]:
    try:
        parsed = json.loads(value or "[]")
    except json.JSONDecodeError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _endpoint_matches(target: str, candidate: str) -> bool:
    if not candidate:
        return False
    target_path = urlsplit(target).path or "/"
    candidate_path = urlsplit(candidate).path or "/"
    # URL 映射键(如 "userLists")无前导斜杠, 双侧归一后比较
    if target_path.lstrip("/") == candidate_path.lstrip("/"):
        return True
    placeholders = re.compile(r"\$\{[^}]*\}|:[A-Za-z_$][\w$]*|\{[A-Za-z_$][\w$-]*\}")
    parts = re.split(r"(\$\{[^}]*\}|:[A-Za-z_$][\w$]*|\{[A-Za-z_$][\w$-]*\})", candidate_path)
    pattern = "".join("[^/]+" if placeholders.fullmatch(part) else re.escape(part) for part in parts)
    return re.fullmatch(pattern, target_path) is not None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _api_candidate_matches(request: dict[str, Any], row: sqlite3.Row, fields: dict[str, list[str]]) -> bool:
    if request["path"] and not _endpoint_matches(request["path"], row["api_path"] or row["url"]):
        return False
    if request["host"] and (row["host"] or "").lower() != request["host"].lower():
        return False
    if request["module_id"] and str(row["module_id"] or "") != request["module_id"]:
        return False
    symbols = {item.lower() for item in (row["symbol"] or "").split(",")}
    if request["symbols"] and not ({item.lower() for item in request["symbols"]} & symbols):
        return False
    for field, actual in fields.items():
        wanted = {item.lower() for item in request[field]}
        if wanted and not wanted.issubset({item.lower() for item in actual}):
            return False
    return True


def _api_filter(request: dict[str, Any]) -> tuple[str, list[Any]]:
    params: list[Any] = []
    clauses = ["a.source_hash=f.sha256"]
    if request["path_prefix"]:
        escaped = _escape_like(request["path_prefix"])
        # 与 search._filters 同语义: rel_path 前缀 OR 任一路径段开头(目录名/文件名前缀都命中)
        clauses.append("(a.rel_path LIKE ? ESCAPE '\\' OR a.path LIKE ? ESCAPE '\\' OR a.rel_path LIKE '%/' || ? ESCAPE '\\')")
        params.extend((escaped + "%", escaped + "%", escaped + "%"))
    if request["root_path"]:
        clauses.append("a.root_path=?")
        params.append(request["root_path"])
    return " AND ".join(clauses), params


def _fallback_modules(conn: sqlite3.Connection, request: dict[str, Any]) -> list[dict[str, Any]]:
    terms = _tokens(" ".join((request["intent"], request["path"], *request["symbols"], *request["params"], *request["body_fields"])))
    if not terms:
        return []
    fts = " OR ".join('"' + term.replace('"', '""') + '"' for term in sorted(terms)[:24])
    filter_sql = "c.source_hash=f.sha256"
    params: list[Any] = [fts]
    if request["path_prefix"]:
        escaped = _escape_like(request["path_prefix"])
        filter_sql += " AND (c.rel_path LIKE ? ESCAPE '\\' OR c.path LIKE ? ESCAPE '\\' OR c.rel_path LIKE '%/' || ? ESCAPE '\\')"
        params.extend((escaped + "%", escaped + "%", escaped + "%"))
    if request["root_path"]:
        filter_sql += " AND c.root_path=?"
        params.append(request["root_path"])
    rows = conn.execute(
        """SELECT c.id, c.rel_path, c.module_id, c.symbol, c.start_line
           FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.chunk_id JOIN files f ON f.path=c.path
           WHERE chunks_fts MATCH ? AND """ + filter_sql + " ORDER BY bm25(chunks_fts) LIMIT 5",
        params,
    ).fetchall()
    return [{"chunk_id": row["id"], "path": row["rel_path"], "module_id": row["module_id"] or None,
             "symbol": row["symbol"], "line": row["start_line"]} for row in rows]


_PAIR_RE = re.compile(r'([A-Za-z_$][\w$]*)\s*:\s*["\']((?:https?://)?/[^"\']+)["\']')


def _url_map_indirect(conn: sqlite3.Connection, request: dict[str, Any],
                      filter_sql: str, filter_params: list[Any]) -> list[dict[str, Any]]:
    """集中路由表间接引用补链(渗透现场反馈的盲区): webpack 前端的主导调用模式是
    路由表模块(键→URL 对象字面量, kind=url_map) + 调用点只持键名
    (如 `$axios.post(_.a.CHECK_INVOICE_INFO, ...)`)——调用点无 URL 字面量,
    候选永不生成, 主通道对整个调用点家族恒 0。
    这里沿 url_map 行 → 路由 chunk 代码解析键值对 → 键名反查调用点 chunk,
    合成 kind=url_map_indirect 结果; 方法从调用点还原($axios.post → POST)。"""
    rows = conn.execute(
        """SELECT DISTINCT c.id AS route_chunk, c.code, c.root_path AS route_root
           FROM api_candidates a JOIN chunks c ON c.id=a.chunk_id JOIN files f ON f.path=a.path
           WHERE a.kind='url_map' AND """ + filter_sql, filter_params).fetchall()
    if not rows:
        return []
    route_chunk_ids = {row["route_chunk"] for row in rows}
    excl = ",".join("?" for _ in route_chunk_ids)
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        pairs = dict(_PAIR_RE.findall(row["code"] or ""))
        if not pairs:
            continue
        # 双入口: 请求 path → 命中的 URL 对应键; 请求 symbols 直接当键(查映射表键不带 method)
        keys: set[str] = set()
        if request["path"]:
            keys.update(key for key, url in pairs.items() if _endpoint_matches(request["path"], url))
        keys.update(symbol for symbol in request["symbols"] if symbol in pairs)
        for key in sorted(keys):
            call_rows = conn.execute(
                """SELECT c.id, c.rel_path, c.root_path, c.module_id, c.symbol, c.kind,
                          c.start_line, c.end_line, c.start_offset_utf16, c.end_offset_utf16, c.code
                   FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.chunk_id
                   JOIN files f ON f.path=c.path
                   WHERE chunks_fts MATCH ? AND c.root_path=? AND c.id NOT IN (%s)
                   LIMIT 12""" % excl,
                ('"%s"' % key, row["route_root"], *route_chunk_ids),
            ).fetchall()
            for call in call_rows:
                if call["id"] in seen:
                    continue
                m = re.search(r'\.\s*(get|post|put|delete|patch)\s*\(\s*[\w$.,\s()\[\]]{0,80}' + re.escape(key),
                              call["code"], re.I)
                method = m.group(1).upper() if m else None
                # method 显式约束: 不匹配即不猜(方法还原不出来同样算不匹配)
                if request["method"] and request.get("method_explicit") and method != request["method"]:
                    continue
                seen.add(call["id"])
                frag = re.search(r'.{0,90}' + re.escape(key) + r'.{0,90}', call["code"])
                matched = ["url_map_key"]
                score = 80.0
                if request["path"]:
                    matched.append("path_via_url_map")
                    score += 30
                if key.lower() in {s.lower() for s in request["symbols"]}:
                    matched.append("symbol")
                    score += 20
                if method and method == request["method"]:
                    matched.append("method")
                    score += 10
                results.append({
                    "api_id": None,
                    "method": method,
                    "url": pairs[key],
                    "path": pairs[key],
                    "host": None,
                    "base_url": None,
                    "kind": "url_map_indirect",
                    "params": [], "body_fields": [], "response_fields": [],
                    "confidence": 0.85,
                    "score": score,
                    "matched_by": sorted(set(matched)),
                    "source": {
                        "path": call["rel_path"], "root": call["root_path"], "chunk_id": call["id"],
                        "module_id": call["module_id"] or None, "symbol": call["symbol"],
                        "lines": [call["start_line"], call["end_line"]],
                        "offset_utf16": [call["start_offset_utf16"], call["end_offset_utf16"]],
                    },
                    "evidence": "路由表键 %s → %s (路由 chunk %s); 调用点: %s" % (
                        key, pairs[key], row["route_chunk"][:12], frag.group(0) if frag else ""),
                    "via_route_chunk": row["route_chunk"],
                })
                if request["include_code"]:
                    results[-1]["chunk_code"] = call["code"][:12000]
    return results


def search_apis(
    conn: sqlite3.Connection,
    request: dict[str, Any],
    *,
    candidate_chunk_ids: list[str] | None = None,
) -> dict[str, Any]:
    require_known_root(conn, request["root_path"])
    filter_sql, filter_params = _api_filter(request)
    intent_terms = _tokens(" ".join((request["intent"], *request["symbols"], *request["params"],
                                     *request["body_fields"], *request["response_fields"])))
    intent_terms -= _tokens(" ".join((request["path"], request["host"], request["method"])))
    # path 段进 FTS 召回词表: URL 是 API 解析器的主键, 减掉它纯 URL 查询的 FTS 通道必然空转
    # (api_fts_terms=0)。假阳性由 _api_candidate_matches 的 path 硬过滤兜底, 只增召回不降精度。
    fts_terms = sorted(intent_terms | _tokens(request["path"] or ""))[:32]
    select_sql = """SELECT a.*, c.module_id, c.symbol, c.start_line, c.end_line, c.chunk_ids, c.code,
                           c.id AS chunk_id, f.sha256 AS current_hash
                    FROM api_candidates a JOIN chunks c ON c.id=a.chunk_id JOIN files f ON f.path=a.path
                    WHERE """ + filter_sql

    row_map: dict[str, sqlite3.Row | None] = {}
    fts_error = None
    if fts_terms:
        match = " OR ".join('"' + term.replace('"', '""') + '"' for term in fts_terms)
        try:
            fts_rows = conn.execute(
                """SELECT a.id FROM api_fts JOIN api_candidates a ON a.id=api_fts.api_id
                   JOIN files f ON f.path=a.path WHERE api_fts MATCH ? AND """ + filter_sql +
                " ORDER BY bm25(api_fts, 0, 2.0, 1.5, 2.5, 1.0, 0.5, 1.0, 1.0, 0.7, 0.4, 0.2) LIMIT 400",
                (match, *filter_params),
            ).fetchall()
            for item in fts_rows:
                row_map[item["id"]] = None
        except sqlite3.OperationalError as exc:
            # 降级继续(精确选择器通道照常), 但拒因带出——FTS 挂掉等于无声丢召回
            fts_error = f"{type(exc).__name__}: {exc}"

    if candidate_chunk_ids:
        bounded_ids = list(dict.fromkeys(candidate_chunk_ids))[:100]
        placeholders = ",".join("?" for _ in bounded_ids)
        candidate_rows = conn.execute(
            select_sql + f" AND c.id IN ({placeholders})", (*filter_params, *bounded_ids)
        ).fetchall()
        for row in candidate_rows:
            row_map[row["id"]] = row

    exact_clauses: list[str] = []
    exact_params: list[Any] = []
    if request["path"]:
        path = request["path"]
        route = urlsplit(path).path or "/"
        path_patterns = [_escape_like(route) + "?%"]
        route_parts = route.split("/")
        for index, part in enumerate(route_parts):
            if part:
                wildcard_parts = [_escape_like(segment) for segment in route_parts]
                wildcard_parts[index] = "%"
                path_patterns.append("/".join(wildcard_parts))
        route_key = route.lstrip("/")
        exact_clauses.append("(a.api_path=? OR a.api_path=? OR a.url=? OR a.url=? OR "
                             + " OR ".join("a.api_path LIKE ? ESCAPE '\\'" for _ in path_patterns) + ")")
        exact_params.extend((path, route, request["url"] or path, route_key, *path_patterns))
    if request["host"]:
        exact_clauses.append("a.host=?")
        exact_params.append(request["host"])
    if request["module_id"]:
        exact_clauses.append("c.module_id=?")
        exact_params.append(request["module_id"])
    for symbol in request["symbols"]:
        exact_clauses.append("(',' || c.symbol || ',') LIKE ? ESCAPE '\\'")
        escaped = symbol.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        exact_params.append("%," + escaped + ",%")
    for field, column in (("params", "a.params_json"), ("body_fields", "a.body_fields_json"), ("response_fields", "a.response_fields_json")):
        for value in request[field]:
            exact_clauses.append(f"{column} LIKE ? ESCAPE '\\'")
            escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            exact_params.append('%"' + escaped + '"%')
    # 中文意图词: FTS unicode61 把整段汉字当一个 token 匹配不上, 用 LIKE 子串兜底
    cjk_terms = sorted({t for run in _CJK_RUN_RE.findall(request["intent"] or "")
                        for t in ({run} | {run[i:i + 2] for i in range(len(run) - 1)})})[:12]
    if cjk_terms:
        exact_clauses.append("(" + " OR ".join("a.search_text LIKE ?" for _ in cjk_terms) + ")")
        exact_params.extend(f"%{term}%" for term in cjk_terms)
    if exact_clauses:
        exact_rows = conn.execute(select_sql + " AND (" + " OR ".join(exact_clauses) + ") LIMIT 500",
                                  (*filter_params, *exact_params)).fetchall()
        for row in exact_rows:
            row_map[row["id"]] = row

    if row_map:
        missing_ids = [api_id for api_id, row in row_map.items() if row is None]
        if missing_ids:
            placeholders = ",".join("?" for _ in missing_ids)
            fetched = conn.execute(select_sql + f" AND a.id IN ({placeholders})", (*filter_params, *missing_ids)).fetchall()
            row_map.update((row["id"], row) for row in fetched)
    rows = list(row_map.values())
    target_path = request["path"]
    target_host = request["host"]
    target_method = request["method"]
    scored: list[dict[str, Any]] = []
    candidate_chunk_ranks = {chunk_id: rank for rank, chunk_id in enumerate(candidate_chunk_ids or [], start=1)}
    for row in rows:
        candidate_params = _json_list(row["params_json"])
        candidate_body = _json_list(row["body_fields_json"])
        candidate_response = _json_list(row["response_fields_json"])
        candidate_text = " ".join((row["method"], row["url"], row["api_path"], row["host"], row["base_url"],
                                   row["kind"], row["params_json"], row["body_fields_json"], row["response_fields_json"],
                                   row["symbol"], row["module_id"] or "", row["evidence"]))
        fields = {"params": candidate_params, "body_fields": candidate_body, "response_fields": candidate_response}
        if not _api_candidate_matches(request, row, fields):
            continue
        score = float(row["confidence"]) * 10.0
        matched: list[str] = []
        if target_method:
            if request.get("method_explicit", False) and row["method"] != target_method:
                continue
            if row["method"] == target_method:
                score += 35 if request.get("method_explicit", False) else 10
                matched.append("method")
            elif row["method"]:
                score -= 45
                matched.append("method_mismatch")
        if target_path:
            candidate_path = row["api_path"] or row["url"]
            if urlsplit(candidate_path).path.lstrip("/") == urlsplit(target_path).path.lstrip("/"):
                score += 120
                matched.append("path_exact")
            else:
                score += 120
                matched.append("path_template")
        if target_host:
            if (row["host"] or "").lower() == target_host.lower():
                score += 25
                matched.append("host")
            elif row["host"]:
                score -= 20
        if request["module_id"]:
            if str(row["module_id"] or "") == request["module_id"]:
                score += 55
                matched.append("module_id")
            else:
                score -= 20
        if request["symbols"]:
            symbol_text = {item.lower() for item in (row["symbol"] or "").split(",")}
            overlap = {item.lower() for item in request["symbols"]} & symbol_text
            if overlap:
                score += 35 + min(10, len(overlap) * 5)
                matched.append("symbol")
        for label, wanted, actual in (("params", request["params"], candidate_params),
                                      ("body_fields", request["body_fields"], candidate_body),
                                      ("response_fields", request["response_fields"], candidate_response)):
            if wanted:
                overlap = {item.lower() for item in wanted} & {item.lower() for item in actual}
                if overlap:
                    score += min(30, 12 * len(overlap))
                    matched.append(label)
                else:
                    score -= 8
        if intent_terms:
            overlap = intent_terms & _tokens(candidate_text)
            if overlap:
                score += min(42, 42 * len(overlap) / max(len(intent_terms), 1))
                matched.append("intent")
        if row["chunk_id"] in candidate_chunk_ranks:
            score += 30 / candidate_chunk_ranks[row["chunk_id"]]
            matched.append("module_prefilter")
        if not matched and not target_path and not target_method and not intent_terms:
            continue
        scored.append({
            "row": row,
            "score": score,
            "matched_by": matched,
            "params": candidate_params,
            "body_fields": candidate_body,
            "response_fields": candidate_response,
        })

    scored.sort(key=lambda item: (-item["score"], -item["row"]["confidence"], item["row"]["rel_path"], item["row"]["start_offset_utf16"]))
    results = []
    for item in scored[: request["limit"]]:
        row = item["row"]
        result = {
            "api_id": row["id"],
            "method": row["method"] or None,
            "url": row["url"] or None,
            "path": row["api_path"] or None,
            "host": row["host"] or None,
            "base_url": row["base_url"] or None,
            "kind": row["kind"],
            "params": item["params"],
            "body_fields": item["body_fields"],
            "response_fields": item["response_fields"],
            "confidence": round(float(row["confidence"]), 3),
            "score": round(item["score"], 3),
            "matched_by": sorted(set(item["matched_by"])),
            "source": {
                "path": row["rel_path"],
                "root": row["root_path"],
                "chunk_id": row["chunk_id"],
                "module_id": row["module_id"] or None,
                "symbol": row["symbol"],
                "lines": [row["start_line"], row["end_line"]],
                "offset_utf16": [row["start_offset_utf16"], row["end_offset_utf16"]],
            },
            "evidence": row["evidence"],
        }
        if request["include_code"]:
            result["chunk_code"] = row["code"][:12000]
        results.append(result)

    # 间接引用通道: 主通道吃字面量调用点, 这里补键名间接调用点(可与字面量结果共存——都是真实调用点)
    if request["path"] or request["symbols"]:
        indirect = _url_map_indirect(conn, request, filter_sql, filter_params)
        if indirect:
            results.extend(indirect)
            results.sort(key=lambda r: -r["score"])
            results = results[: request["limit"]]

    fallback = _fallback_modules(conn, request) if not results else []
    top_score = results[0]["score"] if results else 0
    ambiguous = len(results) > 1 and abs(results[0]["score"] - results[1]["score"]) < 8
    if request.get("method_explicit", False) and request["method"] and results and results[0]["method"] not in (None, request["method"]):
        ambiguous = True
    retrieval: dict[str, Any] = {"api_fts_terms": len(fts_terms),
                                 "module_prefilter_chunks": len(candidate_chunk_ids or [])}
    if fts_error:
        retrieval["fts_error"] = fts_error
    return {
        "ok": True,
        "request": request,
        "count": len(results),
        "retrieval": retrieval,
        "results": results,
        "needs_followup": not results or top_score < 35 or ambiguous,
        "fallback_modules": fallback,
        "next_actions": [
            "call get_module with results[0].source.chunk_id to inspect the exact call site",
            "call refs with results[0].source.module_id when the endpoint is split across chunks",
        ] if results else [
            "add an exact path, method, symbol, module_id, or parameter field and retry",
            "use fallback_modules to inspect the closest indexed chunks",
        ],
    }


def get_api(conn: sqlite3.Connection, api_id: str) -> dict[str, Any]:
    row = conn.execute(
        """SELECT a.*, c.module_id, c.symbol, c.start_line, c.start_offset_utf16 AS chunk_start_offset,
                  c.id AS chunk_id, c.code, f.sha256 AS current_hash
           FROM api_candidates a JOIN chunks c ON c.id=a.chunk_id JOIN files f ON f.path=a.path
           WHERE a.id=? AND a.source_hash=f.sha256""",
        (api_id,),
    ).fetchone()
    if not row:
        return {"found": False, "api_id": api_id}
    relative_offset = max(0, row["start_offset_utf16"] - row["chunk_start_offset"])
    units = 0
    char_index = 0
    while char_index < len(row["code"]) and units < relative_offset:
        units += 2 if ord(row["code"][char_index]) > 0xFFFF else 1
        char_index += 1
    prefix = row["code"][:char_index]
    return {
        "found": True,
        "api_id": row["id"],
        "method": row["method"] or None,
        "url": row["url"] or None,
        "path": row["api_path"] or None,
        "host": row["host"] or None,
        "kind": row["kind"],
        "params": _json_list(row["params_json"]),
        "body_fields": _json_list(row["body_fields_json"]),
        "confidence": row["confidence"],
        "source": {"path": row["rel_path"], "root": row["root_path"], "chunk_id": row["chunk_id"],
                   "module_id": row["module_id"] or None, "symbol": row["symbol"],
                   "line": row["start_line"] + prefix.count("\n"),
                   "offset_utf16": row["start_offset_utf16"]},
        "evidence": row["evidence"],
        "source_hash": row["source_hash"],
    }
