"""Plain JSON calls to Gemini for the stages that send text only (translation, storyboards, pitch DMs).
Same client, model fallbacks, retries and spending cap as the scorer (`score_multimodal.GeminiScorer._call`).
When the cap refuses every model, `json` logs it and raises `BudgetExceeded`; each stage then falls back to its
free path (mock storyboard, original-language captions, template DM)."""
from __future__ import annotations

from clipengine.llm import BudgetExceeded

from .. import log
from ..config import Settings

__all__ = ["BudgetExceeded", "TextLLM", "make"]


class TextLLM:
    def __init__(self, settings: Settings, client=None):
        from .score_multimodal import GeminiScorer
        self.s = settings
        self._sc = GeminiScorer(settings)
        if client is not None:
            self._sc.client = client

    def json(self, prompt: str, schema, *, models: list[str], temperature: float = 0.4,
             purpose: str = "v2 text") -> tuple[str, dict]:
        from .score_multimodal import _response_json
        try:
            model, resp = self._sc._call(models, [prompt], schema, temperature, purpose=purpose)
        except BudgetExceeded as e:
            log.warn(f"spending cap: {e}. {purpose}: using the free fallback")
            raise
        return model, _response_json(resp)

    def scorer_models(self) -> list[str]:
        return [self.s.scorer_model] + self.s.scorer_fallbacks

    def formatter_models(self) -> list[str]:
        return [self.s.formatter_model] + self.s.formatter_fallbacks


def make(settings: Settings) -> TextLLM | None:
    """None means "use the offline mock" (no API key, no spending cap set, or V2_MOCK_GEMINI=1)."""
    return None if settings.use_mock else TextLLM(settings)
