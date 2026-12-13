"""Debug helper: drive js_retrieval.server over stdio exactly like the e2e
test and print raw index_root / index_status responses."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402


async def main() -> None:
    temp = tempfile.mkdtemp()
    roots = Path(temp) / "roots"
    project = roots / "example.com" / "webapp"
    project.mkdir(parents=True)
    (project / "bundle.js").write_text(
        "(self.webpackChunk=self.webpackChunk||[]).push([[0],"
        "{12:function(a,b){b.loadUser=()=>fetch('/api/user',{params:{id:1}})}}]);",
        encoding="utf-8",
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "js_retrieval.server"],
        env={**os.environ, "PYTHONPATH": str(PROJECT), "JS_RETRIEVAL_DB": str(Path(temp) / "index.sqlite3"),
             "JS_RETRIEVAL_ROOTS_DIR": str(roots), "JS_RETRIEVAL_VECTOR": "0"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            for name, arguments in (
                ("index_root", {"project_dir": "../../elsewhere"}),
                ("index_root", {"project_dir": "example.com/absent"}),
                ("index_root", {"project_dir": "example.com/webapp"}),
                ("index_status", {}),
            ):
                result = await session.call_tool(name, arguments)
                print(f"=== {name} ===")
                print(result.content[0].text[:600])


asyncio.run(main())
