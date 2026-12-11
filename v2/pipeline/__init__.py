"""v2 pipeline stages: ingest -> scout_audio (+chat_spikes) -> transcribe -> score_multimodal -> inject_context ->
split_hooks, run by orchestrate (and live for rolling-chunk live mode)."""
