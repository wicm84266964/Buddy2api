"""Narrow provider capability checks used by protocol adapters."""

from __future__ import annotations


def supports_images(channel: str, resolved_model: str) -> bool:
    """Return whether a resolved model can receive structured image parts."""
    channel = str(channel or "").strip().lower()
    model = str(resolved_model or "").strip()
    if channel in {"qoder", "qoder-i"}:
        from providers.qoder.constants import model_rows

        wanted = model.lower()
        return any(
            (model_id.lower() == wanted or upstream.lower() == wanted) and bool(vision)
            for model_id, upstream, _reasoning, vision in model_rows(channel)
        )
    if channel == "qwenwork":
        # The Qwen adapter translates aliases before dispatch; retain the
        # upstream VL set here so callers can pass either form safely.
        from providers.qwenwork.chat import translate_model

        translated = translate_model(model)
        return translated in {
            "qwork-auto",
            "qwork-advanced",
            "qwork-ultimate",
            "qwen3.8-max-preview",
        }
    # TraeWork and unknown channels are deliberately conservative.
    return False
