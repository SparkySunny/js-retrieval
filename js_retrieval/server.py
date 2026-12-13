"""MCP server: query tools plus incremental indexing over roots/.

Query tools search the shared index; index tools ingest project directories
under the managed roots/ base (see ../CLAUDE.md for the directory contract).
The embedding model is loaded once per process and shared by queries and
indexing. DB tools run in worker threads: client fires parallel tool calls
over stdio, sync sqlite in async handlers would serialize them on the loop.
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import functools
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer

from . import config
from .api_input import normalize_api_request as normalize_api
from .api_search import get_api, search_apis
from .database import connect
from .embeddings import DEFAULT_MODEL, LocalEmbedder
from .indexer import index_root
from .search import get_module, grep_source as run_grep, module_refs, search_modules as run_search

server = MCPServer("js-retrieval")
_embedder: LocalEmbedder | None = None
_embedder_failed = False
_embedder_error: str | None = None
_embedder_lock = threading.Lock()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _vector_disabled() -> bool:
    return os.environ.get("JS_RETRIEVAL_VECTOR", "1").lower() in {"0", "false", "no"}


def _shared_embedder() -> LocalEmbedder | None:
    """Process-wide model instance shared by query and index paths."""
    global _embedder, _embedder_failed, _embedder_error
    if _vector_disabled() or _embedder_failed:
        return None
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                try:
                    _embedder = LocalEmbedder()
                except Exception as exc:
                    # 降级为无向量检索继续服务, 但原因记下由查询结果带出, 不许无声消失
                    _embedder_failed = True
                    _embedder_error = f"{type(exc).__name__}: {exc}"
                    return None
    return _embedder


def _vector_note(result: dict[str, Any]) -> dict[str, Any]:
    if _embedder_failed and _embedder_error and result.get("vector") == "embedder_not_loaded":
        result["vector_error"] = _embedder_error
    return result


def _query_embedder(conn) -> LocalEmbedder | None:
    if _shared_embedder() is None:
        return None
    model_name = os.environ.get("JS_RETRIEVAL_MODEL", DEFAULT_MODEL)
    if not conn.execute("SELECT 1 FROM chunks WHERE embedding_model=? LIMIT 1", (model_name,)).fetchone():
        return None
    return _embedder


def _run(callback: Callable, *args: Any, **kwargs: Any) -> Any:
    conn = _open()
    try:
        return callback(conn, *args, **kwargs)
    finally:
        conn.close()


def _open():
    path = config.db_path()
    if not path.exists():
        raise RuntimeError(f"index database does not exist: {path}; call index_root first")
    return connect(path)


def _resolve_project_dir(project_dir: str) -> Path:
    """Resolve a project directory relative to the managed roots/ base.

    Only subdirectories of the base are accepted: the convention keeps every
    indexed project discoverable and prevents indexing arbitrary paths.
    """
    base = config.roots_dir()
    candidate = (base / project_dir).resolve()
    if candidate == base or base not in candidate.parents:
        raise ValueError(f"project_dir must name a subdirectory of {base}, got: {project_dir}")
    if not candidate.is_dir():
        raise FileNotFoundError(f"project directory does not exist: {candidate}; create it and drop the JS files first")
    return candidate


def _norm_root_path(root_path: str | None) -> str | None:
    """root_path 双形态: index_status 的绝对路径, 或相对 roots/ 的 project_dir。"""
    if not root_path:
        return root_path
    try:
        direct = Path(root_path)
        if direct.is_dir():
            return str(direct.resolve())
        expanded = (config.roots_dir() / root_path).resolve()
        if expanded.is_dir():
            return str(expanded)
    except OSError:
        pass
    return root_path


def _absorb_prefix_scope(path_prefix: str | None, root_path: str | None) -> tuple[str | None, str | None]:
    """path_prefix 传成 project_dir 形态（index_status 返回的, 如 www.example.com/app-web）时,
    它是项目圈定意图而非文件名前缀——升格为 root_path 约束, 免得对裸文件名 rel_path 匹配出静默空集。
    显式 root_path 已在场 / 绝对路径或盘符形态 → 保持字面前缀语义不动。"""
    if not path_prefix:
        return path_prefix, root_path
    p = path_prefix.replace("\\", "/")
    if root_path or ":" in p or p.startswith("/"):
        return path_prefix, root_path
    candidate = (config.roots_dir() / p).resolve()
    if not candidate.is_dir():
        return path_prefix, root_path
    return None, str(candidate)


def tool(name: str, description: str, *, blocking: bool = False) -> Callable:
    """Register an MCP tool. blocking=True runs it in a worker thread."""
    def decorate(function: Callable) -> Callable:
        @functools.wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> str:
            try:
                if blocking:
                    return _json(await asyncio.to_thread(function, *args, **kwargs))
                return _json(await function(*args, **kwargs))
            except Exception as exc:
                return _json({"error": f"{type(exc).__name__}: {exc}"})
        server.add_tool(wrapped, name=name, description=description)
        return function
    return decorate


@tool("search_modules", "模块级混合检索：符号/模块号/路径/代码字面量 + FTS5 + 向量。root_path 限单个项目，接受 project_dir 或 index_status 返回的绝对路径；path_prefix 匹配 rel_path 前缀或任一路径段开头（目录名/文件名前缀均命中，如 js/comp/core 或 48afed1.js），project_dir 形态自动升格为项目圈定。", blocking=True)
def search_modules(
    query: str,
    symbol: str | None = None,
    module_id: str | None = None,
    path_prefix: str | None = None,
    root_path: str | None = None,
    limit: int = 10,
) -> Any:
    """Search indexed JavaScript/TypeScript by exact symbol, path/module metadata, text, and local vectors."""

    def _exec(conn):
        pp, rp = _absorb_prefix_scope(path_prefix, _norm_root_path(root_path))
        return _vector_note(run_search(conn, query, symbol=symbol, module_id=module_id,
                                        path_prefix=pp, root_path=rp, limit=limit,
                                        embedder=_query_embedder(conn)))

    return _run(_exec)


@tool("get_module", "按 chunk_id、路径、模块号或符号取回原始 AST 切片；代码默认限长，源码为不可变真值。", blocking=True)
def get_module_tool(
    path: str | None = None,
    module_id: str | None = None,
    symbol: str | None = None,
    chunk_id: str | None = None,
    max_chars: int = 20000,
) -> Any:
    """Return one indexed source chunk with its original source location and dependency IDs."""
    return _run(lambda conn: get_module(conn, path=path, module_id=module_id, symbol=symbol,
                                        chunk_id=chunk_id, max_chars=max_chars))


@tool("refs", "查询 webpack 模块的 require 数字依赖和反向引用。", blocking=True)
def refs_tool(module_id: str, path: str | None = None) -> Any:
    """List a webpack module's numeric dependencies and indexed modules that reference it."""
    return _run(lambda conn: module_refs(conn, module_id, path))


@tool("grep_source", "对已索引源码做字面精确搜索，不是正则。不带 path_prefix/root_path 时默认跨全部已索引项目（scope=all indexed roots，多项目命中可能混入别资产）；path_prefix 匹配 rel_path 前缀或任一路径段开头（目录名/文件名前缀均命中，如 js/comp/core/list 或 48afed1.js），传 project_dir 形态（如 www.example.com/app-web）会自动升格为项目圈定；root_path 接受 project_dir 或绝对路径。total_matches 为全量计数，limit/offset 翻页取回截断部分；scope_files 报告圈定命中的文件数，前缀匹配 0 文件时必有 warning。", blocking=True)
def grep_source(
    query: str,
    path_prefix: str | None = None,
    root_path: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> Any:
    """Literal, case-sensitive search limited to indexed source chunks; not a filesystem-wide grep."""

    def _exec(conn):
        pp, rp = _absorb_prefix_scope(path_prefix, _norm_root_path(root_path))
        return run_grep(conn, query, path_prefix=pp, root_path=rp, limit=limit, offset=offset)

    return _run(_exec)


@tool("normalize_api_request", "接口查询输入规范器。request_json 可传自然语言/简写（如 POST /orders、查询订单 GET /orders）或 JSON 对象字符串；支持 params/body/response 字段标签、函数名、module ID。多种 HTTP 方法同时出现时不猜方法。")
async def normalize_api_request(request_json: str) -> Any:
    """Accept a free-text API request or JSON object string and return canonical selectors."""
    return normalize_api(request_json)


@tool("resolve_api", "定位接口调用点。输入同 normalize_api_request；返回方法、URL、字段、源码证据和位置。request_json 可带 root_path（project_dir 或绝对路径）/path_prefix 圈定项目，防跨资产混入；不带圈定且命中横跨多项目时返回 cross_root_warning。method 显式指定时不匹配即空，不猜其他方法；url_map 行无 method，带显式 method 的查询对它们不命中，查映射表键时不要带 method；集中路由表的键名间接调用（如 $axios.post(_.a.KEY, ...)）会沿 url_map 链解析到调用点（kind=url_map_indirect，方法从调用点代码还原，同样受显式 method 硬约束）。", blocking=True)
def resolve_api(request_json: str) -> Any:
    """Resolve API calls from free text (for example 'POST /orders') or a JSON selector object."""
    normalized = normalize_api(request_json)
    if not normalized.get("ok"):
        return normalized
    request = normalized["normalized"]
    request["root_path"] = _norm_root_path(request["root_path"])
    query = " ".join(filter(None, (
        request["intent"], request["path"], request["host"], request["method"],
        " ".join(request["symbols"]), " ".join(request["params"]),
        " ".join(request["body_fields"]), " ".join(request["response_fields"]),
    ))) or request["module_id"] or request["path_prefix"]

    def execute(conn):
        pp, rp = _absorb_prefix_scope(request["path_prefix"] or None, request["root_path"] or None)
        prefilter = run_search(
            conn, query,
            symbol=request["symbols"][0] if len(request["symbols"]) == 1 else None,
            module_id=request["module_id"] or None,
            path_prefix=pp,
            root_path=rp,
            limit=min(50, max(20, request["limit"] * 5)),
            embedder=_query_embedder(conn),
        )
        chunk_ids = [item["chunk_id"] for item in prefilter.get("results", [])]
        result = search_apis(conn, request, candidate_chunk_ids=chunk_ids)
        result["retrieval"]["prefilter_chunks"] = len(chunk_ids)
        result["retrieval"]["vector_prefilter"] = prefilter.get("vector", "disabled")
        if prefilter.get("vector") == "embedder_not_loaded" and _embedder_failed and _embedder_error:
            result["retrieval"]["vector_error"] = _embedder_error
        # 不圈定项目时跨根混入只有结果里的 root 字段能看出来——太晚也太隐蔽,
        # 命中横跨多项目就在 retrieval 里点名(多项目现场: A 项目查询混入 B 项目 w3.org url_map 噪音)
        if not (request["root_path"] or request["path_prefix"]):
            spread: dict[str, int] = {}
            for item in result["results"]:
                spread[item["source"]["root"]] = spread.get(item["source"]["root"], 0) + 1
            if len(spread) > 1:
                result["retrieval"]["cross_root_warning"] = (
                    "命中横跨 %d 个索引项目: %s ——跨资产噪声可能压住真身; "
                    "request_json 带 root_path(project_dir 形态即可)重查" % (len(spread), spread))
        return result

    return _run(execute)


@tool("get_api", "按 api_id 取回接口候选和精确原始调用证据。", blocking=True)
def get_api_tool(api_id: str) -> Any:
    """Fetch one resolved API call-site record and its exact original source evidence."""
    return _run(lambda conn: get_api(conn, api_id))


@tool("index_root", "增量索引 roots/ 下一个项目。project_dir 为相对 roots/ 的目录，如 www.example.com/app-web。SHA-256 去重，只处理新增/变更文件并做向量嵌入。", blocking=True)
def index_root_tool(project_dir: str, with_embeddings: bool = True) -> Any:
    """Incrementally index one project directory under the managed roots/ base."""
    root = _resolve_project_dir(project_dir)
    # When the shared model is unavailable (vector disabled or model failed to
    # load), degrade to structure-only indexing instead of loading a model
    # behind the caller's back.
    embedder = _shared_embedder() if with_embeddings else None
    return index_root(root, config.db_path(), with_embeddings=embedder is not None, embedder=embedder)


@tool("index_status", "列出所有已索引项目：root 路径、文件/切片/嵌入计数、上次扫描时间、解析错误（含出错文件与原因明细）。", blocking=True)
def index_status() -> Any:
    """Summarize every indexed root: counts, embedding coverage, last scan, parse-error detail."""
    conn = _open()
    try:
        # 单条往返取全表汇总; roots 表可能有没有文件的行(文件被清空后仍留档), 所以从 roots 侧驱动
        rows = conn.execute(
            """SELECT r.root_path, r.last_scan,
                      (SELECT COUNT(*) FROM files f WHERE f.root_path=r.root_path) AS files,
                      (SELECT COUNT(*) FROM chunks c WHERE c.root_path=r.root_path) AS chunks,
                      (SELECT COUNT(*) FROM chunks c WHERE c.root_path=r.root_path
                         AND c.embedding IS NOT NULL) AS embedded,
                      (SELECT COUNT(*) FROM files f WHERE f.root_path=r.root_path
                         AND f.parse_error<>'') AS errors
               FROM roots r ORDER BY r.root_path"""
        ).fetchall()
        # 解析失败只给计数等于让人盲猜: 逐文件带出 rel_path + 原因片段(封顶10条防大 fmt 树刷屏,
        # <应用>-fmt 的 _residue 原样字节段 parse error 本就是设计内兜底, 一次就是 23+)
        err_detail: dict[str, list[dict[str, str]]] = {}
        for f in conn.execute(
            "SELECT root_path, rel_path, parse_error FROM files WHERE parse_error<>'' ORDER BY root_path, rel_path"
        ).fetchall():
            err_detail.setdefault(f["root_path"], []).append(
                {"rel_path": f["rel_path"], "error": (f["parse_error"] or "")[:160]})
        projects = []
        for row in rows:
            item = {
                "project_dir": config.project_dir(row["root_path"]),
                "root_path": row["root_path"],
                "files": row["files"],
                "chunks": row["chunks"],
                "embedded": row["embedded"],
                "parse_errors": row["errors"],
                "last_scan": row["last_scan"],
            }
            if row["errors"]:
                shown = err_detail.get(row["root_path"], [])
                item["parse_error_files"] = shown[:10]
                if len(shown) > 10:
                    item["parse_error_files_note"] = f"仅列前10条, 共{len(shown)}个出错文件"
            projects.append(item)
        return {
            "database": str(config.db_path().resolve()),
            "projects": projects,
            "totals": {
                "files": sum(item["files"] for item in projects),
                "chunks": sum(item["chunks"] for item in projects),
                "embedded": sum(item["embedded"] for item in projects),
            },
        }
    finally:
        conn.close()


# ---------- fmt 管线封装 (js-retrieval/fmt 薄封装: 深读增强层) ----------
#
# 查询链路(index_root + 检索工具)不依赖这里任何工具; format_bundle /
# verify_tree / annotate_start / annotate_status 是首次深读大 bundle 时的
# 增强路径。实现为 subprocess 调 <repo>/fmt/fmt_cli.py, fmt_cli 不改;
# annotate 是分钟级长任务, start 工具只提交 detached 子进程立即返回, 进度
# 靠 status 工具读 pidfile + manifest。凭据(ANTHROPIC_*)从本进程 env 继承。


def _fmt_cli() -> Path:
    override = os.environ.get("JS_FORMAT_CLI")
    p = Path(override) if override else Path(__file__).resolve().parents[1] / "fmt" / "fmt_cli.py"
    if not p.is_file():
        raise FileNotFoundError(f"fmt_cli.py 不存在: {p} (可用 JS_FORMAT_CLI 覆盖路径)")
    return p


def _under_roots(value: str, kind: str | None = None) -> Path:
    """相对 roots/ 的路径或绝对路径 → 绝对路径; 必须落在 roots/ 树内(证据边界)。
    kind='file'/'dir' 时校验存在性, None 只圈位置(输出目录可不存在, format 会建)。"""
    p = Path(value)
    if not p.is_absolute():
        p = config.roots_dir() / p
    p = p.resolve()
    base = config.roots_dir()
    if p == base or base not in p.parents:
        raise ValueError(f"路径须在 roots/ 下: {value} → {p}")
    if kind == "file" and not p.is_file():
        raise FileNotFoundError(f"源文件不存在: {p}")
    if kind == "dir" and not p.is_dir():
        raise FileNotFoundError(f"目录不存在: {p}")
    return p


def _fmt_env() -> dict:
    # 子进程走管道/日志文件, 显式 UTF-8 免 Windows 本地代码页把中文进度行写花;
    # UNBUFFERED 让 detached annotate 的进度行实时落 .annotate.log(status 的 log_tail 才有货)
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}


def _run_fmt(cmd_args: list[str], timeout: int, want: str = "json") -> dict:
    """同步跑 fmt_cli, 捕获输出。want='json' 解析 stdout 为 result 字段, 否则给文本行。"""
    cmd = [sys.executable, str(_fmt_cli())] + cmd_args
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=_fmt_env())
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    result: dict = {"exit_code": proc.returncode, "args": cmd_args}
    if want == "json":
        try:
            result["result"] = json.loads(out)
        except ValueError:
            result["stdout_tail"] = out[-2000:]
    else:
        result["lines"] = [ln for ln in out.splitlines() if ln.strip()][-60:]
    if err:
        result["stderr_tail"] = err[-2000:]
    return result


def _pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _annotate_running(info: dict) -> bool:
    """pidfile 记录的 annotate 进程是否还活着。仅 _pid_alive 不够: Windows pid 会被
    复用(taskkill 后旧 pid 落到无关进程上, 实测踩过), 所以再用进程创建时间兜底——
    创建时间晚于提交时刻 60s 以上的必是复用的新进程, 判死(可重新提交)。"""
    pid = info.get("pid")
    if not pid or not _pid_alive(int(pid)):
        return False
    started = info.get("started")
    if not started or os.name != "nt":
        return True
    try:
        deadline = _dt.datetime.fromisoformat(started).timestamp() + 60.0
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        h = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            creation, exit_t, kernel_t, user_t = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(h, ctypes.byref(creation), ctypes.byref(exit_t),
                                            ctypes.byref(kernel_t), ctypes.byref(user_t)):
                return True  # 查不到创建时间就保守按活着
            created_unix = ((creation.dwHighDateTime << 32) | creation.dwLowDateTime) / 1e7 - 11644473600
            return created_unix <= deadline
        finally:
            kernel32.CloseHandle(h)
    except (ValueError, OSError, AttributeError):
        return True  # 解析失败保守按活着


@tool("format_bundle", "把 roots/ 下的大压缩 bundle 按 AST 模块边界切分 + prettier 格式化为 <应用>-fmt 树(深读增强层, 非查询前提: 不跑此工具检索照常)。source 为相对 roots/ 的原始 JS 路径(如 demo/pc-console/all-min.js); tree 省略时按 roots/<目标>/<应用>/ 自动推导 <应用>-fmt/。同步秒级返回, 切分/等价校验失败会中止不落产物。", blocking=True)
def format_bundle(source: str, tree: str | None = None, force: bool = False) -> Any:
    """Split and prettier-format one large bundle into a parallel -fmt tree (js-format 层①)."""
    src = _under_roots(source, "file")
    cmd = ["format", "--source", str(src)]
    if tree:
        cmd += ["--tree", str(_under_roots(tree))]
    if force:
        cmd += ["--force"]
    return _run_fmt(cmd, timeout=900)


@tool("verify_tree", "独立复核 fmt 树确定性保证: 源 sha 绑定、span 铺满字节对账、residue 字节一致、AST 值级等价重判、无孤儿文件(秒级)。tree 为相对 roots/ 的 fmt 树目录(如 www.example.com-fmt)。", blocking=True)
def verify_tree(tree: str) -> Any:
    """Re-verify one fmt tree from the files on disk (js-format 层③)."""
    t = _under_roots(tree, "dir")
    r = _run_fmt(["verify", "--tree", str(t)], timeout=600, want="text")
    r["ok"] = r["exit_code"] == 0
    return r


@tool("annotate_start", "后台提交 fmt 树语义标注(廉价模型逐模块注入 @annot 头, 可断点续跑): server 起 detached 子进程跑 fmt_cli annotate, 立即返回不阻塞会话。仅补 pending/failed 单元; refresh=true 全量重标。凭据须已在环境(ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN, 端点 ANTHROPIC_BASE_URL)。同树已有任务在跑时拒绝重复提交(并发写 manifest 有风险)。", blocking=True)
def annotate_start(tree: str, workers: int = 4, model: str | None = None,
                   refresh: bool = False, limit: int = 0) -> Any:
    """Submit a detached annotate subprocess for one fmt tree (js-format 层②, async)."""
    t = _under_roots(tree, "dir")
    pidfile = t / ".annotate.pid"
    if pidfile.is_file():
        try:
            info = json.loads(pidfile.read_text("utf-8"))
            if _annotate_running(info):
                return {"already_running": True, "pid": info.get("pid"),
                        "started": info.get("started"),
                        "hint": "同树并发写 manifest 有风险, 已拒绝; annotate_status 查进度, 结束后再提交"}
        except (ValueError, OSError):
            pass  # 损坏/陈旧 pidfile: 进程已死, 直接覆盖续跑
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return {"error": "缺 API 凭据: 设 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN (端点 ANTHROPIC_BASE_URL)"}
    cmd = [sys.executable, str(_fmt_cli()), "annotate", "--tree", str(t),
           "--workers", str(max(1, workers))]
    if model:
        cmd += ["--model", model]
    if refresh:
        cmd += ["--refresh"]
    if limit > 0:
        cmd += ["--limit", str(limit)]
    log_path = t / ".annotate.log"
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    with open(log_path, "w", encoding="utf-8") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=_fmt_env(),
                                creationflags=flags, close_fds=True)
    pidfile.write_text(json.dumps({
        "pid": proc.pid,
        "started": _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat(),
        "cmd": cmd,
    }, ensure_ascii=False), "utf-8")
    return {"submitted": True, "pid": proc.pid, "tree": str(t), "log": str(log_path),
            "workers": max(1, workers),
            "model": model or os.environ.get("JS_FORMAT_MODEL", "haiku"),
            "hint": "annotate_status(tree) 查进度; 单元失败不断链, 重提交只补失败"}


@tool("annotate_status", "查 fmt 树标注进度: pid 存活判断 running + 树内各 bundle 的 ok/pending/failed/skipped 计数(status 语义) + .annotate.log 尾部进度行。tree 为相对 roots/ 的 fmt 树目录。", blocking=True)
def annotate_status(tree: str) -> Any:
    """Report annotate progress for one fmt tree: running pid + per-bundle counts + log tail."""
    t = _under_roots(tree, "dir")
    running = False
    pid = started = None
    pidfile = t / ".annotate.pid"
    if pidfile.is_file():
        try:
            info = json.loads(pidfile.read_text("utf-8"))
            pid, started = info.get("pid"), info.get("started")
            running = _annotate_running(info)
        except (ValueError, OSError):
            pass
    status = _run_fmt(["status", "--tree", str(t)], timeout=120)
    log_path = t / ".annotate.log"
    log_tail = None
    if log_path.is_file():
        try:
            lines = log_path.read_text("utf-8", errors="replace").splitlines()
            log_tail = lines[-15:] if lines else []
        except OSError:
            pass
    return {"running": running, "pid": pid, "started": started,
            "log": str(log_path), "log_tail": log_tail,
            "bundles": status.get("result", status)}


if __name__ == "__main__":
    if os.environ.get("JS_RETRIEVAL_TRANSPORT", "stdio") == "http":
        # Long-lived streamable-HTTP server: one process, one warm embedding
        # model, shared by every client. Bind stays loopback unless the host
        # is set explicitly (see serve_http.ps1 for the lab network setup).
        asyncio.run(server.run_streamable_http_async(
            host=os.environ.get("JS_RETRIEVAL_HOST", "127.0.0.1"),
            port=int(os.environ.get("JS_RETRIEVAL_PORT", "8765")),
        ))
    else:
        asyncio.run(server.run_stdio_async())
