"""Smoke test: LocalEmbedder on GPU (CUDAExecutionProvider) with CUDA DLLs
pulled from an existing torch cu121 install via JS_RETRIEVAL_DLL_DIRS."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from js_retrieval.embeddings import LocalEmbedder  # noqa: E402

embedder = LocalEmbedder()
print("providers_used:", embedder.providers_used)

t0 = time.perf_counter()
vectors = embedder.embed(["设备指纹 token 生成", "hello world", "/api/v1/orders POST"])
elapsed = time.perf_counter() - t0
print(f"shape: {vectors.shape}, dtype: {vectors.dtype}, elapsed: {elapsed:.2f}s")

cuda = any("CUDA" in p for p in embedder.providers_used)
print("GPU:", "YES - CUDAExecutionProvider active" if cuda else "NO - fell back to CPU")
sys.exit(0 if cuda else 1)
