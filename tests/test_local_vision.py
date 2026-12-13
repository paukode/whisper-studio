"""On-device vision: a model that sees images gets the pictures as Claude
does, a text-only model gets none (server/local/vision.py,
server/chat/engine/local.py, the projector download and start)."""

import os

import pytest

from server.chat.engine import local as L
from server.chat.engine.local import LocalAdapter
from server.local import llama_server as LS
from server.local import runtime, vision
from server.model_browser import compat, install

IMAGE = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}
DATA_URL = "data:image/png;base64,AAA"


def _adapter(monkeypatch, sees: bool) -> LocalAdapter:
    monkeypatch.setattr(vision, "local_sees_images", lambda key: sees)
    monkeypatch.setattr(vision, "request_picture_cap", lambda key: 50)
    return LocalAdapter(
        model_key="k",
        base_url="http://x",
        system_prompt="",
        thinking_level=None,
        tools_enabled=True,
    )


def _attached_turn():
    return [{"role": "user", "content": [IMAGE, {"type": "text", "text": "[Image: a.png]\n\nq"}]}]


def _tool_turn():
    return [
        {"role": "user", "content": "take a screenshot"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "Screenshot", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [IMAGE, {"type": "text", "text": "the page"}],
                }
            ],
        },
    ]


def test_vision_model_gets_the_attached_picture_as_an_image_url(monkeypatch):
    wire = _adapter(monkeypatch, True).to_openai_messages(_attached_turn())
    assert wire == [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": DATA_URL}},
                {"type": "text", "text": "[Image: a.png]\n\nq"},
            ],
        }
    ]


def test_text_only_model_gets_no_picture(monkeypatch):
    wire = _adapter(monkeypatch, False).to_openai_messages(_attached_turn())
    assert wire == [{"role": "user", "content": "[Image: a.png]\n\nq"}]


def test_vision_model_gets_a_tool_picture_after_the_tool_message(monkeypatch):
    wire = _adapter(monkeypatch, True).to_openai_messages(_tool_turn())
    tool, after = wire[2], wire[3]
    assert tool["role"] == "tool"
    assert tool["content"] == f"{L.PICTURE_FOLLOWS}\nthe page"
    assert after["role"] == "user"
    assert {"type": "image_url", "image_url": {"url": DATA_URL}} in after["content"]


def test_text_only_model_reads_a_note_for_a_tool_picture(monkeypatch):
    from server.local.server_stream import IMAGE_NOT_SHOWN

    wire = _adapter(monkeypatch, False).to_openai_messages(_tool_turn())
    assert wire[2]["content"] == f"{IMAGE_NOT_SHOWN}\nthe page"
    assert len(wire) == 3


def test_neighbouring_user_turns_with_pictures_merge(monkeypatch):
    # Strict templates reject two user turns in a row; a picture turn merges too.
    turns = [{"role": "user", "content": "lead"}, *_attached_turn()]
    wire = _adapter(monkeypatch, True).to_openai_messages(turns)
    assert len(wire) == 1
    assert wire[0]["content"][0] == {"type": "text", "text": "lead"}
    assert wire[0]["content"][1]["type"] == "image_url"


def test_pictures_over_the_cap_become_notes_oldest_first(monkeypatch):
    adapter = _adapter(monkeypatch, True)
    monkeypatch.setattr(vision, "request_picture_cap", lambda key: 2)
    turns = []
    for i in range(3):
        image = {**IMAGE, "source": {**IMAGE["source"], "data": f"P{i}"}}
        turns += [
            {"role": "user", "content": [image, {"type": "text", "text": f"q{i}"}]},
            {"role": "assistant", "content": f"a{i}"},
        ]
    wire = adapter.to_openai_messages(turns)
    parts = [p for m in wire if isinstance(m["content"], list) for p in m["content"]]
    urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
    assert urls == ["data:image/png;base64,P1", "data:image/png;base64,P2"]
    assert {"type": "text", "text": L.PICTURE_OVER_LIMIT} in parts


def test_local_caps_are_half_the_cloud_caps(monkeypatch):
    monkeypatch.setattr(runtime, "is_local_model", lambda key: key == "local_x")
    assert vision.request_picture_cap("cloud") == 100
    assert vision.request_picture_cap("local_x") == 50
    assert vision.video_frame_cap("local_x") == 10


def test_tool_picture_limit_is_halved_for_a_local_model(monkeypatch):
    from server.chat import compaction

    monkeypatch.setattr(runtime, "is_local_model", lambda key: key == "local_x")
    msgs = [
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": [IMAGE]}],
        }
        for i in range(40)
    ]
    assert compaction.limit_tool_pictures(msgs, "cloud") is msgs
    out = compaction.limit_tool_pictures(msgs, "local_x")
    kept = sum(1 for m in out if m["content"][0]["content"][0].get("type") == "image")
    assert kept == compaction.KEEP_TOOL_PICTURES // 2


# ── The capability signal ─────────────────────────────────────────────────────


def _models(monkeypatch, tmp_path, entry):
    monkeypatch.setattr(runtime, "MODELS_DIR", str(tmp_path))
    monkeypatch.setattr(runtime, "LOCAL_MODELS", {"k": entry})
    monkeypatch.setattr(runtime, "is_local_model", lambda key: key == "k")
    monkeypatch.setattr(LS, "resident_vision", lambda: None)


def _projector(tmp_path):
    os.makedirs(tmp_path / "d", exist_ok=True)
    (tmp_path / "d" / "mmproj-F16.gguf").write_bytes(b"x")


def test_cloud_models_see_images():
    assert vision.model_sees_images("claude-sonnet") is True


def test_projector_on_disk_makes_a_vision_model(monkeypatch, tmp_path):
    _models(monkeypatch, tmp_path, {"dir": "d", "filename": "m.gguf", "mmproj": "mmproj-F16.gguf"})
    assert vision.model_sees_images("k") is False  # named, not on disk yet
    _projector(tmp_path)
    assert vision.model_sees_images("k") is True
    assert vision.projector_to_load("k") == str(tmp_path / "d" / "mmproj-F16.gguf")


def test_config_flag_turns_vision_off(monkeypatch, tmp_path):
    _models(
        monkeypatch,
        tmp_path,
        {"dir": "d", "filename": "m.gguf", "mmproj": "mmproj-F16.gguf", "vision": False},
    )
    _projector(tmp_path)
    assert vision.projector_to_load("k") is None
    assert vision.model_sees_images("k") is False


def test_the_loaded_server_answer_wins(monkeypatch, tmp_path):
    _models(monkeypatch, tmp_path, {"dir": "d", "filename": "m.gguf", "mmproj": "mmproj-F16.gguf"})
    _projector(tmp_path)
    monkeypatch.setattr(LS, "resident_vision", lambda: ("k", False))
    assert vision.model_sees_images("k") is False


def _mlx_snapshot(monkeypatch, tmp_path, config: dict, entry=None):
    import json

    from server.local import mlx_server

    _models(monkeypatch, tmp_path, {"dir": "d", "engine": "mlx", **(entry or {})})
    (tmp_path / "d").mkdir(exist_ok=True)
    (tmp_path / "d" / "config.json").write_text(json.dumps(config))
    monkeypatch.setattr(runtime, "is_downloaded", lambda key: True)
    monkeypatch.setattr(runtime, "mlx_dir", lambda key: str(tmp_path / "d"))
    monkeypatch.setattr(mlx_server, "vlm_available", lambda: True)
    monkeypatch.setattr(mlx_server, "resident_vision", lambda: None)
    return mlx_server


def test_mlx_vision_snapshot_sees_images(monkeypatch, tmp_path):
    _mlx_snapshot(monkeypatch, tmp_path, {"model_type": "gemma4", "vision_config": {}})
    assert vision.model_sees_images("k") is True


def test_mlx_text_snapshot_reads_text_only(monkeypatch, tmp_path):
    _mlx_snapshot(monkeypatch, tmp_path, {"model_type": "qwen3"})
    assert vision.model_sees_images("k") is False


def test_mlx_vision_needs_mlx_vlm_and_the_flag(monkeypatch, tmp_path):
    mlx_server = _mlx_snapshot(
        monkeypatch, tmp_path, {"vision_config": {}}, entry={"vision": False}
    )
    assert vision.model_sees_images("k") is False
    _mlx_snapshot(monkeypatch, tmp_path, {"vision_config": {}})
    monkeypatch.setattr(mlx_server, "vlm_available", lambda: False)
    assert vision.model_sees_images("k") is False


def test_mlx_loaded_server_answer_wins(monkeypatch, tmp_path):
    mlx_server = _mlx_snapshot(monkeypatch, tmp_path, {"vision_config": {}})
    monkeypatch.setattr(mlx_server, "resident_vision", lambda: ("k", False))
    assert vision.model_sees_images("k") is False


def test_mlx_vision_model_starts_mlx_vlm_and_sends_its_path(monkeypatch, tmp_path):
    import subprocess

    mlx_server = _mlx_snapshot(monkeypatch, tmp_path, {"vision_config": {}})
    from server.local import registry
    from server.local import runtime as rt

    monkeypatch.setattr(registry, "local_models", lambda: {"k": {"ctx": 4096}})
    monkeypatch.setattr(rt, "ensure_downloaded", lambda key: str(tmp_path / "d"))
    monkeypatch.setattr(rt, "requested_n_ctx", lambda: None)
    monkeypatch.setattr(mlx_server, "ensure_available", lambda: None)
    started, warmed = [], []

    class _Proc:
        pid = 1

        def poll(self):
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: started.append(cmd) or _Proc())
    monkeypatch.setattr(mlx_server, "_wait_healthy", lambda *a: True)
    monkeypatch.setattr(mlx_server, "_wait_vlm_ready", lambda *a: None)
    monkeypatch.setattr(mlx_server, "_warmup", lambda port, dl, model: warmed.append(model))
    monkeypatch.setattr(mlx_server, "stop", lambda: None)
    monkeypatch.setattr(mlx_server, "_proc", None)
    mlx_server.ensure_serving("k")
    try:
        assert started[0][1:3] == ["-m", "mlx_vlm.server"]
        assert warmed == [str(tmp_path / "d")]
        assert mlx_server.wire_model("k") == str(tmp_path / "d")
        with pytest.raises(RuntimeError):
            mlx_server.wire_model("other")
        assert mlx_server._state["vision"] is True and mlx_server._state["key"] == "k"
    finally:
        mlx_server._state.update(key=None, port=None, vlm=False, vision=False, model_dir=None)
        mlx_server._proc = None


def test_mlx_vision_model_types_are_offered_in_discover(monkeypatch):
    from server.model_browser import engine_archs

    monkeypatch.setattr(engine_archs, "mlx_archs", lambda: frozenset({"qwen3"}))
    monkeypatch.setattr(engine_archs, "vlm_archs", lambda: frozenset({"qwen2_5_vl"}))
    assert compat.mlx_arch_supported("qwen2_5_vl")
    assert compat.mlx_arch_supported("qwen3")
    assert not compat.mlx_arch_supported("unknown")


@pytest.mark.parametrize(
    ("props", "expected"),
    [
        (b'{"modalities": {"vision": true}}', True),
        (b'{"modalities": {"vision": false}}', False),
        (b"{}", False),
        (b"not json", False),
    ],
)
def test_probe_reads_props_modalities(monkeypatch, props, expected):
    import urllib.request

    class _R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return props

    monkeypatch.setattr(urllib.request, "urlopen", lambda url, timeout: _R())
    assert LS._probe_vision(1) is expected


# ── Discover and the download ─────────────────────────────────────────────────


def test_pick_mmproj_prefers_f16():
    files = [
        ("model-Q4_K_M.gguf", 5),
        ("mmproj-model-Q8_0.gguf", 3),
        ("mmproj-model-F16.gguf", 6),
        ("mmproj-model-F32.gguf", 9),
    ]
    assert compat.pick_mmproj(files) == "mmproj-model-F16.gguf"
    assert compat.pick_mmproj([("model-Q4_K_M.gguf", 5)]) is None
    assert compat.pick_mmproj(["sub/mmproj-x.gguf"]) == "sub/mmproj-x.gguf"


def test_projector_stays_out_of_the_quant_picker():
    options = compat.group_gguf_files([("m-Q4_K_M.gguf", 5), ("mmproj-m-F16.gguf", 1)])
    assert [o.filename for o in options] == ["m-Q4_K_M.gguf"]


def test_install_entry_names_the_projector():
    _, entry = install.build_entry(
        "o/r", "r-Q4_K_M.gguf", "Q4_K_M", None, None, None, "mmproj.gguf"
    )
    assert entry["mmproj"] == "mmproj.gguf"
    _, plain = install.build_entry("o/r", "r-Q4_K_M.gguf", "Q4_K_M", None, None, None)
    assert "mmproj" not in plain


def test_download_fetches_the_projector_before_the_weights(monkeypatch, tmp_path):
    import huggingface_hub

    monkeypatch.setattr(runtime, "MODELS_DIR", str(tmp_path))
    entry = {"repo_id": "o/r", "dir": "d", "filename": "m.gguf", "mmproj": "mmproj.gguf"}
    monkeypatch.setattr(runtime, "LOCAL_MODELS", {"k": entry})
    monkeypatch.setattr(runtime, "is_mlx_model", lambda key: False)
    monkeypatch.setattr(runtime, "gguf_path", lambda key: str(tmp_path / "d" / "m.gguf"))
    order = []

    def fake(repo_id, filename, local_dir):
        order.append(filename)
        os.makedirs(local_dir, exist_ok=True)
        open(os.path.join(local_dir, filename), "w").close()

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", fake)
    runtime._ensure_downloaded("k")
    assert order == ["mmproj.gguf", "m.gguf"]
    # Weights already there, projector added later: only the projector comes.
    os.remove(tmp_path / "d" / "mmproj.gguf")
    order.clear()
    runtime._ensure_downloaded("k")
    assert order == ["mmproj.gguf"]


def test_text_type_only_mlx_vlm_knows_is_served_by_it_without_vision(monkeypatch, tmp_path):
    from server.model_browser import engine_archs

    _mlx_snapshot(monkeypatch, tmp_path, {"model_type": "deepseek_v41"})
    monkeypatch.setattr(engine_archs, "mlx_archs", lambda: frozenset({"qwen3"}))
    monkeypatch.setattr(engine_archs, "vlm_archs", lambda: frozenset({"deepseek_v41"}))
    d = str(tmp_path / "d")
    assert vision.mlx_uses_vlm("k", d) is True
    assert vision.model_sees_images("k") is False
    _mlx_snapshot(monkeypatch, tmp_path, {"model_type": "qwen3"})
    assert vision.mlx_uses_vlm("k", d) is False
