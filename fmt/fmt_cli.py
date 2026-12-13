"""JS 格式化管线 CLI (js-retrieval/fmt)。

层① format:   借 js-retrieval 提取器按 AST 模块边界切分 → prettier 逐单元格式化 → <应用>-fmt 树 + manifest
层③ verify:   独立复核: 源 sha、span 铺满对账、residue 字节对账、AST 等价(值级)重判、无孤儿文件
层② annotate: 廉价模型(Anthropic 兼容 API 直调, ANTHROPIC_* env 自填凭据)逐模块语义标注, 注入 @annot 头注释, 可断点续跑
尾部 index:   调 js-retrieval.index_root 把格式化树入共享索引(双形态命中)

原始证据永不改写: 本工具只读源文件, 一切产物落在 roots/<域名>/<应用>-fmt/ 独立树。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
# 部署形态可不同: 允许环境变量改指 js-retrieval 位置(默认即本目录的父目录 js-retrieval/)
JS_RETRIEVAL_DIR = Path(os.environ.get("JS_FORMAT_JS_RETRIEVAL_DIR") or TOOL_DIR.parent)
WORKER = TOOL_DIR / "node" / "fmt_worker.cjs"
DEFAULT_EXTRACTOR = JS_RETRIEVAL_DIR / "extractor" / "ast_extract.cjs"

TOOL = "js-format"
MANIFEST_VERSION = 1
INLINE_GAP_MAX = 32          # 超过的 gap 才落成 residue 文件, 以下(逗号/空白)进 manifest 内联记录
ANNOT_MAX_CHARS = 4000
ANNOT_PROMPT_MAX_BODY = 120_000
API_TIMEOUT = 300
ANNOT_MAX_TOKENS = 4000      # 推理模型先吐 thinking 块, 预算给够再取 text
ANNOT_RETRIES = 2           # 单元内重试, 吸收模型方差/瞬时故障; 耗尽记 failed 仍可续跑
TRANSIENT_HTTP = (429, 500, 502, 503, 504)

HEADER_PREFIXES = ("/* @fmt ", "/* @doc ", "/* @annot")


def die(msg: str, code: int = 2) -> None:
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(code)


def utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------- utf-16 精确切片: 提取器偏移即 UTF-16 code unit, 含星体字符时 Python 下标会错位 ----------

class U16Text:
    def __init__(self, text: str):
        self.text = text
        self.b = text.encode("utf-16-le")
        self.length = len(self.b) // 2

    def slice(self, start: int, end: int) -> str:
        return self.b[start * 2:end * 2].decode("utf-16-le")


def complement(spans: list[tuple[int, int]], total: int) -> list[tuple[int, int]]:
    """已排序不重叠区间的补集(字节对账的 gap 面)。"""
    gaps, cursor = [], 0
    for s, e in spans:
        if s > cursor:
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    if cursor < total:
        gaps.append((cursor, total))
    return gaps


def safe_name(text: str, cap: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_$\-.]", "-", text)[:cap].strip("-.") or "x"
    return cleaned


def unit_filename(kind: str, module_id: str, symbol: str, seq: int, used: set[str]) -> str:
    if kind == "webpack-module" and module_id:
        base = "m" + (module_id.zfill(4) if module_id.isdigit() else safe_name(module_id))
    else:
        base = "c%04d" % seq + ("." + safe_name(symbol, 40) if symbol else "")
    name = base + ".js"
    n = 2
    while name in used:
        name = f"{base}.d{n}.js"
        n += 1
    used.add(name)
    return name


# ---------- 管线头注释: @fmt 溯源(确定性) / @doc 原始前导注释 / @annot 模型标注 ----------

def fmt_header(meta: dict) -> str:
    # meta 含提取器来的任意字符串(模块 id/refs/symbol): 不清洗则值里的 */ 提前终止头注释
    return "/* @fmt " + json.dumps(_scrub_header_value(meta), ensure_ascii=False, separators=(",", ":")) + " */"


def doc_header(doc: str) -> str:
    return "/* @doc " + json.dumps(doc.replace("*/", "*\\/"), ensure_ascii=False) + " */"


def annot_header(text: str, model: str) -> str:
    body = text.replace("*/", "*\\/")
    return '/* @annot {"model":%s,"date":%s}\n%s\n*/' % (
        json.dumps(_scrub_header_value(model)), json.dumps(_dt.date.today().isoformat()), body)


def _scrub_header_value(value):
    """头注释是 JS 注释文本: 字符串值里的 */ 会提前终止注释——递归清洗, 非字符串原样保留。"""
    if isinstance(value, list):
        return [_scrub_header_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub_header_value(v) for k, v in value.items()}
    if not isinstance(value, str):
        return value
    cleaned = "".join(ch for ch in value.replace("*/", "*\\/") if ord(ch) >= 32)
    return cleaned[:120]


def split_headers(file_text: str) -> tuple[list[str], str]:
    """剥掉文件顶部的管线头(只认 @fmt/@doc/@annot 前缀), 模块自身的注释不会被误剥。"""
    rest = file_text
    headers: list[str] = []
    while True:
        s = rest.lstrip()
        if not any(s.startswith(p) for p in HEADER_PREFIXES):
            return headers, s.lstrip("\n")
        close = s.find("*/")
        if close < 0:
            raise ValueError("unterminated pipeline header comment")
        headers.append(s[:close + 2])
        rest = s[close + 2:]


def parse_fmt_header(headers: list[str]) -> dict:
    for h in headers:
        if h.startswith("/* @fmt "):
            return json.loads(h[len("/* @fmt "):-2])
    raise ValueError("missing @fmt header")


# ---------- 子进程: 提取器(单发) 与 格式化 worker(驻留) ----------

def run_extractor(extractor: Path, source: Path) -> dict:
    proc = subprocess.run(
        ["node", str(extractor)],
        input=json.dumps({"request_id": 1, "path": str(source)}),
        capture_output=True, text=True, encoding="utf-8", timeout=600,
    )
    if proc.returncode != 0:
        die(f"extractor failed({proc.returncode}): {proc.stderr.strip()[:400]}")
    # 只按 \n 分帧: splitlines 会把 JSON 串里未转义的 U+2028/U+2029 当断行, 拦腰截断响应
    for line in proc.stdout.split("\n"):
        if line.strip():
            return json.loads(line)
    die("extractor produced no response line")


class Worker:
    REQUEST_TIMEOUT = 600  # 单请求看门狗: worker 卡死(如 prettier 死循环)不能拖垮整管线

    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            ["node", str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
        )
        self._id = 0

    def call(self, cmd: str, **payload) -> dict:
        self._id += 1
        request = {"request_id": self._id, "cmd": cmd, **payload}
        assert self.proc.stdin and self.proc.stdout
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()
        timer = threading.Timer(self.REQUEST_TIMEOUT, self.proc.kill)
        timer.start()
        try:
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    self.proc.stdin.close()
                    err = (self.proc.stderr.read() or "")[:400]
                    die(f"fmt_worker exited early (或看门狗超时被杀): {err}")
                response = json.loads(line)
                if response.get("request_id") == request["request_id"]:
                    return response
        finally:
            timer.cancel()

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=10)
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream:
                    stream.close()
        except Exception:
            self.proc.kill()


def save_manifest(bundle_dir: Path, manifest: dict) -> None:
    tmp = bundle_dir / "_manifest.json.tmp"
    tmp.write_bytes((json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    tmp.replace(bundle_dir / "_manifest.json")


def load_manifest(bundle_dir: Path) -> dict:
    return json.loads((bundle_dir / "_manifest.json").read_text("utf-8"))


def bundle_dirs(tree: Path) -> list[Path]:
    if (tree / "_manifest.json").is_file():
        return [tree]
    found = sorted(p.parent for p in tree.glob("*/_manifest.json"))
    if not found:
        die(f"{tree} 下没有 _manifest.json (先 format?)")
    return found


# ---------- 层① format ----------

def default_tree(source: Path) -> Path | None:
    roots = JS_RETRIEVAL_DIR / "roots"
    try:
        rel = source.relative_to(roots)
    except ValueError:
        return None
    parts = list(rel.parts)[:-1]
    if not parts:
        return None
    parts[-1] = parts[-1] + "-fmt"
    return roots.joinpath(*parts)


def cmd_format(args: argparse.Namespace) -> int:
    source = Path(args.source).resolve()
    if not source.is_file():
        die(f"source not found: {source}")
    raw = source.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")  # BOM 保留为首字符, 偏移系一致
    except UnicodeDecodeError as e:
        die(f"source is not valid UTF-8: {e}")

    tree = Path(args.tree).resolve() if args.tree else default_tree(source)
    if tree is None:
        die("源不在 js-retrieval/roots/<域名>/<应用>/ 下, 须显式 --tree <应用>-fmt 目录")
    if not tree.name.endswith("-fmt"):
        print(f"warning: 目录名 {tree.name} 不符合 <应用>-fmt 契约", file=sys.stderr)
    if tree == source or tree in source.parents:
        die(f"--tree 不得是源文件或其祖先目录 ({tree}) — 会写进/删掉原始证据")
    bundle_dir = tree / source.stem
    manifest_path = bundle_dir / "_manifest.json"

    if manifest_path.exists() and not args.force:
        try:
            old = json.loads(manifest_path.read_text("utf-8"))
            if old["source"]["sha256"] == source_sha:
                print(f"已是当前版本: {len(old['units'])} 单元, --force 重建")
                return 0
        except (json.JSONDecodeError, KeyError):
            pass  # 损坏清单按过期处理, 落到 die 走 force 重建
        die("树内是旧版本(source sha 不符), --force 重建")
    if bundle_dir.exists():
        if not manifest_path.exists() and any(bundle_dir.iterdir()):
            die(f"{bundle_dir} 非空且无 _manifest.json — 非本工具产物, 拒删 (人工移走后重跑)")
        shutil.rmtree(bundle_dir)

    extraction = run_extractor(Path(args.extractor), source)
    u16 = U16Text(text)
    manifest = {
        "tool": TOOL, "manifest_version": MANIFEST_VERSION, "created": utcnow(),
        "source": {"path": str(source), "sha256": source_sha, "size": len(raw), "utf16_len": u16.length},
        "extractor": str(Path(args.extractor).resolve()),
        "prettier": subprocess.run(
            ["node", "-e", "console.log(require('prettier/package.json').version)"],
            capture_output=True, text=True, cwd=str(WORKER.parent)).stdout.strip(),
        "mode": "modules", "units": [], "gaps": [], "segments": [],
    }

    if extraction.get("parse_error"):
        manifest["mode"] = "segments"
        manifest["parse_error"] = extraction["parse_error"]
        _write_segments(bundle_dir, u16, manifest, args)
    else:
        _write_modules(bundle_dir, u16, manifest, extraction)

    save_manifest(bundle_dir, manifest)
    stats = manifest["stats"]
    print(json.dumps({
        "tree": str(bundle_dir), "mode": manifest["mode"],
        "source_sha256": source_sha, **stats,
    }, ensure_ascii=False, indent=2))
    return 0


def _write_segments(bundle_dir: Path, u16: U16Text, manifest: dict, args: argparse.Namespace) -> None:
    # 不可解析: 退原始字节带重叠分段, 不格式化(字节恒等)
    seg_bytes, overlap = args.seg_bytes, args.seg_overlap
    if overlap >= seg_bytes // 2:
        die("seg-overlap 必须显著小于 seg-bytes")
    bundle_dir.mkdir(parents=True, exist_ok=True)
    segs_dir = bundle_dir / "_residue"
    segs_dir.mkdir()
    segments, pos, seq = [], 0, 0
    while pos < u16.length:
        end = min(pos + seg_bytes, u16.length)
        seq += 1
        name = f"seg{seq:04d}.js"
        seg = u16.slice(pos, end)
        (segs_dir / name).write_bytes(seg.encode("utf-8"))
        segments.append({"file": f"_residue/{name}", "span": [pos, end], "sha256": sha256_text(seg)})
        pos = end if end >= u16.length else end - overlap
    manifest["segments"] = segments
    manifest["stats"] = {
        "segments": len(segments), "overlap_utf16": overlap,
        "bytes_total": u16.length, "units": 0, "residue_files": 0, "inline_gaps": 0,
        "prettier_units": 0, "verbatim_units": 0, "ast_equiv": 0,
    }


def _write_modules(bundle_dir: Path, u16: U16Text, manifest: dict, extraction: dict) -> None:
    chunks = extraction["chunks"]
    if not chunks:
        die("提取器返回 0 chunk 且无 parse_error — 空文件?")
    parser = "typescript" if extraction.get("parser") == "babel-typescript" else "babel"
    spans = []
    for c in chunks:
        s, e = c["start_offset_utf16"], c["end_offset_utf16"]
        if not (0 <= s < e <= u16.length):
            die(f"chunk span 越界: [{s},{e}) / len {u16.length} ({c.get('kind')})")
        spans.append((s, e))
    ordered = sorted(range(len(chunks)), key=lambda i: spans[i])
    for a, b in zip(ordered, ordered[1:]):
        if spans[b][0] < spans[a][1]:
            die(f"chunk span 重叠: {spans[a]} 与 {spans[b]} — 提取器异常, 拒切")
    if u16.slice(*spans[ordered[0]]) != chunks[ordered[0]]["code"]:
        die("切片与提取器 code 不一致 — UTF-16 偏移解释有误, 立即中止")

    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "_residue").mkdir()
    worker = Worker()
    used: set[str] = set()
    units, stats_ok = [], {"prettier": 0, "verbatim": 0, "verbatim_unequiv": 0, "equiv": 0}
    try:
        for seq, idx in enumerate(ordered, 1):
            chunk = chunks[idx]
            s, e = spans[idx]
            code = chunk["code"]
            name = unit_filename(chunk["kind"], chunk.get("module_id", ""), chunk.get("symbol", ""), seq, used)
            body, fmt, reason, equiv_failed = None, "verbatim", "", False
            resp = worker.call("fmt", code=code, parser=parser)
            if resp["ok"]:
                candidate = resp["text"]
                if resp.get("equiv_ok"):
                    body, fmt = candidate, "prettier"
                else:
                    # prettier 成功却不等价 = 工具级异常: 退 verbatim 保真, 逐单元记录
                    equiv_failed = True
                    reason = resp.get("reason") or "equiv failed"
            else:
                reason = resp.get("error", "") or "prettier failed"
            if body is None:
                body = code
                stats_ok["verbatim"] += 1
                if equiv_failed:
                    stats_ok["verbatim_unequiv"] += 1
            else:
                stats_ok["prettier"] += 1
                stats_ok["equiv"] += 1
            meta = {
                "src": Path(manifest["source"]["path"]).name,
                "sha16": manifest["source"]["sha256"][:16],
                "span": [s, e], "kind": chunk["kind"],
            }
            if chunk.get("module_id"):
                meta["mid"] = chunk["module_id"]
            if chunk.get("refs"):
                meta["refs"] = chunk["refs"]
            if chunk.get("symbol"):
                meta["symbol"] = chunk["symbol"][:80]
            head = fmt_header(meta)
            if chunk.get("doc"):
                head += "\n" + doc_header(chunk["doc"])
            (bundle_dir / name).write_bytes((head + "\n" + body).encode("utf-8"))
            units.append({
                "file": name, "kind": chunk["kind"], "module_id": chunk.get("module_id", ""),
                "symbol": chunk.get("symbol", ""), "span": [s, e],
                "src_sha256": sha256_text(code), "fmt": fmt,
                "ast_equiv": fmt == "prettier", "reason": reason,
                "refs": chunk.get("refs", []), "chunk_ids": chunk.get("chunk_ids", []),
                "annot": {"status": "pending"},
            })
    finally:
        worker.close()

    gaps = complement([tuple(u["span"]) for u in units], u16.length)
    gap_records = []
    for i, (s, e) in enumerate(gaps, 1):
        seg = u16.slice(s, e)
        rec: dict = {"span": [s, e], "sha256": sha256_text(seg)}
        if e - s > INLINE_GAP_MAX:
            name = f"_residue/r{i:04d}.js"
            (bundle_dir / name).write_bytes(seg.encode("utf-8"))
            rec["file"], rec["text"] = name, None
        else:
            rec["file"], rec["text"] = None, seg
        gap_records.append(rec)

    manifest["units"] = units
    manifest["gaps"] = gap_records
    manifest["stats"] = {
        "units": len(units), "prettier_units": stats_ok["prettier"], "verbatim_units": stats_ok["verbatim"],
        "verbatim_unequiv": stats_ok["verbatim_unequiv"], "ast_equiv": stats_ok["equiv"],
        "bytes_total": u16.length, "bytes_modules": sum(e - s for s, e in spans),
        "bytes_gaps": u16.length - sum(e - s for s, e in spans),
        "residue_files": sum(1 for g in gap_records if g["file"]),
        "inline_gaps": sum(1 for g in gap_records if not g["file"]),
    }


# ---------- 层③ verify ----------

def cmd_verify(args: argparse.Namespace) -> int:
    worker = Worker()
    all_ok = True
    try:
        for bundle in bundle_dirs(Path(args.tree).resolve()):
            ok, issues = _verify_bundle(bundle, worker, args.source)
            all_ok &= ok
            print(f"{'PASS' if ok else 'FAIL'} {bundle}  ({len(issues)} issues)")
            for issue in issues:
                print(f"  - {issue}")
    finally:
        worker.close()
    return 0 if all_ok else 1


def _verify_bundle(bundle_dir: Path, worker: Worker, source_override: str | None) -> tuple[bool, list[str]]:
    issues: list[str] = []
    m = load_manifest(bundle_dir)
    source = Path(source_override or m["source"]["path"])
    if not source.is_file():
        return False, [f"source missing: {source}"]
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != m["source"]["sha256"]:
        return False, [f"source sha mismatch — 源已变化, 此树过期 (manifest {m['source']['sha256'][:12]})"]
    u16 = U16Text(raw.decode("utf-8"))

    if m["mode"] == "segments":
        prev_end = 0
        covered = 0
        for seg in m["segments"]:
            if seg["span"][0] > prev_end:
                issues.append(f"segments 在 {prev_end} 处有未覆盖缝隙")
                break
            prev_end = seg["span"][1]
            f = bundle_dir / seg["file"]
            if not f.is_file():
                issues.append(f"segment file missing: {seg['file']}")
                continue
            expect = u16.slice(*seg["span"])
            if f.read_text("utf-8") != expect or sha256_text(expect) != seg["sha256"]:
                issues.append(f"segment byte mismatch: {seg['file']}")
            covered = seg["span"][1]
        if m["segments"] and (m["segments"][0]["span"][0] != 0 or covered != u16.length):
            issues.append("segments do not cover [0, len)")
    else:
        tiles = []
        for unit in m["units"]:
            f = bundle_dir / unit["file"]
            if not f.is_file():
                issues.append(f"unit file missing: {unit['file']}")
                continue
            try:
                headers, body = split_headers(f.read_text("utf-8"))
            except ValueError as e:
                issues.append(f"{unit['file']}: {e}")
                continue
            try:
                prov = parse_fmt_header(headers)
            except ValueError as e:
                issues.append(f"{unit['file']}: {e}")
                continue
            if prov.get("span") != unit["span"] or prov.get("sha16") != m["source"]["sha256"][:16]:
                issues.append(f"{unit['file']}: @fmt 溯源与 manifest 不符")
            orig = u16.slice(*unit["span"])
            if unit["fmt"] == "prettier":
                eq = worker.call("equiv", a=orig, b=body)
                if not eq["ok"] or not eq["equal"]:
                    issues.append(f"{unit['file']}: AST 不等价 — {eq.get('reason') or eq.get('error')}")
            else:
                if body != orig:
                    issues.append(f"{unit['file']}: verbatim 单元与原文不符")
            if unit["annot"]["status"] == "ok" and not any(h.startswith("/* @annot") for h in headers):
                issues.append(f"{unit['file']}: manifest 标注 ok 但文件无 @annot")
            tiles.append(tuple(unit["span"]))
        for g in m["gaps"]:
            expect = u16.slice(*g["span"])
            if sha256_text(expect) != g["sha256"]:
                issues.append(f"gap span {g['span']}: 源切片 hash 不符(源真的变过?)")
            if g["file"]:
                gf = bundle_dir / g["file"]
                if not gf.is_file() or gf.read_text("utf-8") != expect:
                    issues.append(f"gap file 字节不符: {g['file']}")
            elif g["text"] != expect:
                issues.append(f"gap 内联文本不符: span {g['span']}")
            tiles.append(tuple(g["span"]))
        tiles.sort()
        cursor = 0
        for s, e in tiles:
            if s != cursor:
                issues.append(f"span 铺面在 {cursor} 处断裂/重叠 (next [{s},{e}))")
                break
            cursor = e
        if tiles and (tiles[0][0] != 0 or cursor != u16.length):
            issues.append(f"span 未铺满 [0,{u16.length}) — 止于 {cursor}")

    known = {u["file"] for u in m["units"]} | {g["file"] for g in m["gaps"] if g["file"]} | \
            {s["file"] for s in m["segments"]}
    for f in bundle_dir.rglob("*.js"):
        rel = f.relative_to(bundle_dir).as_posix()
        if rel not in known:
            issues.append(f"孤儿文件(不在 manifest): {rel}")
    return not issues, issues


# ---------- 层② annotate ----------

def call_api(prompt: str, model: str, max_tokens: int = ANNOT_MAX_TOKENS) -> str:
    """标注走 Anthropic 兼容 API 直调; 端点/凭据用标准 ANTHROPIC_* env, 使用者自填。"""
    base = (os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").rstrip("/")
    key = os.environ.get("ANTHROPIC_API_KEY") or ""
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN") or ""
    if not key and not token:
        raise RuntimeError("缺 API 凭据: 设 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN")
    headers = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
    if key:
        headers["x-api-key"] = key
    if token:
        headers["authorization"] = "Bearer " + token
    body = json.dumps({"model": model, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
    req = urllib.request.Request(base + "/v1/messages", data=body, headers=headers, method="POST")
    payload = None
    for attempt in range(3):  # 瞬时故障(限流/网关抖动)退避重试, 其余立刻抛
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:200]
            if e.code in TRANSIENT_HTTP and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"api http {e.code}: {detail}")
    if payload.get("type") == "error":
        raise RuntimeError(payload.get("error", {}).get("message", "api error"))
    texts = [b.get("text", "") for b in payload.get("content", []) if b.get("type") == "text"]
    if not texts:
        raise RuntimeError(f"响应无文本块(stop_reason={payload.get('stop_reason')}): "
                            + json.dumps(payload, ensure_ascii=False)[:200])
    return "\n".join(texts)


def sanitize_annot(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32)[:ANNOT_MAX_CHARS]


ANNOT_PROMPT = """你是前端逆向工程标注员。下面是一个 webpack 模块或代码单元(已格式化)。用简体中文严格输出四行, 每行以指定前缀开头, 不输出代码或多余内容:
summary: <一句话概括本单元功能>
exports: <对外导出(如 e.exports 赋值), 无则写 无>
apis: <出现的网络请求路径/API 端点, 无则写 无>
notes: <值得注意的实现细节(鉴权/密钥/加密/白名单/调试开关/隐藏逻辑), 无则写 无>

单元源码:
"""


def cmd_annotate(args: argparse.Namespace) -> int:
    if not args.dry_run and not (os.environ.get("ANTHROPIC_API_KEY")
                                 or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        die("annotate 需要 API 凭据: 设 ANTHROPIC_API_KEY 或 ANTHROPIC_AUTH_TOKEN"
            " (端点可 ANTHROPIC_BASE_URL 覆盖)")
    total = 0
    for bundle in bundle_dirs(Path(args.tree).resolve()):
        m = load_manifest(bundle)
        if m["mode"] == "segments":
            print(f"skip {bundle}: segments 模式无可标注单元")
            continue
        pending = [u for u in m["units"] if args.refresh or u["annot"]["status"] in ("pending", "failed")]
        if args.limit:
            pending = pending[:args.limit]
        if not pending:
            print(f"{bundle.name}: 无待标注单元")
            continue
        print(f"{bundle.name}: 待标注 {len(pending)} 个 (model={args.model}, workers={args.workers})")
        lock = threading.Lock()

        def work(unit: dict) -> int:
            f = bundle / unit["file"]
            headers, body = split_headers(f.read_text("utf-8"))
            if len(body) > ANNOT_PROMPT_MAX_BODY:
                unit["annot"] = {"status": "skipped_large", "chars": len(body)}
                with lock:
                    save_manifest(bundle, m)
                    print(f"  skip-large {unit['file']}")
                return 0
            prompt = ANNOT_PROMPT + body
            if args.dry_run:
                with lock:
                    print(f"--- {unit['file']} ({len(body)} chars) ---\n{prompt[:300]}…")
                return 0
            err = ""
            for attempt in range(ANNOT_RETRIES + 1):  # 预算型失败(thinking 吃光 tokens)重试时翻倍
                try:
                    raw = call_api(prompt, args.model,
                                   ANNOT_MAX_TOKENS * (2 ** min(attempt, 1)))
                    annot = sanitize_annot(raw)
                    if annot and "summary:" in annot:
                        break
                    err = f"bad output: {raw[:200]}"
                except Exception as e:
                    err = str(e)[:300]
                if attempt < ANNOT_RETRIES:
                    print(f"  retry {unit['file']} ({attempt + 2}/{ANNOT_RETRIES + 1}): {err[:80]}")
            else:  # 单元失败不断链: 记 failed 继续下一单元, 续跑可再补
                unit["annot"] = {"status": "failed", "error": err}
                with lock:
                    save_manifest(bundle, m)
                    print(f"  failed {unit['file']}: {err[:120]}")
                return 0
            keep = [h for h in headers if not h.startswith("/* @annot")]
            f.write_bytes(("\n".join(keep + [annot_header(annot, args.model)]) + "\n" + body).encode("utf-8"))
            unit["annot"] = {"status": "ok", "model": args.model, "date": _dt.date.today().isoformat(),
                            "chars": len(annot)}
            with lock:
                save_manifest(bundle, m)
                print(f"  ok {unit['file']}")
            return 1

        if args.dry_run:
            for unit in pending:
                work(unit)
        else:
            with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
                total += sum(pool.map(work, pending))
    if not args.dry_run:
        print(f"annotated: {total}")
    return 0


# ---------- 尾部 index ----------

def cmd_index(args: argparse.Namespace) -> int:
    tree = Path(args.tree).resolve()
    if (tree / "_manifest.json").is_file():
        tree = tree.parent  # 允许指 bundle 目录, 实际入整树
    sys.path.insert(0, str(JS_RETRIEVAL_DIR))
    from js_retrieval.config import db_path as default_db
    from js_retrieval.indexer import index_root
    db = Path(args.db).expanduser() if args.db else Path(default_db())
    report = index_root(tree, db, with_embeddings=not args.no_embeddings)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["total_parse_errors"] == 0 else 2


# ---------- status ----------

def cmd_status(args: argparse.Namespace) -> int:
    rows = []
    for bundle in bundle_dirs(Path(args.tree).resolve()):
        m = load_manifest(bundle)
        annots = [u["annot"]["status"] for u in m["units"]]
        rows.append({
            "bundle": bundle.name, "source": m["source"]["path"],
            "source_sha256": m["source"]["sha256"][:16], "created": m["created"],
            "mode": m["mode"], "units": len(m["units"]),
            "annot_ok": annots.count("ok"), "annot_pending": annots.count("pending"),
            "annot_failed": annots.count("failed"), "annot_skipped_large": annots.count("skipped_large"),
            "stats": m.get("stats", {}),
        })
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="JS 格式化管线: 切分格式化 → 验证 → 语义标注 → 入库")
    ap.add_argument("--extractor", default=str(DEFAULT_EXTRACTOR))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("format", help="按 AST 模块边界切分并格式化 → <应用>-fmt 树")
    p.add_argument("--source", required=True, help="原始 bundle 路径(只读)")
    p.add_argument("--tree", help="输出树; 默认由 roots/<域名>/<应用>/ 推导出 <应用>-fmt/")
    p.add_argument("--force", action="store_true", help="重建已有树(先删后建)")
    p.add_argument("--seg-bytes", type=int, default=262_144)
    p.add_argument("--seg-overlap", type=int, default=4096)
    p.set_defaults(fn=cmd_format)

    p = sub.add_parser("verify", help="独立复核: 不丢码/不改逻辑/无孤儿文件")
    p.add_argument("--tree", required=True)
    p.add_argument("--source", help="覆盖 manifest 里的源路径(源文件被移动时)")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("annotate", help="廉价模型语义标注注入 @annot 头, 可断点续跑")
    p.add_argument("--tree", required=True)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--model", default=os.environ.get("JS_FORMAT_MODEL", "haiku"))
    p.add_argument("--workers", type=int, default=4,
                  help="并发 API 调用数(瓶颈是端点延迟与限流, 不是本地算力)")
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_annotate)

    p = sub.add_parser("index", help="把格式化树入 js-retrieval 共享索引(双形态命中)")
    p.add_argument("--tree", required=True)
    p.add_argument("--db", help="默认 js-retrieval/data/index.sqlite3")
    p.add_argument("--no-embeddings", action="store_true")
    p.set_defaults(fn=cmd_index)

    p = sub.add_parser("status", help="树内各 bundle 概览")
    p.add_argument("--tree", required=True)
    p.set_defaults(fn=cmd_status)

    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
