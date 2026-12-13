"""Central configuration: paths, defaults, and environment overrides.

Directory contract (see ../CLAUDE.md for the agent-facing version):

    roots/<domain>/<app>/    index roots - one subtree per target project;
                             fetched JS lands here and is indexed in place
    sources/<domain>/        raw asset pools kept for reference, not indexed
    data/index.sqlite3       single multi-root index database
"""
from __future__ import annotations

import os
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent

DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "index.sqlite3"
DEFAULT_ROOTS_DIR = PROJECT_ROOT / "roots"
EXTRACTOR_PATH = PROJECT_ROOT / "extractor" / "ast_extract.cjs"


def db_path() -> Path:
    """Index database location (JS_RETRIEVAL_DB overrides)."""
    return Path(os.environ.get("JS_RETRIEVAL_DB", DEFAULT_DB_PATH)).expanduser()


def roots_dir() -> Path:
    """Base directory holding one subtree per indexed project (JS_RETRIEVAL_ROOTS_DIR overrides)."""
    return Path(os.environ.get("JS_RETRIEVAL_ROOTS_DIR", DEFAULT_ROOTS_DIR)).expanduser().resolve()


def extractor_path() -> Path:
    """Node AST extractor script (JS_RETRIEVAL_EXTRACTOR overrides)."""
    return Path(os.environ.get("JS_RETRIEVAL_EXTRACTOR", EXTRACTOR_PATH)).expanduser()


def project_dir(root_path: str) -> str:
    """Best-effort project_dir (relative to roots/, 如 www.example.com/app-web) for display;
    absolute fallback. server 的 index_status 与 search 的错配警告共用此单一实现, 防语义漂移。"""
    base = roots_dir()
    try:
        return str(Path(root_path).relative_to(base)).replace("\\", "/")
    except ValueError:
        return root_path
