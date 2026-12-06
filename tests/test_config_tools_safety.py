"""Safety guards for the Config.get / Config.set agent tools.

(A) the Config.set write (_apply_config_updates) must write the RAW on-disk config, not load_config()'s
    fully merged view. Persisting the merged view flattened chat_models to
    {key: id} (dropping label/thinking/provider/effort_tier/is_local/
    requires_data_retention — the Fable 5 consent gate), baked in the derived
    chat_model_meta key, and wrote the env TAVILY_API_KEY overlay to disk.

(B) execute_config_get must mask secrets on the explicit-`keys` branch too,
    not only the list-all branch: Config.get(keys=["tavily_api_key"]) used to
    return the raw key into the tool result, model context and sessions.db.
"""

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.infrastructure.config as config_mod
from server.agent_tools import execute_config_get
from server.agent_tools.config_tools import _apply_config_updates

RICH_CONFIG = {
    "chat_models": {
        "opus": {
            "id": "global.anthropic.claude-opus-4-8",
            "label": "Opus",
            "thinking": "adaptive",
        },
        "fable5.0": {
            "id": "global.anthropic.claude-fable-5",
            "label": "Fable 5.0",
            "thinking": "adaptive",
            "requires_data_retention": True,
        },
    },
    "default_chat_model": "opus",
    "effort_level": "high",
}


def test_config_set_preserves_rich_shape_and_no_secret_on_disk(tmp_path, monkeypatch):
    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    # The user layer is this throwaway file, so the repo's is never touched.
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    # An env secret must NOT be baked into config.user.json by a Config.set. It only
    # lives in the merged view load_config() produces; the raw-config write path
    # never sees it.
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-SECRET-1234567890")
    config_mod._invalidate_cache()

    out = json.loads(_apply_config_updates({"effort_level": "medium"}))
    assert out["updated"] == ["effort_level"]

    on_disk = json.loads(cfg.read_text())
    # The validated update landed …
    assert on_disk["effort_level"] == "medium"
    # … chat_models kept its RICH shape (dict, not a flat id string), with
    # requires_data_retention intact (the Fable 5 gate).
    fable = on_disk["chat_models"]["fable5.0"]
    assert isinstance(fable, dict), "chat_models was flattened — the bug"
    assert fable["requires_data_retention"] is True
    assert fable["id"] == "global.anthropic.claude-fable-5"
    # … the derived meta key was NOT persisted …
    assert "chat_model_meta" not in on_disk
    # … and the env secret was NOT written to disk.
    assert on_disk.get("tavily_api_key", "") == ""
    assert "tvly-SECRET-1234567890" not in cfg.read_text()
    config_mod._invalidate_cache()


def test_config_set_writes_the_ultracode_switch_like_any_user_setting(tmp_path, monkeypatch):
    """The switch is a key in DEFAULTS, so the gated write of a Config.set
    (the approval card decides, as for every key) can save it. Left out of
    DEFAULTS, both config writers would drop it without an error."""
    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    config_mod._invalidate_cache()

    out = json.loads(_apply_config_updates({"ultracode": True}))
    assert out == {"updated": ["ultracode"], "ignored": []}
    on_disk = json.loads(cfg.read_text())
    assert on_disk["ultracode"] is True
    # The level next to it is untouched: the two are separate settings.
    assert on_disk["effort_level"] == RICH_CONFIG["effort_level"]
    assert config_mod.load_config()["ultracode"] is True
    config_mod._invalidate_cache()


def test_config_set_ignores_unknown_keys(tmp_path, monkeypatch):
    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    # The user layer is this throwaway file, so the repo's is never touched.
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    config_mod._invalidate_cache()

    out = json.loads(_apply_config_updates({"not_a_real_key": 1}))
    assert out["updated"] == []
    assert out["ignored"] == ["not_a_real_key"]
    assert "not_a_real_key" not in json.loads(cfg.read_text())
    config_mod._invalidate_cache()


def test_config_get_masks_tavily_on_explicit_keys(tmp_path, monkeypatch):
    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    # The user layer is this throwaway file, so the repo's is never touched.
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-SECRET-1234567890")
    config_mod._invalidate_cache()

    out = json.loads(execute_config_get({"keys": ["tavily_api_key"]}))
    # The raw key must never appear …
    assert out["tavily_api_key"] != "tvly-SECRET-1234567890"
    assert "tvly-SECRET-1234567890" not in json.dumps(out)
    # … only the masked hint (first 4 chars + ***).
    assert out["tavily_api_key"] == "tvly***"
    config_mod._invalidate_cache()


def test_config_get_masks_tavily_on_list_all(tmp_path, monkeypatch):
    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    # The user layer is this throwaway file, so the repo's is never touched.
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-SECRET-1234567890")
    config_mod._invalidate_cache()

    out = json.loads(execute_config_get({}))
    assert out["tavily_api_key"] == "tvly***"
    assert "tvly-SECRET-1234567890" not in json.dumps(out)
    config_mod._invalidate_cache()


def test_config_set_refuses_an_effort_level_that_is_not_a_level(tmp_path, monkeypatch):
    """The gated write refuses a label the app does not know and says why, so
    the model does not read a saved setting where the app then runs at the
    default level."""
    import asyncio

    from server.agent_tools.config_tools import _do_config_set

    cfg = tmp_path / "config.user.json"
    cfg.write_text(json.dumps(RICH_CONFIG))
    monkeypatch.setattr(config_mod, "USER_CONFIG_PATH", str(cfg))
    config_mod._invalidate_cache()
    before = cfg.read_text()

    refused = asyncio.run(_do_config_set({"updates": {"effort_level": "ultracode"}}))
    assert refused.ok is False and "not a thinking level" in refused.error
    assert cfg.read_text() == before

    saved = asyncio.run(_do_config_set({"updates": {"effort_level": "low"}}))
    assert saved.ok is True
    assert json.loads(cfg.read_text())["effort_level"] == "low"
    config_mod._invalidate_cache()
