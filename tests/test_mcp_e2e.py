from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from js_retrieval.indexer import index_root

PROJECT = Path(__file__).resolve().parents[1]


class McpE2ETests(unittest.TestCase):
    def test_index_root_and_status_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            roots = Path(temp) / "roots"
            project = roots / "example.com" / "webapp"
            project.mkdir(parents=True)
            db = Path(temp) / "index.sqlite3"
            (project / "bundle.js").write_text(
                "(self.webpackChunk=self.webpackChunk||[]).push([[0],"
                "{12:function(a,b){b.loadUser=()=>fetch('/api/user',{params:{id:1}})}}]);",
                encoding="utf-8",
            )

            async def scenario():
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "js_retrieval.server"],
                    env={**os.environ, "PYTHONPATH": str(PROJECT), "JS_RETRIEVAL_DB": str(db),
                         "JS_RETRIEVAL_ROOTS_DIR": str(roots), "JS_RETRIEVAL_VECTOR": "0"},
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()

                        escape = await session.call_tool("index_root", {"project_dir": "../../elsewhere"})
                        escape_data = json.loads(escape.content[0].text)
                        self.assertIn("error", escape_data)

                        missing = await session.call_tool("index_root", {"project_dir": "example.com/absent"})
                        missing_data = json.loads(missing.content[0].text)
                        self.assertIn("error", missing_data)

                        indexed = await session.call_tool("index_root", {"project_dir": "example.com/webapp"})
                        indexed_data = json.loads(indexed.content[0].text)
                        self.assertEqual(indexed_data["files_changed"], 1)
                        self.assertEqual(indexed_data["parse_errors"], 0)

                        status = await session.call_tool("index_status", {})
                        status_data = json.loads(status.content[0].text)
                        self.assertEqual(status_data["projects"][0]["project_dir"], "example.com/webapp")
                        self.assertEqual(status_data["projects"][0]["files"], 1)
                        self.assertEqual(status_data["totals"]["files"], 1)

                        search = await session.call_tool("search_modules", {"query": "12", "module_id": "12"})
                        search_data = json.loads(search.content[0].text)
                        self.assertEqual(search_data["results"][0]["path"], "bundle.js")

            asyncio.run(scenario())

    def test_tools_search_fetch_and_refs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "scripts"
            root.mkdir()
            db = Path(temp) / "index.sqlite3"
            (root / "25bca24.js").write_text(
                "(self.webpackChunk=self.webpackChunk||[]).push([[0],{835:function(a,b,n){b.constToken=function(){return 'ok'}}}]);",
                encoding="utf-8",
            )
            (root / "48afed1.js").write_text(
                "(self.webpackChunk=self.webpackChunk||[]).push([[1],{167:function(e,t,r){var x=r(835);t.value=x.constToken()}}]);",
                encoding="utf-8",
            )
            (root / "orders.js").write_text("const loadOrders=()=>axios.get('/accounts',{params:{page:1}});", encoding="utf-8")
            index_root(root, db, with_embeddings=False)

            async def scenario():
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "js_retrieval.server"],
                    env={**os.environ, "PYTHONPATH": str(PROJECT), "JS_RETRIEVAL_DB": str(db), "JS_RETRIEVAL_VECTOR": "0"},
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        names = {tool.name for tool in tools.tools}
                        self.assertTrue({"search_modules", "get_module", "refs", "grep_source", "normalize_api_request",
                                         "resolve_api", "get_api", "index_root", "index_status"}.issubset(names))

                        search = await session.call_tool("search_modules", {"query": "835", "module_id": "835", "limit": 3})
                        search_data = json.loads(search.content[0].text)
                        self.assertEqual(search_data["results"][0]["path"], "25bca24.js")

                        module = await session.call_tool("get_module", {"path": "25bca24.js", "module_id": "835"})
                        module_data = json.loads(module.content[0].text)
                        self.assertTrue(module_data["found"])
                        self.assertIn("function", module_data["code"])

                        refs = await session.call_tool("refs", {"module_id": "835", "path": "25bca24.js"})
                        refs_data = json.loads(refs.content[0].text)
                        self.assertTrue(any(row["module_id"] == "167" and row["path"] == "48afed1.js"
                                            for row in refs_data["referenced_by"]))

                        grep = await session.call_tool("grep_source", {"query": "constToken", "path_prefix": "25bca24.js"})
                        grep_data = json.loads(grep.content[0].text)
                        self.assertEqual(grep_data["matches"][0]["module_id"], "835")
                        request_json = json.dumps({"query": "获取账户列表", "http_method": "GET", "route": "/accounts"}, ensure_ascii=False)
                        normalized = await session.call_tool("normalize_api_request", {"request_json": request_json})
                        normalized_data = json.loads(normalized.content[0].text)
                        self.assertTrue(normalized_data["ok"])
                        resolved = await session.call_tool("resolve_api", {"request_json": request_json})
                        resolved_data = json.loads(resolved.content[0].text)
                        self.assertIn("results", resolved_data, json.dumps(resolved_data, ensure_ascii=False))
                        self.assertEqual(resolved_data["results"][0]["path"], "/accounts")
                        self.assertEqual(resolved_data["retrieval"]["vector_prefilter"], "no_vectors_for_model")
                        detail = await session.call_tool("get_api", {"api_id": resolved_data["results"][0]["api_id"]})
                        detail_data = json.loads(detail.content[0].text)
                        self.assertIn("axios.get", detail_data["evidence"])

                        freeform = await session.call_tool("resolve_api", {"request_json": "GET /accounts"})
                        freeform_data = json.loads(freeform.content[0].text)
                        self.assertEqual(freeform_data["results"][0]["path"], "/accounts")
                        mismatch = await session.call_tool("resolve_api", {"request_json": "POST /accounts"})
                        mismatch_data = json.loads(mismatch.content[0].text)
                        self.assertEqual(mismatch_data["count"], 0)

            asyncio.run(scenario())



if __name__ == "__main__":
    unittest.main()
