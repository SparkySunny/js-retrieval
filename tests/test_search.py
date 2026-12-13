from __future__ import annotations
from contextlib import closing

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from js_retrieval.database import connect
from js_retrieval.indexer import index_root
from js_retrieval.search import get_module, grep_source, module_refs, search_modules


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = self.base / "scripts"
        self.root.mkdir()
        self.db = self.base / "index.sqlite3"
        (self.root / "app.js").write_text(
            "/*! token helper */\nconst tokenHelper = (input) => { return input + 'token'; };\n"
            "(self.webpackChunk=self.webpackChunk||[]).push([[4],{835:function(a,b,r){var t=r(42);b.constToken=t}}]);\n",
            encoding="utf-8",
        )
        (self.root / "service.ts").write_text(
            "export function sessionKey(user: string): string { return user + '会话'; }\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_ast_index_exact_fts_and_references(self):
        report = index_root(self.root, self.db, with_embeddings=False)
        self.assertEqual(report["files_seen"], 2)
        self.assertEqual(report["parse_errors"], 0)
        with closing(connect(self.db)) as conn:
            exact = search_modules(conn, "sessionKey", vector=False)
            self.assertGreaterEqual(exact["count"], 1, json.dumps({
                "report": report,
                "chunks": [dict(row) for row in conn.execute("SELECT rel_path, kind, symbol, module_id FROM chunks")],
                "result": exact,
            }, ensure_ascii=False))
            self.assertIn("exact", exact["results"][0]["matched_by"])
            module = get_module(conn, path="app.js", module_id="835")
            self.assertTrue(module["found"])
            self.assertEqual(module["refs"], ["42"])
            refs = module_refs(conn, "835")
            self.assertTrue(refs["found"])

    def test_top_level_expression_statements_are_chunked(self):
        # 顶层非声明语句(IIFE/表达式)是页面脚本主体: 不发 chunk 即 grep 盲区
        # (压测发现某压缩源文件 82% 字节不可见, grep 中文整文件假阴性)
        (self.root / "page.js").write_text(
            "$(function () { var grid = { label: '课程表', name: 'kcb' }; init(grid); });\n",
            encoding="utf-8",
        )
        report = index_root(self.root, self.db, with_embeddings=False)
        self.assertEqual(report["parse_errors"], 0)
        with closing(connect(self.db)) as conn:
            kinds = [row["kind"] for row in conn.execute(
                "SELECT kind FROM chunks WHERE rel_path='page.js'")]
            self.assertIn("statement", kinds)
            result = grep_source(conn, "课程", path_prefix="page.js")
            self.assertEqual(result["total_matches"], 1)

    def test_incremental_hash_and_removed_file(self):
        first = index_root(self.root, self.db, with_embeddings=False)
        second = index_root(self.root, self.db, with_embeddings=False)
        self.assertEqual(first["files_changed"], 2)
        self.assertEqual(second["files_changed"], 0)
        self.assertEqual(second["files_skipped"], 2)

        (self.root / "service.ts").write_text("export const accountId = 9;\n", encoding="utf-8")
        (self.root / "app.js").unlink()
        third = index_root(self.root, self.db, with_embeddings=False)
        self.assertEqual(third["files_changed"], 1)
        self.assertEqual(third["files_removed"], 1)
        with closing(connect(self.db)) as conn:
            result = search_modules(conn, "tokenHelper", vector=False)
            self.assertEqual(result["count"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)

    def test_rrf_combines_exact_and_vector(self):
        index_root(self.root, self.db, with_embeddings=False)
        class FakeEmbedder:
            model_name = "test-model"
            def embed(self, texts):
                return np.asarray([[1.0, 0.0] for _ in texts], dtype=np.float32)

        with closing(connect(self.db)) as conn:
            row = conn.execute("SELECT id FROM chunks ORDER BY id LIMIT 1").fetchone()
            conn.execute("UPDATE chunks SET embedding=?, embedding_dims=2, embedding_model=? WHERE id=?",
                         (np.asarray([1.0, 0.0], dtype="<f4").tobytes(), "test-model", row["id"]))
            result = search_modules(conn, "tokenHelper", embedder=FakeEmbedder())
            self.assertEqual(result["vector"], "active")
            self.assertIn("vector", result["results"][0]["matched_by"])

    def test_followup_hint_on_cross_root_pure_intent_query(self):
        # 观察项: 纯意图查询不限项目 → top 跨项目时提示带 root_path 重查; 标识符查询与限项目查询不提示
        # (查询词用符号词而非整句中文: CJK 的 FTS bigram 召回在索引侧无展开, 整句命中不可依赖 — 已报告为待修缺陷)
        for name in ("alpha", "beta"):
            (self.base / name).mkdir()
        (self.base / "alpha" / "order.js").write_text(
            "// 订单列表加载\nexport function loadOrderList() { return '订单'; }\n"
            "export const sharedHook = 1;\n", encoding="utf-8")
        (self.base / "beta" / "cart.js").write_text(
            "// 购物车结算\nexport function settleCart() { return '购物车'; }\n"
            "export const sharedHook = 2;\n", encoding="utf-8")
        index_root(self.base / "alpha", self.db, with_embeddings=False)
        index_root(self.base / "beta", self.db, with_embeddings=False)
        with closing(connect(self.db)) as conn:
            natural = search_modules(conn, "loadOrderList settleCart", vector=False)
            self.assertIn("followup", natural, json.dumps(natural, ensure_ascii=False))
            self.assertTrue(natural["followup"]["needs_root_path"])
            self.assertEqual(len(natural["followup"]["roots_in_top"]), 2)
            scoped = search_modules(conn, "loadOrderList settleCart",
                                    root_path=str((self.base / "alpha").resolve()), vector=False)
            self.assertNotIn("followup", scoped)
            ident = search_modules(conn, "sharedHook", vector=False)
            self.assertEqual(ident["count"], 2)
            self.assertNotIn("followup", ident)


if __name__ == "__main__":
    unittest.main()
