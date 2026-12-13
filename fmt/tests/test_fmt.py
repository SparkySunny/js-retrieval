"""js-format 管线电池: 全部用临时目录合成夹具, 不触碰真实目标树。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import closing
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_DIR))
sys.path.insert(0, str(TOOL_DIR.parent))

import fmt_cli  # noqa: E402

WEBPACK_FIXTURE = (
    "(self.webpackChunk=self.webpackChunk||[]).push([[4],{"
    "835:function(a,b,r){var t=r(42);b.constToken=t;},"
    "836:function(a,b,r){var s=r(835);b.exports={load:function(c){return a.get('/api/order',{params:c})}}}"
    "}]);"
)

ASTRAL_FIXTURE = (
    "(self.webpackChunk=self.webpackChunk||[]).push([[7],{"
    "900:function(a,b){b.exports={icon:'\U0001F600订单',msg:'ok\U0001F680'}}"
    "}]);"
)

# 对抗夹具: 提取器对字符串键模块会原样吐出 mid="a*/b"(探针实测) — 头注释不清洗则注释提前终止
INJECTION_FIXTURE = (
    "(self.webpackChunk=self.webpackChunk||[]).push([[9],{"
    "\"a*/b\":function(a,b,r){var t=r(42);b.exports={v:t}}"
    "}]);"
)


def ns(**kw):
    base = dict(extractor=str(fmt_cli.DEFAULT_EXTRACTOR), source=None, tree=None,
                force=True, seg_bytes=262_144, seg_overlap=4096, limit=0, model="haiku",
                workers=4, refresh=False, dry_run=False, db=None, no_embeddings=False)
    base.update(kw)
    return argparse.Namespace(**base)


class FmtTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.src_dir = self.base / "app"
        self.src_dir.mkdir()
        self.tree = self.base / "app-fmt"
        self.source = self.src_dir / "main.js"
        self.source.write_text(WEBPACK_FIXTURE, encoding="utf-8", newline="\n")

    def tearDown(self):
        self.temp.cleanup()

    def fmt(self, text=None, **kw):
        if text is not None:
            self.source.write_text(text, encoding="utf-8", newline="\n")
        args = ns(source=str(self.source), tree=str(self.tree), **kw)
        self.assertEqual(fmt_cli.cmd_format(args), 0)
        return json.loads((self.tree / "main" / "_manifest.json").read_text("utf-8"))

    def verify(self, source=None):
        args = ns(tree=str(self.tree), source=source)
        return fmt_cli.cmd_verify(args)

    def test_format_verify_roundtrip(self):
        m = self.fmt()
        self.assertEqual(m["mode"], "modules")
        self.assertEqual(len(m["units"]), 2)
        self.assertEqual([u["file"] for u in m["units"]], ["m0835.js", "m0836.js"])
        self.assertEqual(m["stats"]["bytes_modules"] + m["stats"]["bytes_gaps"], m["stats"]["bytes_total"])
        # 大 gap(运行时头)落 residue 文件; 模块间 gap(逗号+下一键 ",836:")内联进 manifest
        self.assertTrue(any(g["file"] for g in m["gaps"]))
        self.assertTrue(any(g["text"] == ",836:" for g in m["gaps"]))
        self.assertEqual(self.verify(), 0)
        body = (self.tree / "main" / "m0836.js").read_text("utf-8")
        self.assertIn('"/api/order"', body)  # prettier 双引号化: 引号属文本形态, 值级等价豁免
        self.assertTrue(body.startswith("/* @fmt "))

    def test_format_astral_offsets(self):
        # 星体字符(emoji)使 UTF-16 偏移 ≠ Python 码点下标: 切分必须仍然精确
        m = self.fmt(ASTRAL_FIXTURE)
        self.assertEqual(len(m["units"]), 1)
        self.assertIn("订单", (self.tree / "main" / "m0900.js").read_text("utf-8"))
        self.assertEqual(self.verify(), 0)

    def test_verify_detects_ast_tamper(self):
        self.fmt()
        target = self.tree / "main" / "m0836.js"
        target.write_text(target.read_text("utf-8").replace('"/api/order"', '"/api/other"'), "utf-8")
        self.assertEqual(self.verify(), 1)

    def test_verify_detects_missing_residue_and_orphan(self):
        self.fmt()
        residue = next((self.tree / "main" / "_residue").glob("r*.js"))
        residue.unlink()
        self.assertEqual(self.verify(), 1)
        self.fmt()
        (self.tree / "main" / "m9999.js").write_text("var x=1;\n", "utf-8")
        self.assertEqual(self.verify(), 1)

    def test_verify_detects_stale_source(self):
        self.fmt()
        self.source.write_text("var changed = 1;\n", encoding="utf-8")
        self.assertEqual(self.verify(), 1)

    def test_header_injection_scrubbed(self):
        # 端到端: mid 含 */ 走完整管线, 清洗后 verify 必须通过
        m = self.fmt(INJECTION_FIXTURE)
        self.assertEqual(m["mode"], "modules")
        self.assertTrue(any(u.get("module_id") == "a*/b" for u in m["units"]))
        self.assertEqual(self.verify(), 0)
        headers, _ = fmt_cli.split_headers((self.tree / "main" / "ma--b.js").read_text("utf-8"))
        self.assertEqual(fmt_cli.parse_fmt_header(headers)["mid"], "a*\\/b")  # 解码后即清洗形态 a*\/b
        # 单元级: 清洗不碰非字符串值(span/refs 整数), 唯一的 */ 是注释终点
        meta = {"src": "evil*/name.js", "mid": "a*/b", "refs": ["x*/y", 42],
                "symbol": "s*/m", "span": [1, 9], "kind": "webpack-module"}
        head = fmt_cli.fmt_header(meta)
        self.assertTrue(head.endswith("*/") and head.count("*/") == 1)
        back = fmt_cli.parse_fmt_header([head])
        self.assertEqual(back["mid"], "a*\\/b")
        self.assertEqual(back["refs"], ["x*\\/y", 42])
        self.assertEqual(back["span"], [1, 9])

    def test_refuses_tree_over_source(self):
        # --tree 指到源文件所在目录/其祖先 = 往原始证据树里写, 必须拒绝
        with self.assertRaises(SystemExit):
            fmt_cli.cmd_format(ns(source=str(self.source), tree=str(self.src_dir)))
        with self.assertRaises(SystemExit):
            fmt_cli.cmd_format(ns(source=str(self.source), tree=str(self.base)))

    def test_refuses_unmanaged_dir(self):
        # 无 _manifest.json 的非空目录不是本工具产物: --force 也不许删
        (self.tree / "main").mkdir(parents=True)
        (self.tree / "main" / "keep.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(SystemExit):
            fmt_cli.cmd_format(ns(source=str(self.source), tree=str(self.tree)))

    def test_plain_top_level_file(self):
        m = self.fmt("function calc(a) { return a * 2; }\nvar LIMIT = 10;\n// note\n")
        self.assertGreaterEqual(len(m["units"]), 2)
        self.assertEqual(self.verify(), 0)

    def test_segment_fallback_on_unparseable(self):
        m = self.fmt("???{{{ not javascript at all")
        self.assertEqual(m["mode"], "segments")
        self.assertEqual(self.verify(), 0)

    def test_annotate_injection_and_reverify(self):
        self.fmt()
        canned = "summary: 订单加载模块\nexports: 无\napis: /api/order\nnotes: 无"
        fmt_cli.call_api = lambda prompt, model, max_tokens=0: canned
        env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "unit-test"}
        with unittest.mock.patch.dict(os.environ, env):
            args = ns(tree=str(self.tree))
            self.assertEqual(fmt_cli.cmd_annotate(args), 0)
        f = self.tree / "main" / "m0835.js"
        text = f.read_text("utf-8")
        self.assertIn("/* @annot", text)
        self.assertIn("订单加载模块", text)
        # 标注是注释: 剥掉后 AST 等价必须依然成立
        self.assertEqual(self.verify(), 0)
        m = json.loads((self.tree / "main" / "_manifest.json").read_text("utf-8"))
        self.assertEqual([u["annot"]["status"] for u in m["units"]], ["ok", "ok"])
        # 二次标注(refresh)替换旧标注, 代码体不动
        fmt_cli.call_api = lambda prompt, model, max_tokens=0: "summary: 二次标注\nexports: 无\napis: 无\nnotes: 无"
        with unittest.mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "unit-test"}):
            self.assertEqual(fmt_cli.cmd_annotate(ns(tree=str(self.tree), refresh=True)), 0)
        text2 = f.read_text("utf-8")
        self.assertIn("二次标注", text2)
        self.assertNotIn("订单加载模块", text2)
        self.assertEqual(self.verify(), 0)

    def test_annotate_retries_transient_failures(self):
        self.fmt()
        canned = "summary: 重试后成功\nexports: 无\napis: 无\nnotes: 无"
        seen = []

        def flaky(prompt, model, max_tokens=0):
            seen.append(max_tokens)
            if len(seen) == 1:
                raise RuntimeError("响应无文本块(stop_reason=max_tokens): …")
            return canned

        fmt_cli.call_api = flaky
        with unittest.mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "unit-test"}):
            self.assertEqual(fmt_cli.cmd_annotate(ns(tree=str(self.tree))), 0)
        # 首试 1x, 重试翻倍 2x
        self.assertEqual(seen[0], fmt_cli.ANNOT_MAX_TOKENS)
        self.assertEqual(seen[1], fmt_cli.ANNOT_MAX_TOKENS * 2)
        m = json.loads((self.tree / "main" / "_manifest.json").read_text("utf-8"))
        self.assertEqual([u["annot"]["status"] for u in m["units"]], ["ok", "ok"])
        self.assertIn("重试后成功", (self.tree / "main" / "m0835.js").read_text("utf-8"))

    def test_worker_equiv_edge_cases(self):
        worker = fmt_cli.Worker()
        try:
            same = worker.call("equiv", a="x=1;y=2", b="x = 1;\ny = 2;")
            self.assertTrue(same["ok"] and same["equal"])
            wrapped = worker.call(
                "equiv",
                a="function(e){e.exports={a:1}}",
                b="(function (e) {\n  e.exports = { a: 1 };\n});")
            self.assertTrue(wrapped["ok"] and wrapped["equal"])
            bad = worker.call("equiv", a="var x=1;", b="var x=2;")
            self.assertTrue(bad["ok"] and not bad["equal"])
            # 压缩器右结合链 vs prettier 扁平链: &&/||/位运算展平后必须等价(真实 bundle 曾 9 单元误落 verbatim)
            chain = worker.call(
                "equiv",
                a='function(t){return "function"==typeof t&&("function"==typeof Symbol&&("symbol"==typeof t("foo")&&true))}',
                b='(function (t) {\n  return (\n    "function" == typeof t &&\n    "function" == typeof Symbol &&\n    "symbol" == typeof t("foo") &&\n    true\n  );\n});')
            self.assertTrue(chain["ok"] and chain["equal"], chain)
            # + 链不展平: 浮点/拼接有语义风险, 必须维持严格比较
            plus = worker.call("equiv", a="function(a){return a+(b+(c+d))}", b="function (a) {\n  return a + b + c + d;\n}")
            self.assertTrue(plus["ok"] and not plus["equal"], plus)
        finally:
            worker.close()

    def test_u16_slice_and_complement(self):
        u16 = fmt_cli.U16Text("a😀b")
        self.assertEqual(u16.length, 4)  # 😀 占 2 个 UTF-16 单元
        self.assertEqual(u16.slice(0, 3), "a😀")
        self.assertEqual(u16.slice(3, 4), "b")
        self.assertEqual(fmt_cli.complement([(3, 4)], 4), [(0, 3)])


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.tree = self.base / "app-fmt"
        src = self.base / "app"
        src.mkdir()
        source = src / "main.js"
        source.write_text(WEBPACK_FIXTURE, encoding="utf-8", newline="\n")
        self.assertEqual(
            fmt_cli.cmd_format(ns(source=str(source), tree=str(self.tree))), 0)

    def tearDown(self):
        self.temp.cleanup()

    def test_index_and_dual_form_hits(self):
        try:
            from js_retrieval.database import connect
            from js_retrieval.search import grep_source, search_modules
        except ImportError:
            self.skipTest("js_retrieval 不可导入 — 用 js-retrieval 的 venv 跑本套件")
        db = self.base / "index.sqlite3"
        report = None
        from js_retrieval.indexer import index_root
        report = index_root(self.tree, db, with_embeddings=False)
        self.assertGreaterEqual(report["files_seen"], 2)
        with closing(connect(db)) as conn:
            hit = grep_source(conn, "/api/order")
            self.assertGreaterEqual(hit["count"], 1)
            self.assertTrue(all(r["path"].startswith("main/") for r in hit["matches"]))
            sym = search_modules(conn, "constToken", vector=False)
            self.assertGreaterEqual(sym["count"], 1)


if __name__ == "__main__":
    unittest.main()
