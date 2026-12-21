"""llm.py's spending cap itself: prices, reservations for calls in flight, audio billing (no network, no httpx)."""
import threading

import pytest

from clipengine import llm as L


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_SPEND_FILE", str(tmp_path / "spend.json"))
    monkeypatch.delenv("CLIPENGINE_BUDGET_USD", raising=False)
    return tmp_path / "spend.json"


def test_versioned_names_match_the_longest_price():
    assert L.price("gemini-3.5-flash-lite-001") == L.PRICES["gemini-3.5-flash-lite"]   # not 3.5 Flash
    assert L.price("models/gemini-3.1-flash-lite") == L.PRICES["gemini-3.1-flash-lite"]
    assert L.price("gemini-3.5-flash") == L.PRICES["gemini-3.5-flash"]
    assert L.price("gemini-flash-lite-latest") == max(L.PRICES.values(), key=sum)       # unknown alias: dearest


def test_audio_input_is_billed_at_the_audio_price():
    assert L.cost("gemini-3.1-flash-lite", 1_000_000, 0, audio_in=1_000_000) == pytest.approx(0.50)
    # no listed audio price: 2x the text price, never less than text
    assert L.cost("gemini-3.5-flash-lite", 1_000_000, 0, audio_in=500_000) == pytest.approx(0.15 + 0.30)
    assert L.cost("gemini-3.5-flash-lite", 10, 0, audio_in=99) == L.cost("gemini-3.5-flash-lite", 10, 0, audio_in=10)


def test_no_cap_means_no_paid_call(ledger):
    with pytest.raises(L.BudgetExceeded, match="CLIPENGINE_BUDGET_USD"):
        with L.reserve("gemini-3.5-flash-lite", 100, 100):
            pytest.fail("a paid call ran with no cap set")
    assert not ledger.exists()


def test_a_call_over_the_cap_is_refused_before_it_runs(ledger, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.01")
    L.record("gemini-3.5-flash-lite", 20_000, 1_000)                 # $0.0085 already spent
    ran = []
    with pytest.raises(L.BudgetExceeded, match=r"cap \$0\.01"):
        with L.reserve("gemini-3.5-flash-lite", 1_000, 1_000):    # up to $0.0028 more: over
            ran.append(1)
    assert ran == [] and L.spent() == pytest.approx(0.0085)


def test_calls_in_flight_count_against_the_cap(ledger, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.05")
    est = L.cost("gemini-3.5-flash-lite", 0, 8192)                    # ~$0.0205 worst case each
    with L.reserve("gemini-3.5-flash-lite", 0, 8192):
        with L.reserve("gemini-3.5-flash-lite", 0, 8192):
            assert L.remaining() == pytest.approx(0.05 - 2 * est)
            with pytest.raises(L.BudgetExceeded, match="in flight"):
                with L.reserve("gemini-3.5-flash-lite", 0, 8192):
                    pass
    assert L.remaining() == pytest.approx(0.05)                       # released, nothing recorded


def test_parallel_threads_never_pass_the_cap(ledger, monkeypatch):
    monkeypatch.setenv("CLIPENGINE_BUDGET_USD", "0.1")
    gate = threading.Barrier(8)
    refused, done = [], []

    def worker():
        gate.wait()
        try:
            with L.reserve("gemini-3.5-flash-lite", 1_000, 8192):
                L.record("gemini-3.5-flash-lite", 1_000, 8192)       # every call spends its worst case
                done.append(1)
        except L.BudgetExceeded:
            refused.append(1)

    ts = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert L.spent() <= 0.1 and refused and len(done) + len(refused) == 8
