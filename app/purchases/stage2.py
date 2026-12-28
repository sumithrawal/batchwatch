"""Stage 2 for strips and cartons: ask a vision model, only when the batch is missing or hard to read.

A paid call that sends the photo to a company outside this box, so every limit is here or in cascade.yaml `purchases.stage2`:
  - off unless `enabled: true`;
  - one request per photo, never repeated after a network error (it may already have been billed);
  - before each request, its highest possible cost must fit in what is left of `max_inr_per_photo`;
  - never for a photo that names a person or is really a bill (pipeline._redact_pack);
  - answers are not cached: a cached answer would outlive the purchase when that is deleted.
What it reads is a proposal, marked path "vision"; the screen asks the person to compare it with the pack.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from app.cascade.providers import load_vision_config
from app.cascade.vision_stage import Prompt, ResponseCache, VisionStage

PACK_PROMPT = Prompt(
    "pack-v1",
    "You read the text printed on medicine packs. You reply with JSON only.",
    "This is one photo of a medicine strip or carton. Text can run in several directions, also sideways or upside down, and "
    "can be printed in dots on shiny, creased foil. A shop sticker may repeat the batch. Read each field below.")


class NoCache(ResponseCache):
    def __init__(self) -> None:
        super().__init__("unused")

    def get(self, key: str) -> None:
        return None

    def put(self, key: str, response: dict[str, Any]) -> None:
        pass


def build(cfg: Mapping[str, Any], *, force: bool = False, model: str | None = None, cache: ResponseCache | None = None,
          transport: Any = None) -> VisionStage | None:
    """The configured model, or None when Stage 2 is off. force: an eval that a person started with its own budget."""
    s = cfg.get("stage2") or {}
    if not (s.get("enabled") is True or force):
        return None
    cap = s.get("max_inr_per_photo")
    if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap <= 0:
        raise ValueError("purchases.stage2.max_inr_per_photo must be a positive number")
    vcfg = replace(load_vision_config(), max_retries=0)
    stage = VisionStage(vcfg.model(model or s["model"]), vcfg, cache=cache or NoCache(), transport=transport, prompt=PACK_PROMPT,
                        max_output_tokens=int(s["max_output_tokens"]), reasoning_effort=s.get("reasoning_effort"),
                        max_inr=float(cap))
    stage.provider.client.timeout = float(s.get("timeout_s", 60))
    return stage


def why(cfg: Mapping[str, Any], input_type: str, batch: Any) -> str | None:
    """Why this photo needs Stage 2, or None. batch: the read_text.Read from QR or OCR, or None."""
    s = cfg.get("stage2") or {}
    if input_type not in s.get("types", []):
        return None
    if batch is None:
        return "batch missing"
    if batch.confidence < s["batch_min_confidence"]:
        return f"batch confidence {batch.confidence:.2f} < {s['batch_min_confidence']:.2f}"
    return None
