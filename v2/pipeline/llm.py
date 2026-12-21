"""Plain JSON calls to Gemini for the stages that send text only (translation, storyboards, pitch DMs).
Same client, model fallbacks and retries as the scorer (`score_multimodal.GeminiScorer._call`)."""
from __future__ import annotations

from ..config import Settings


class TextLLM:
    def __init__(self, settings: Settings, client=None):
        from .score_multimodal import GeminiScorer
        self.s = settings
        self._sc = GeminiScorer(settings)
        if client is not None:
            self._sc.client = client

    def json(self, prompt: str, schema, *, models: list[str], temperature: float = 0.4) -> tuple[str, dict]:
        from .score_multimodal import _response_json
        model, resp = self._sc._call(models, [prompt], schema, temperature)
        return model, _response_json(resp)

    def scorer_models(self) -> list[str]:
        return [self.s.scorer_model] + self.s.scorer_fallbacks

    def formatter_models(self) -> list[str]:
        return [self.s.formatter_model] + self.s.formatter_fallbacks


def make(settings: Settings) -> TextLLM | None:
    """None means "use the offline mock" (no API key, or V2_MOCK_GEMINI=1)."""
    return None if settings.use_mock else TextLLM(settings)
