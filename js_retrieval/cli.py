"""Command line interface.

    js-retrieval index   --root www.example.com/app-web     incremental ingest
    js-retrieval search  "优惠券" --root-path <abs>             one-off hybrid query
    js-retrieval status                                     index health summary
    js-retrieval relocate-root --from <old> --to <new>        after moving files on disk

``--root`` accepts an absolute path or anything relative to the managed
roots/ directory (see ../CLAUDE.md for the directory contract).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import config
from .database import connect, relocate_root
from .embeddings import DEFAULT_MODEL, LocalEmbedder
from .indexer import index_root
from .search import search_modules


def _resolve_root(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = config.roots_dir() / path
    return path.resolve()


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="js-retrieval",
        description="AST-backed hybrid search index for JS/TS bundles",
    )
    parser.add_argument("--db", default=str(config.db_path()))
    sub = parser.add_subparsers(dest="command", required=True)

    index = sub.add_parser("index", help="incrementally index one source root")
    index.add_argument("--root", required=True, help="absolute path, or relative to roots/")
    index.add_argument("--no-embeddings", action="store_true", help="skip local model download and vector indexing")
    index.add_argument("--include-node-modules", action="store_true")
    index.add_argument("--force", action="store_true", help="reparse every source file")

    query = sub.add_parser("search", help="run a local hybrid query")
    query.add_argument("query")
    query.add_argument("--symbol")
    query.add_argument("--module-id")
    query.add_argument("--path-prefix")
    query.add_argument("--root-path")
    query.add_argument("--limit", type=int, default=10)
    query.add_argument("--no-vector", action="store_true")

    sub.add_parser("status", help="show index counts and parse errors")

    relocate = sub.add_parser(
        "relocate-root", help="rewrite an indexed root's stored paths after moving its files on disk"
    )
    relocate.add_argument("--from", dest="source", required=True, help="old absolute root path recorded in the index")
    relocate.add_argument("--to", dest="target", required=True, help="new absolute root path on disk")

    args = parser.parse_args()
    db = Path(args.db).expanduser()

    if args.command == "index":
        result = index_root(_resolve_root(args.root), db, with_embeddings=not args.no_embeddings,
                            include_node_modules=args.include_node_modules, force=args.force)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["total_parse_errors"] == 0 else 2

    if args.command == "relocate-root":
        conn = connect(db)
        try:
            # Stored root paths use the OS-native separator; Path.resolve()
            # normalizes the caller's input to the same form.
            result = relocate_root(conn, str(Path(args.source).expanduser().resolve()),
                                   str(Path(args.target).expanduser().resolve()))
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            conn.close()
        return 0

    conn = connect(db)
    try:
        if args.command == "status":
            data = {
                "database": str(db.resolve()),
                "files": conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                "chunks": conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
                "embedded_chunks": conn.execute("SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL").fetchone()[0],
                "parse_errors": [dict(row) for row in conn.execute("SELECT rel_path, parse_error FROM files WHERE parse_error<>'' ORDER BY rel_path")],
                "roots": [dict(row) for row in conn.execute("SELECT * FROM roots ORDER BY root_path")],
            }
        else:
            embedder = None
            if not args.no_vector:
                model_name = os.environ.get("JS_RETRIEVAL_MODEL", DEFAULT_MODEL)
                if conn.execute("SELECT 1 FROM chunks WHERE embedding_model=? LIMIT 1", (model_name,)).fetchone():
                    embedder = LocalEmbedder()
            data = search_modules(conn, args.query, symbol=args.symbol, module_id=args.module_id,
                                  path_prefix=args.path_prefix, root_path=args.root_path, limit=args.limit,
                                  embedder=embedder, vector=not args.no_vector)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
