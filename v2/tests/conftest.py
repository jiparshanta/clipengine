from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    """Settings pointed at a temp dir, mock-free defaults, no API key."""
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "V2_MOCK_GEMINI", "CLIPENGINE_BUDGET_USD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLIPENGINE_SPEND_FILE", str(tmp_path / "spend.json"))   # never the real ledger
    monkeypatch.setenv("V2_OUTPUT_DIR", str(tmp_path / "output"))
    monkeypatch.setenv("V2_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("V2_QUEUE_DIR", str(tmp_path / "queue"))
    monkeypatch.setenv("V2_ANALYTICS_DB", str(tmp_path / "analytics.db"))
    monkeypatch.setenv("V2_PROOF_ASSETS", str(tmp_path / "assets"))
    monkeypatch.setenv("V2_PITCH_DIR", str(tmp_path / "pitch_packs"))
    monkeypatch.setenv("V2_BRAND_PROFILES", str(REPO / "v2" / "monetization" / "brand_profiles.yaml"))
    from v2.config import Settings
    return Settings()


def needs(binary: str):
    return pytest.mark.skipif(shutil.which(binary) is None, reason=f"{binary} not installed")
