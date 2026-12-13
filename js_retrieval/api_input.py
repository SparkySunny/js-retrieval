"""API request input normalization.

Turns whatever a caller sends - free-form text ("POST /orders params: page"),
shorthand ("查询订单 GET /orders"), or a JSON object with aliases - into one
canonical selector dict consumed by api_search.search_apis. Explicit method,
path, host, module, symbol and field selectors are hard constraints.
"""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit


METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
ALIASES = {
    "description": "intent",
    "query": "intent",
    "keywords": "intent",
    "endpoint": "path",
    "route": "path",
    "http_method": "method",
    "verb": "method",
    "domain": "host",
    "file": "path_prefix",
    "function": "symbols",
    "function_name": "symbols",
    "symbol": "symbols",
    "functions": "symbols",
    "query_params": "params",
    "parameter_names": "params",
    "parameters": "params",
    "body": "body_fields",
    "body_keys": "body_fields",
    "data_fields": "body_fields",
    "response": "response_fields",
    "response_keys": "response_fields",
    "returns": "response_fields",
    "module": "module_id",
}
ALLOWED = {
    "intent", "method", "path", "url", "host", "params", "body_fields", "response_fields", "symbols",
    "module_id", "path_prefix", "root_path", "limit", "include_code",
}
TOKEN_RE = re.compile(r"[A-Za-z_$][\w$]*|\d+|[㐀-鿿]+")


def _as_text(value: Any, field: str) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and field == "module_id":
        return str(value)
    raise ValueError(f"{field} must be a string")


def _as_terms(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = re.findall(r"[A-Za-z_$][\w$.-]*|[㐀-鿿]+", value)
    elif isinstance(value, list):
        values = []
        for item in value:
            if not isinstance(item, (str, int, float)):
                raise ValueError(f"{field} entries must be strings")
            values.append(str(item).strip())
    else:
        raise ValueError(f"{field} must be a string or list of strings")
    return list(dict.fromkeys(item for item in values if item))


def _normalize_url(value: str) -> tuple[str, str, str]:
    if not value:
        return "", "", ""
    if re.match(r"^https?://", value, re.IGNORECASE):
        parsed = urlsplit(value)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        return value, path, parsed.netloc.lower()
    path = re.sub(r"/{2,}", "/", value.strip())
    if path and not path.startswith("/"):
        path = "/" + path
    return value, path, ""


def _infer_method(intent: str) -> str:
    lowered = intent.lower()
    mentioned_methods = {
        match.upper() for match in re.findall(
            r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", intent, re.IGNORECASE
        )
    }
    if len(mentioned_methods) > 1:
        return ""
    patterns = {
        "GET": r"查询|获取|列表|详情|读取|搜索|查看|\b(get|fetch|list|search|read|query)\b",
        "POST": r"创建|新增|提交|登录|注册|发送|\b(create|add|submit|login|register|send)\b",
        "PUT": r"更新|修改|编辑|\b(update|edit|change)\b",
        "DELETE": r"删除|移除|\b(delete|remove)\b",
    }
    matches = [method for method, pattern in patterns.items() if re.search(pattern, lowered)]
    return matches[0] if len(matches) == 1 else ""


def _freeform_request(text: str) -> dict[str, Any]:
    result: dict[str, Any] = {"intent": text}
    methods = {match.upper() for match in re.findall(
        r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", text, re.IGNORECASE
    )}
    if len(methods) == 1:
        result["method"] = methods.pop()

    url_match = re.search(r"https?://[^\s<>\"'`]+", text, re.IGNORECASE)
    path_match = re.search(
        r"(?<![\w])/(?:[^/\s?#,;]+/)*[^/\s?#,;]*(?:\?[^\s#;,]*)?", text
    )
    endpoint = url_match.group(0) if url_match else (path_match.group(0) if path_match else "")
    endpoint = endpoint.rstrip(".,;:!?)]}\"'`")
    if endpoint:
        result["url"] = endpoint
    module_match = re.search(r"(?:\bmodule\b|模块)\s*#?\s*(\d+)\b", text, re.IGNORECASE)
    if module_match:
        result["module_id"] = module_match.group(1)
    symbols = [symbol for symbol in re.findall(r"[`\"]([A-Za-z_$][\w$]*)[`\"]", text)
               if symbol.upper() not in METHODS]
    if symbols:
        result["symbols"] = list(dict.fromkeys(symbols))

    label_pattern = re.compile(
        r"(?P<label>query\s+params?|params?|parameters?|body\s+fields?|request\s+body|body|"
        r"response\s+fields?|response|symbols?|function(?:_name|\s+name)?|"
        r"查询参数|参数|请求体字段|请求体|响应字段|返回字段|函数名|符号)\s*[:=]\s*",
        re.IGNORECASE,
    )
    labels = list(label_pattern.finditer(text))
    label_fields = {
        "params": "params", "param": "params", "parameters": "params", "parameter": "params",
        "query param": "params", "query params": "params", "query parameter": "params",
        "query parameters": "params", "查询参数": "params", "参数": "params",
        "body": "body_fields", "body field": "body_fields", "body fields": "body_fields",
        "request body": "body_fields", "请求体": "body_fields", "请求体字段": "body_fields",
        "response": "response_fields", "response field": "response_fields",
        "response fields": "response_fields", "响应字段": "response_fields", "返回字段": "response_fields",
        "symbol": "symbols", "symbols": "symbols", "function": "symbols", "function_name": "symbols",
        "function name": "symbols", "函数名": "symbols", "符号": "symbols",
    }
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(text)
        value_end = min((position for position in (text.find(";", label.end(), end),
                                                    text.find("\n", label.end(), end)) if position >= 0),
                        default=end)
        field = label_fields[label.group("label").lower()]
        terms = _as_terms(text[label.end():value_end].strip(" \t,:="), field)
        if terms:
            result.setdefault(field, []).extend(terms)
    for field in ("params", "body_fields", "response_fields", "symbols"):
        if field in result:
            result[field] = list(dict.fromkeys(result[field]))
    return result


def normalize_api_request(request: str | dict[str, Any]) -> dict[str, Any]:
    """Validate and canonicalize the request consumed by search_apis."""
    try:
        payload = json.loads(request) if isinstance(request, str) else request
    except json.JSONDecodeError as exc:
        if isinstance(request, str) and request.lstrip().startswith(("{", "[")):
            return {"ok": False, "errors": [f"request_json is not valid JSON: {exc.msg}"], "example": _example()}
        payload = _freeform_request(request) if isinstance(request, str) else None
    if not isinstance(payload, dict):
        return {"ok": False, "errors": ["request_json must decode to a JSON object"], "example": _example()}

    if any(not isinstance(key, str) for key in payload):
        return {"ok": False, "errors": ["request_json object keys must be strings"], "example": _example()}
    canonical: dict[str, Any] = {}
    errors: list[str] = []
    for raw_key, value in payload.items():
        lowered = raw_key.strip().lower()
        key = ALIASES.get(lowered, ALIASES.get(raw_key, lowered))
        if key not in ALLOWED:
            errors.append(f"unsupported field '{raw_key}'; use one of: {', '.join(sorted(ALLOWED))}")
            continue
        if key in canonical and canonical[key] not in (None, "", []):
            errors.append(f"duplicate fields '{raw_key}' and canonical '{key}'")
            continue
        canonical[key] = value

    try:
        intent = _as_text(canonical.get("intent"), "intent")
        method = _as_text(canonical.get("method"), "method").upper()
        path_value = _as_text(canonical.get("path"), "path")
        url_value = _as_text(canonical.get("url"), "url")
        host = _as_text(canonical.get("host"), "host").lower()
        module_id = _as_text(canonical.get("module_id"), "module_id")
        path_prefix = _as_text(canonical.get("path_prefix"), "path_prefix")
        root_path = _as_text(canonical.get("root_path"), "root_path")
        symbols = _as_terms(canonical.get("symbols"), "symbols")
        params = _as_terms(canonical.get("params"), "params")
        body_fields = _as_terms(canonical.get("body_fields"), "body_fields")
        response_fields = _as_terms(canonical.get("response_fields"), "response_fields")
    except ValueError as exc:
        errors.append(str(exc))
        intent = method = path_value = url_value = host = module_id = path_prefix = root_path = ""
        symbols = params = body_fields = response_fields = []

    if method:
        method_aliases = {"READ": "GET", "CREATE": "POST", "UPDATE": "PUT", "REMOVE": "DELETE"}
        method = method_aliases.get(method, method)
        if method not in METHODS:
            errors.append(f"method must be one of {', '.join(sorted(METHODS))}")

    method_explicit = bool(method)

    raw_url = url_value or path_value
    try:
        normalized_url, normalized_path, url_host = _normalize_url(raw_url)
        if url_host and not host:
            host = url_host
        if re.match(r"^https?://", path_value, re.IGNORECASE):
            normalized_url, normalized_path, url_host = _normalize_url(path_value)
            if not host:
                host = url_host
    except ValueError as exc:
        errors.append(f"invalid URL/path: {exc}")
        normalized_url = normalized_path = url_host = ""
    if not method:
        mentioned_methods = {
            match.upper() for match in re.findall(
                r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", intent, re.IGNORECASE
            )
        }
        if len(mentioned_methods) == 1:
            method = mentioned_methods.pop()
            method_explicit = True
        else:
            method = _infer_method(intent)
    try:
        limit = int(canonical.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
        errors.append("limit must be an integer")
    if not 1 <= limit <= 50:
        errors.append("limit must be between 1 and 50")
    include_code = canonical.get("include_code", False)
    if not isinstance(include_code, bool):
        errors.append("include_code must be boolean")
        include_code = False

    if not any((intent, normalized_path, host, symbols, params, body_fields, response_fields, module_id, path_prefix)):
        errors.append("at least one selector is required: intent, path, method+path, symbols, module_id, or fields")

    normalized = {
        "intent": intent,
        "method": method,
        "method_explicit": method_explicit,
        "url": normalized_url,
        "path": normalized_path,
        "host": host,
        "symbols": symbols,
        "params": params,
        "body_fields": body_fields,
        "response_fields": response_fields,
        "module_id": module_id,
        "path_prefix": path_prefix,
        "root_path": root_path,
        "limit": limit,
        "include_code": include_code,
    }
    if errors:
        return {"ok": False, "errors": errors, "normalized": normalized, "example": _example()}
    return {"ok": True, "normalized": normalized}


def _example() -> dict[str, Any]:
    return {
        "intent": "提交订单",
        "method": "POST",
        "path": "/api/order/create",
        "params": ["skuId", "quantity"],
        "body_fields": ["skuId", "quantity"],
        "response_fields": ["orderId"],
        "symbols": ["createOrder"],
        "limit": 10,
    }
