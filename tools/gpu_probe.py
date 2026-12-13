"""Probe: can this onnxruntime build create a CUDA session using the CUDA DLLs
from JS_RETRIEVAL_DLL_DIRS? Captures ORT's native stderr (fd 2) in-process so
the real error text is readable on any console."""
from __future__ import annotations

import glob
import os
import sys
import tempfile

os.environ.setdefault("JS_RETRIEVAL_DLL_DIRS", r"E:\environment\Python312\Lib\site-packages\torch\lib")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from js_retrieval.embeddings import _prepare_dll_dirs  # noqa: E402

_prepare_dll_dirs()

import onnxruntime as ort  # noqa: E402

print("ort:", ort.__version__)
if hasattr(ort, "preload_dlls"):
    try:
        ort.preload_dlls()
        print("preload_dlls: ok")
    except Exception as exc:  # noqa: BLE001
        print("preload_dlls failed:", str(exc)[:200])
models = glob.glob(
    os.path.expanduser(r"~\.cache\fastembed\models--jinaai--jina-embeddings-v2-base-zh\snapshots\**\*.onnx"),
    recursive=True,
)
if not models:
    print("FAIL: no cached ONNX model found")
    sys.exit(2)

active: list[str] = []
exception_text = ""
with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as captured:
    saved = os.dup(2)
    os.dup2(captured.fileno(), 2)
    try:
        session = ort.InferenceSession(models[0], providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
        active = list(session.get_providers())
    except Exception as exc:  # noqa: BLE001
        exception_text = str(exc)[:400]
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        captured.seek(0)
        ort_log = captured.read()

print("active providers:", active)
if ort_log.strip():
    # ORT's native stderr on Windows comes out as wide chars; collapse the
    # spacing so the message is machine-readable.
    compact = ort_log.replace(" ", "")
    import re

    missing = re.search(r'dependson"([^"]+)"whichismissing', compact)
    if missing:
        print("MISSING DLL:", missing.group(1))
    print("ort stderr (first 700 chars):")
    print(ort_log[:700])
if exception_text:
    print("exception:", exception_text)
sys.exit(0 if "CUDAExecutionProvider" in active else 1)
