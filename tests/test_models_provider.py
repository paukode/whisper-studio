"""/api/models names who runs each model, so the composer can group its menu.

The rule matches how a turn is routed: an on-device model is local, a model
configured with the openai_bedrock provider is OpenAI, every other cloud
model is Claude on Bedrock.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_models_endpoint_reports_the_provider(monkeypatch):
    import server.chat.infra as infra
    from server.chat import router as chat_router

    meta = {
        "opus": {"label": "Opus"},
        "gpt": {"label": "GPT", "provider": "openai_bedrock"},
        "gemma": {"label": "Gemma", "is_local": True},
    }
    monkeypatch.setattr(
        infra, "mode_chat_catalog", lambda _cfg: (["opus", "gpt", "gemma"], meta, "cloud", "opus")
    )
    app = FastAPI()
    app.include_router(chat_router)
    rows = {m["key"]: m["provider"] for m in TestClient(app).get("/api/models").json()["models"]}
    assert rows == {"opus": "anthropic", "gpt": "openai", "gemma": "local"}


def test_models_endpoint_reports_engine_and_max_ctx(monkeypatch):
    import server.chat.infra as infra
    from server.chat import router as chat_router
    from server.local import runtime

    meta = {
        "opus": {"label": "Opus"},
        "gemma": {"label": "Gemma", "is_local": True},
        "qwen": {"label": "Qwen", "is_local": True},
    }
    monkeypatch.setattr(
        infra, "mode_chat_catalog", lambda _cfg: (["opus", "gemma", "qwen"], meta, "local", "gemma")
    )
    # qwen serves through MLX (slider cosmetic); each local model reports its own max.
    monkeypatch.setattr(runtime, "is_mlx_model", lambda k: k == "qwen")
    monkeypatch.setattr(
        runtime, "model_max_ctx", lambda k: {"gemma": 131072, "qwen": 262144}.get(k)
    )

    app = FastAPI()
    app.include_router(chat_router)
    rows = {m["key"]: m for m in TestClient(app).get("/api/models").json()["models"]}
    # Cloud models carry neither field.
    assert rows["opus"]["engine"] is None and rows["opus"]["max_ctx"] is None
    # GGUF local: a live slider ceiling from the model.
    assert rows["gemma"]["engine"] == "gguf" and rows["gemma"]["max_ctx"] == 131072
    # MLX local: engine marks the slider cosmetic, max still from the model.
    assert rows["qwen"]["engine"] == "mlx" and rows["qwen"]["max_ctx"] == 262144
