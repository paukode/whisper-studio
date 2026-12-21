"""server.local.runtime.model_max_ctx: the context slider's ceiling, read from
the model's own weights so it follows the model instead of a fixed cap. GGUF
takes it from the header's context_length, MLX from config.json's
max_position_embeddings."""

from __future__ import annotations

import json
import os

from server.local import runtime
from tests.gguf_headers import header, write_gguf


def test_gguf_max_ctx_reads_the_header_context_length(tmp_path):
    path = write_gguf(tmp_path / "m.gguf", header(arch="gemma", context_length=131072))
    assert runtime._gguf_max_ctx(path) == 131072


def test_gguf_max_ctx_is_none_for_an_unreadable_file(tmp_path):
    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"not a gguf header")
    assert runtime._gguf_max_ctx(str(bad)) is None


def test_mlx_max_ctx_reads_top_level_then_nested_text_config(tmp_path):
    top = tmp_path / "top.json"
    top.write_text(json.dumps({"max_position_embeddings": 262144}))
    assert runtime._mlx_max_ctx(str(top)) == 262144

    nested = tmp_path / "nested.json"
    nested.write_text(json.dumps({"text_config": {"max_position_embeddings": 40960}}))
    assert runtime._mlx_max_ctx(str(nested)) == 40960


def test_mlx_max_ctx_is_none_when_absent_or_unreadable(tmp_path):
    empty = tmp_path / "e.json"
    empty.write_text(json.dumps({"hidden_size": 4096}))
    assert runtime._mlx_max_ctx(str(empty)) is None
    assert runtime._mlx_max_ctx(str(tmp_path / "missing.json")) is None


def test_model_max_ctx_is_none_when_not_downloaded(monkeypatch):
    monkeypatch.setattr(runtime, "is_downloaded", lambda k: False)
    assert runtime.model_max_ctx("anything") is None


def test_model_max_ctx_reads_a_gguf_and_caches_by_mtime(tmp_path, monkeypatch):
    path = write_gguf(tmp_path / "w.gguf", header(arch="qwen3", context_length=262144))
    calls = {"n": 0}
    real = runtime._gguf_max_ctx

    def counting(p):
        calls["n"] += 1
        return real(p)

    monkeypatch.setattr(runtime, "is_downloaded", lambda k: True)
    monkeypatch.setattr(runtime, "is_mlx_model", lambda k: False)
    monkeypatch.setattr(runtime, "gguf_path", lambda k: path)
    monkeypatch.setattr(runtime, "_gguf_max_ctx", counting)
    runtime._MAX_CTX_CACHE.pop("k", None)
    try:
        assert runtime.model_max_ctx("k") == 262144
        assert runtime.model_max_ctx("k") == 262144  # served from cache
        assert calls["n"] == 1
    finally:
        runtime._MAX_CTX_CACHE.pop("k", None)


def test_model_max_ctx_reads_an_mlx_config(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(json.dumps({"max_position_embeddings": 32768}))
    monkeypatch.setattr(runtime, "is_downloaded", lambda k: True)
    monkeypatch.setattr(runtime, "is_mlx_model", lambda k: True)
    monkeypatch.setattr(runtime, "mlx_dir", lambda k: str(tmp_path))
    runtime._MAX_CTX_CACHE.pop("mlx", None)
    try:
        assert runtime.model_max_ctx("mlx") == 32768
    finally:
        runtime._MAX_CTX_CACHE.pop("mlx", None)
