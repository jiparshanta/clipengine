"""All v2 settings in one place, read from the environment and an optional `.env` (python-dotenv)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import REPO

try:  # optional: plain env vars work without python-dotenv
    from dotenv import load_dotenv

    load_dotenv(REPO / ".env", override=False)
    load_dotenv(REPO / "v2" / ".env", override=False)
except ImportError:  # pragma: no cover
    pass


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _i(name: str, default: int) -> int:
    return int(_f(name, default))


def _b(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    # Gemini
    gemini_api_key: str | None = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    # Flash-Lite by default: every call is paid and capped by CLIPENGINE_BUDGET_USD (clipengine/llm.py). Set
    # V2_SCORER_MODEL=gemini-4-hydrogen (about 5x the price) only if it clearly picks better clips for you.
    scorer_model: str = field(default_factory=lambda: os.environ.get("V2_SCORER_MODEL", "gemini-3.5-flash-lite"))
    scorer_fallbacks: list[str] = field(default_factory=lambda: [m.strip() for m in os.environ.get(
        "V2_SCORER_FALLBACKS", "gemini-3.1-flash-lite").split(",") if m.strip()])
    formatter_model: str = field(default_factory=lambda: os.environ.get("V2_FORMATTER_MODEL", "gemini-3.5-flash-lite"))
    formatter_fallbacks: list[str] = field(default_factory=lambda: [m.strip() for m in os.environ.get(
        "V2_FORMATTER_FALLBACKS", "gemini-3.1-flash-lite").split(",") if m.strip()])
    mock_gemini: bool = field(default_factory=lambda: _b("V2_MOCK_GEMINI"))
    gemini_concurrency: int = field(default_factory=lambda: _i("GEMINI_MAX_CONCURRENCY", 4))
    gemini_timeout_s: float = field(default_factory=lambda: _f("GEMINI_TIMEOUT", 180))
    media_resolution: str = field(default_factory=lambda: os.environ.get("V2_MEDIA_RESOLUTION", "low"))
    # ceiling on one answer (thinking included); the cap reserves this much output per call before sending it
    max_output_tokens: int = field(default_factory=lambda: _i("V2_MAX_OUTPUT_TOKENS", 8192))
    # thresholds
    tension_keep: float = field(default_factory=lambda: _f("V2_TENSION_KEEP", 7.5))
    tension_render: float = field(default_factory=lambda: _f("V2_TENSION_RENDER", 8.0))
    # scout
    scout_top_k: int = field(default_factory=lambda: _i("SCOUT_TOP_K", 18))
    scout_min_s: float = field(default_factory=lambda: _f("SCOUT_MIN_S", 60))
    scout_max_s: float = field(default_factory=lambda: _f("SCOUT_MAX_S", 90))
    scout_step_s: float = field(default_factory=lambda: _f("SCOUT_STEP_S", 5))
    scout_max_overlap: float = field(default_factory=lambda: _f("SCOUT_MAX_OVERLAP", 0.3))
    w_energy: float = field(default_factory=lambda: _f("SCOUT_W_ENERGY", 1.0))
    w_laugh: float = field(default_factory=lambda: _f("SCOUT_W_LAUGH", 1.2))
    w_switch: float = field(default_factory=lambda: _f("SCOUT_W_SWITCH", 0.6))
    w_pause: float = field(default_factory=lambda: _f("SCOUT_W_PAUSE", 0.5))
    w_dead_air: float = field(default_factory=lambda: _f("SCOUT_W_DEAD_AIR", 1.5))
    # chat
    chat_spike_factor: float = field(default_factory=lambda: _f("CHAT_SPIKE_FACTOR", 3.0))
    chat_boost: float = field(default_factory=lambda: _f("CHAT_BOOST", 0.5))
    # ingest
    full_download_minutes: float = field(default_factory=lambda: _f("V2_FULL_DOWNLOAD_MINUTES", 75))
    kick_user_agent: str = field(default_factory=lambda: os.environ.get(
        "KICK_USER_AGENT",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0 Safari/537.36"))
    impersonate: str = field(default_factory=lambda: os.environ.get("V2_IMPERSONATE", "chrome"))
    # live
    live_segment_s: int = field(default_factory=lambda: _i("LIVE_SEGMENT_SECONDS", 900))
    live_min_free_gb: float = field(default_factory=lambda: _f("LIVE_MIN_FREE_GB", 5))
    live_keep_hours: float = field(default_factory=lambda: _f("LIVE_KEEP_HOURS", 24))
    live_overlap_s: float = field(default_factory=lambda: _f("LIVE_OVERLAP_SECONDS", 60))
    # transcription
    whisper_model: str = field(default_factory=lambda: os.environ.get("V2_WHISPER_MODEL", "small.en"))
    transcriber: str = field(default_factory=lambda: os.environ.get("V2_TRANSCRIBER", "whisper"))  # whisper | none
    # render
    hook_a_seconds: float = field(default_factory=lambda: _f("V2_HOOK_A_SECONDS", 2.5))
    headline_seconds: float = field(default_factory=lambda: _f("V2_HEADLINE_SECONDS", 3.0))
    zoom_to: float = field(default_factory=lambda: _f("V2_ZOOM_TO", 1.05))
    proof_seconds: float = field(default_factory=lambda: _f("V2_PROOF_SECONDS", 2.5))
    x264_preset: str = field(default_factory=lambda: os.environ.get("V2_X264_PRESET", "veryfast"))
    crf: int = field(default_factory=lambda: _i("V2_CRF", 20))
    reframe: bool = field(default_factory=lambda: _b("V2_REFRAME", True))
    # paths
    output_dir: Path = field(default_factory=lambda: Path(os.environ.get("V2_OUTPUT_DIR") or (REPO / "output")))
    work_dir: Path = field(default_factory=lambda: Path(os.environ.get("V2_WORK_DIR") or (REPO / "work" / "v2")))
    queue_dir: Path = field(default_factory=lambda: Path(os.environ.get("V2_QUEUE_DIR") or (REPO / "v2" / "queue")))
    analytics_db: Path = field(default_factory=lambda: Path(os.environ.get("V2_ANALYTICS_DB") or (REPO / "analytics.db")))
    proof_assets: Path = field(default_factory=lambda: Path(os.environ.get("V2_PROOF_ASSETS") or (REPO / "assets" / "proof")))
    pitch_dir: Path = field(default_factory=lambda: Path(os.environ.get("V2_PITCH_DIR") or (REPO / "pitch_packs")))
    dashboard_port: int = field(default_factory=lambda: _i("V2_DASHBOARD_PORT", 8770))

    @property
    def use_mock(self) -> bool:
        return self.mock_reason is not None

    @property
    def mock_reason(self) -> str | None:
        """Why paid Gemini calls are off (None = they are on). With no spending cap set, paid calls never happen."""
        if self.mock_gemini:
            return "V2_MOCK_GEMINI=1"
        if not self.gemini_api_key:
            return "no GEMINI_API_KEY"
        from clipengine import llm
        if llm.cap() <= 0:
            return "paid models are off: set CLIPENGINE_BUDGET_USD (e.g. 5) to allow them"
        return None

    @property
    def live_chunks(self) -> Path:
        return self.queue_dir / "live_chunks"


def get() -> Settings:
    return Settings()
