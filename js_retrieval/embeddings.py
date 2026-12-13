from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

import numpy as np


DEFAULT_MODEL = "jinaai/jina-embeddings-v2-base-zh"
MAX_EMBED_CHARS = 24000
DEFAULT_PROVIDERS = "CUDAExecutionProvider,CPUExecutionProvider"


def _prepare_dll_dirs() -> None:
    """Register extra DLL directories before onnxruntime loads.

    JS_RETRIEVAL_DLL_DIRS is an os.pathsep-separated list of directories holding
    the CUDA 12 / cuDNN 9 runtime DLLs (cudart64_12.dll, cublas64_12.dll,
    cudnn64_9.dll, ...), e.g. a torch cu121 install's lib folder. No-op when
    the variable is unset, so CPU-only setups keep working unchanged.
    """
    raw = os.environ.get("JS_RETRIEVAL_DLL_DIRS", "")
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        path = Path(item)
        if path.is_dir():
            os.add_dll_directory(str(path))
            os.environ["PATH"] = str(path) + os.pathsep + os.environ.get("PATH", "")


def _resolve_providers() -> list[str]:
    """Resolve JS_RETRIEVAL_PROVIDERS against the onnxruntime build in use."""
    import onnxruntime

    raw = os.environ.get("JS_RETRIEVAL_PROVIDERS", DEFAULT_PROVIDERS)
    requested = [item.strip() for item in raw.split(",") if item.strip()]
    available = set(onnxruntime.get_available_providers())
    resolved = [item for item in requested if item in available]
    return resolved or ["CPUExecutionProvider"]


class LocalEmbedder:
    def __init__(self, model_name: str | None = None) -> None:
        self.batch_size = max(1, int(os.environ.get("JS_RETRIEVAL_EMBED_BATCH_SIZE", "8")))
        self.model_name = model_name or os.environ.get("JS_RETRIEVAL_MODEL", DEFAULT_MODEL)
        _prepare_dll_dirs()
        # Official onnxruntime-gpu path: load the CUDA/cuDNN DLLs shipped by
        # the nvidia-* pip wheels (pulled in by onnxruntime-gpu[cuda,cudnn]).
        # Harmless no-op when the GPU package or its extras are absent.
        try:
            import onnxruntime as _ort

            if hasattr(_ort, "preload_dlls"):
                _ort.preload_dlls()
        except Exception:
            pass
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise RuntimeError("fastembed is missing; install requirements.txt or pass --no-embeddings") from exc
        cache_dir = os.environ.get("FASTEMBED_CACHE_PATH", str(Path.home() / ".cache" / "fastembed"))
        threads = max(1, int(os.environ.get("JS_RETRIEVAL_THREADS", "1")))
        providers = _resolve_providers()
        options = {
            "model_name": self.model_name,
            "cache_dir": cache_dir,
            "threads": threads,
            "providers": providers,
            "enable_cpu_mem_arena": False,
        }
        try:
            self._model = TextEmbedding(**options)
        except Exception:
            if providers == ["CPUExecutionProvider"]:
                raise
            # GPU provider failed to initialise (missing DLLs, no device, ...):
            # fall back to CPU so long-running MCP queries never break.
            self._model = TextEmbedding(**{**options, "providers": ["CPUExecutionProvider"]})
        # fastembed: TextEmbedding.model -> OnnxModel wrapper, .model -> ORT session.
        # Report the session's ACTIVE providers; None when the layout differs
        # (don't guess - the smoke test verifies with an InferenceSession spy).
        session = getattr(getattr(self._model, "model", None), "model", None)
        if session is not None and hasattr(session, "get_providers"):
            self.providers_used = list(session.get_providers())
        else:
            self.providers_used = None

    def embed(self, texts: Iterable[str]) -> np.ndarray:
        values = list(self._model.embed(list(texts), batch_size=self.batch_size))
        if not values:
            return np.empty((0, 0), dtype=np.float32)
        return np.asarray(values, dtype=np.float32)


def pack_vector(vector: np.ndarray) -> tuple[bytes, int]:
    normalized = np.asarray(vector, dtype="<f4").reshape(-1)
    return normalized.tobytes(), int(normalized.size)


def unpack_vector(blob: bytes, dims: int) -> np.ndarray:
    if len(blob) != dims * 4:
        raise ValueError(f"embedding size mismatch: expected {dims * 4} bytes, got {len(blob)}")
    return np.frombuffer(blob, dtype="<f4")


def cosine(query: np.ndarray, candidates: np.ndarray) -> np.ndarray:
    query = np.asarray(query, dtype=np.float32).reshape(1, -1)
    candidates = np.asarray(candidates, dtype=np.float32)
    query_norm = np.linalg.norm(query, axis=1, keepdims=True)
    candidate_norms = np.linalg.norm(candidates, axis=1, keepdims=True)
    denom = np.maximum(candidate_norms * query_norm, 1e-12)
    return (candidates @ query.T / denom).reshape(-1)

