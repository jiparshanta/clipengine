"""ClipEngine v2: the Quant Clipping Engine.

A modular pipeline beside v1 (`clipengine/`): ingest -> local audio scout -> multimodal Gemini scoring ->
visual-proof overlays -> three hook variants per clip. v1 modules are imported read-only.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
# v1 (clipengine/) imports OpenShorts root helpers (subtitles, hooks, ffmpeg_utils) by bare name.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

__version__ = "2.0.0"
