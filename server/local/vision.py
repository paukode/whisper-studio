"""Which chat models see images, and so get pictures instead of OCR text.

Every cloud model (Claude, GPT) sees images. An on-device model sees them
when three signals agree:

  1. config: the entry's ``vision`` flag. ``false`` turns vision off (no
     projector is loaded, the model gets the OCR text). Absent or ``true``
     leaves the decision to the next two signals.
  2. the projector: a GGUF entry whose ``mmproj`` file is on disk is started
     with ``llama-server --mmproj`` (projector_to_load).
  3. the load: once that server is up, its /props ``modalities.vision``
     answer wins over the file check (llama_server.resident_vision).

An MLX model sees images when its snapshot is a vision model (config.json has
``vision_config``) and mlx-vlm is installed: it is then served by
``mlx_vlm.server`` instead of ``mlx_lm server`` (mlx_sees_images). Once
loaded, what it was started as decides (mlx_server.resident_vision).
"""

from __future__ import annotations


def _entry(key: str) -> dict:
    from server.local.runtime import LOCAL_MODELS

    return LOCAL_MODELS.get(key) or {}


def projector_to_load(key: str) -> str | None:
    """The projector path to start ``key``'s llama-server with, or None."""
    if _entry(key).get("vision") is False:
        return None
    from server.local.runtime import mmproj_path

    return mmproj_path(key)


def local_sees_images(key: str) -> bool:
    """Whether on-device model ``key`` reads the pictures it is sent."""
    entry = _entry(key)
    if entry.get("vision") is False:
        return False
    if entry.get("engine") == "mlx":
        from server.local import mlx_server

        resident = mlx_server.resident_vision()
        if resident is not None and resident[0] == key:
            return resident[1]
        from server.local.runtime import is_downloaded, mlx_dir

        return is_downloaded(key) and mlx_sees_images(key, mlx_dir(key))
    from server.local import llama_server

    probed = llama_server.resident_vision()
    if probed is not None and probed[0] == key:
        return probed[1]
    return projector_to_load(key) is not None


def mlx_sees_images(key: str, model_dir: str) -> bool:
    """Whether MLX model ``key`` reads pictures: a vision snapshot, mlx-vlm
    installed, and vision not turned off in its entry."""
    from server.local import mlx_server

    return (
        _entry(key).get("vision") is not False
        and mlx_server.vlm_available()
        and mlx_server.is_vision_snapshot(model_dir)
    )


def mlx_uses_vlm(key: str, model_dir: str) -> bool:
    """Whether MLX model ``key`` is served by mlx_vlm: it reads pictures, or
    its model type is one only mlx-vlm serves (Discover offers both kinds)."""
    if mlx_sees_images(key, model_dir):
        return True
    from server.local import mlx_server
    from server.model_browser import engine_archs

    kind = mlx_server.model_type(model_dir)
    return (
        bool(kind)
        and mlx_server.vlm_available()
        and kind not in engine_archs.mlx_archs()
        and kind in engine_archs.vlm_archs()
    )


def model_sees_images(model_key: str | None) -> bool:
    """Whether the chat model ``model_key`` reads pictures. Cloud models do."""
    from server.local.runtime import is_local_model

    if model_key and is_local_model(model_key):
        return local_sees_images(model_key)
    return True


# On-device models take half of what a cloud model is sent: their context is
# small and each picture costs hundreds of its tokens.
LOCAL_PICTURE_SHARE = 0.5
# The pictures a provider takes in one request (100 for a 200k-token Claude).
REQUEST_PICTURES = 100


def local_share(model_key: str | None, cloud: int) -> int:
    """``cloud``, or LOCAL_PICTURE_SHARE of it for an on-device model."""
    from server.local.runtime import is_local_model

    if model_key and is_local_model(model_key):
        return int(cloud * LOCAL_PICTURE_SHARE)
    return cloud


def video_frame_cap(model_key: str | None) -> int:
    """The frames of one video ``model_key`` gets."""
    from server.extract.media import _MAX_FRAMES

    return local_share(model_key, _MAX_FRAMES)


def request_picture_cap(model_key: str | None) -> int:
    """The pictures one request to ``model_key`` may carry."""
    return local_share(model_key, REQUEST_PICTURES)
