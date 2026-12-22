"""Channel metadata loader and strict model/capability definitions for Jimeng."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

CHANNEL_ID = "jimeng"
CHANNEL_NAME = "即梦"
ALLOWED_TOP_KEYS = frozenset({"schema_version", "channel_id", "channel_name", "capabilities", "activity"})
ALLOWED_STATES = frozenset({"enabled", "disabled", "catalog_only", "adapter_connected_unverified"})


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    display_name: str
    upstream_model: str
    operation: str
    modes: tuple[str, ...]
    resolutions: tuple[str, ...]
    resolution_cli_map: dict[str, str]
    min_duration: int
    max_duration: int
    ratios: tuple[str, ...]
    max_images: int
    max_videos: int
    max_audios: int
    max_total_refs: int
    is_sample: bool = False


STANDARD_RATIOS = ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9")

MODEL_SPECS: dict[str, ModelSpec] = {
    "seedance_2_6": ModelSpec(
        model_id="seedance_2_6",
        display_name="SD2.6",
        upstream_model="seedance_2.6",
        operation="video.generate",
        modes=("text_to_video", "image_to_video", "first_last_frame_to_video", "reference_to_video"),
        resolutions=("720p", "1080p", "4k"),
        resolution_cli_map={"720p": "720p", "1080p": "1080p", "4k": "4k"},
        min_duration=4,
        max_duration=30,
        ratios=STANDARD_RATIOS,
        max_images=30,
        max_videos=10,
        max_audios=10,
        max_total_refs=50,
    ),
    "seedance_2_6_flash": ModelSpec(
        model_id="seedance_2_6_flash",
        display_name="SD2.6 Flash",
        upstream_model="seedance_2.6_flash",
        operation="video.generate",
        modes=("text_to_video", "image_to_video", "first_last_frame_to_video", "reference_to_video"),
        resolutions=("720p", "1080p"),
        resolution_cli_map={"720p": "720p", "1080p": "1080p"},
        min_duration=4,
        max_duration=30,
        ratios=STANDARD_RATIOS,
        max_images=30,
        max_videos=10,
        max_audios=10,
        max_total_refs=50,
    ),
    "happy_wan": ModelSpec(
        model_id="happy_wan",
        display_name="HappyWan",
        upstream_model="dreamina_happywan",
        operation="video.generate",
        modes=("text_to_video", "image_to_video", "first_last_frame_to_video", "reference_to_video"),
        resolutions=("480p", "720p", "1080p"),
        resolution_cli_map={"480p": "480P", "720p": "720P", "1080p": "1080P"},
        min_duration=4,
        max_duration=45,
        ratios=STANDARD_RATIOS,
        max_images=50,
        max_videos=10,
        max_audios=10,
        max_total_refs=70,
    ),
    "kling_4_5_preview": ModelSpec(
        model_id="kling_4_5_preview",
        display_name="Kling 4.5 Preview",
        upstream_model="dreamina_kling_45_preview",
        operation="video.generate",
        modes=("text_to_video", "image_to_video", "first_last_frame_to_video"),
        resolutions=("1080p",),
        resolution_cli_map={"1080p": "1080P"},
        min_duration=4,
        max_duration=45,
        ratios=STANDARD_RATIOS,
        max_images=2,
        max_videos=0,
        max_audios=0,
        max_total_refs=2,
    ),
    "kling_4_5_preview_draft": ModelSpec(
        model_id="kling_4_5_preview_draft",
        display_name="Kling 4.5 Preview（样片模式）",
        upstream_model="dreamina_kling_45_preview_draft",
        operation="video.generate",
        modes=("text_to_video", "image_to_video", "first_last_frame_to_video"),
        resolutions=("480p",),
        resolution_cli_map={"480p": "480p"},
        min_duration=4,
        max_duration=45,
        ratios=STANDARD_RATIOS,
        max_images=2,
        max_videos=0,
        max_audios=0,
        max_total_refs=2,
        is_sample=True,
    ),
    "kling_4_5_preview_promote": ModelSpec(
        model_id="kling_4_5_preview_promote",
        display_name="Kling 4.5 Preview（样片转正片）",
        upstream_model="dreamina_kling_45_preview_draft",
        operation="video.promote_sample",
        modes=("sample_promote",),
        resolutions=("1080p",),
        resolution_cli_map={"1080p": "1080p"},
        min_duration=4,
        max_duration=45,
        ratios=STANDARD_RATIOS,
        max_images=0,
        max_videos=0,
        max_audios=0,
        max_total_refs=0,
    ),
}


def default_capabilities() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for spec in MODEL_SPECS.values():
        cap_id = f"{spec.operation}.{spec.model_id}"
        if spec.operation == "video.promote_sample":
            schema: dict[str, Any] = {
                "type": "object",
                "required": ["source_call_id"],
                "properties": {
                    "source_call_id": {"type": "string", "minLength": 1},
                    "resolution": {"enum": list(spec.resolutions)},
                },
            }
        else:
            schema = {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "minLength": 1, "maxLength": 20000},
                    "duration_seconds": {
                        "type": "integer",
                        "minimum": spec.min_duration,
                        "maximum": spec.max_duration,
                    },
                    "mode": {"enum": list(spec.modes)},
                    "resolution": {"enum": list(spec.resolutions)},
                    "aspect_ratio": {"enum": list(spec.ratios)},
                },
            }
        items.append(
            {
                "capability_id": cap_id,
                "type": "video",
                "model_id": spec.model_id,
                "display_name": spec.display_name,
                "operation": spec.operation,
                "parameter_schema": schema,
                "execution_state": "adapter_connected_unverified",
            }
        )
    return items


def load_channel_metadata(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {
            "schema_version": 1,
            "channel_id": CHANNEL_ID,
            "channel_name": CHANNEL_NAME,
            "capabilities": default_capabilities(),
        }
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("invalid_channel_yaml")
    extra_keys = set(raw) - ALLOWED_TOP_KEYS
    if extra_keys:
        raise ValueError(f"unsupported_channel_yaml_keys:{','.join(sorted(extra_keys))}")
    if raw.get("schema_version") != 1 or raw.get("channel_id") != CHANNEL_ID:
        raise ValueError("invalid_channel_identity")
    caps = raw.get("capabilities")
    if not isinstance(caps, list) or not caps:
        raise ValueError("invalid_channel_capabilities")
    validated: list[dict[str, Any]] = []
    for entry in caps:
        if not isinstance(entry, dict):
            raise ValueError("invalid_capability_entry")
        model_id = entry.get("model_id")
        op = entry.get("operation")
        state = entry.get("execution_state")
        if model_id not in MODEL_SPECS or MODEL_SPECS[model_id].operation != op:
            continue
        if state not in ALLOWED_STATES:
            raise ValueError("invalid_capability_state")
        validated.append(dict(entry))
    return {
        "schema_version": 1,
        "channel_id": CHANNEL_ID,
        "channel_name": str(raw.get("channel_name") or CHANNEL_NAME),
        "capabilities": validated,
    }
