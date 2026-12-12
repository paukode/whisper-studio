"""A feature flag whose feature has no on-device path is off in Local mode.

Local mode promises that nothing leaves this Mac, so a cloud-only feature
stays off there whatever its flag says. It is not a silent no-op: the flag's
state carries the reason, which the Feature flags panel shows next to the
switch.

The user layer is patched where production reads it
(``config._load_user_config``), so the real load_config runs on top.
"""

from __future__ import annotations

import json

import pytest

from server.infrastructure import config as cfg
from server.infrastructure import feature_flags
from server.infrastructure.feature_flags import get_flag_states, is_enabled, register_flag

_CLOUD_ONLY = "test_cloud_only_feature"
_ON_DEVICE = "test_on_device_feature"


@pytest.fixture
def user_layer(monkeypatch):
    monkeypatch.setattr(feature_flags, "_FLAG_DEFINITIONS", dict(feature_flags._FLAG_DEFINITIONS))
    register_flag(
        _CLOUD_ONLY,
        description="A feature that runs on a cloud model",
        local_mode_off="Off in Local mode: this feature runs on a cloud model.",
    )
    register_flag(_ON_DEVICE, description="A feature that runs on this Mac", default=True)
    layer: dict = {"feature_flags": {_CLOUD_ONLY: True}}
    monkeypatch.setattr(cfg, "_load_user_config", lambda: json.loads(json.dumps(layer)))
    cfg._invalidate_cache()
    yield layer
    cfg._invalidate_cache()


def _set_mode(layer: dict, mode: str) -> None:
    layer["model_mode"] = mode
    cfg._invalidate_cache()


def test_local_mode_turns_a_cloud_only_flag_off_and_says_why(user_layer):
    _set_mode(user_layer, "local")
    assert is_enabled(_CLOUD_ONLY) is False
    state = get_flag_states()[_CLOUD_ONLY]
    # The switch still shows what the user set; the reason says it has no effect.
    assert state["enabled"] is True
    assert "Local mode" in state["inactive_reason"]


@pytest.mark.parametrize("mode", ["hybrid", "cloud"])
def test_other_modes_leave_the_flag_in_charge(user_layer, mode):
    _set_mode(user_layer, mode)
    assert is_enabled(_CLOUD_ONLY) is True
    assert get_flag_states()[_CLOUD_ONLY]["inactive_reason"] is None


def test_a_flag_that_runs_on_device_is_never_marked_inactive(user_layer):
    _set_mode(user_layer, "local")
    states = get_flag_states()
    assert states[_ON_DEVICE]["inactive_reason"] is None
    assert is_enabled(_ON_DEVICE) is states[_ON_DEVICE]["enabled"]


def test_a_saved_flag_with_no_definition_is_ignored(user_layer):
    # A config.user.json can still hold a flag whose feature was removed: it
    # is not listed.
    user_layer["feature_flags"]["removed_feature"] = True
    cfg._invalidate_cache()
    assert "removed_feature" not in get_flag_states()
