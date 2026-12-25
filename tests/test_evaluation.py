import pytest

from crew.telemetry import RecordedTelemetry
from evaluation.__main__ import RECORDINGS, main
from evaluation.cases import CASES, TUNING, Answer, baseline, is_correct
from evaluation.scoring import cost, interval, report
from lab.faults import FAULTS

SHOP = "incident-investigator-shop-1"


def run(case="timeout", number=1, correct=True, status="answered", **more):
    return {
        "case": case,
        "round": number,
        "mode": "replay",
        "provider": "openai",
        "models": {"writer": "w"},
        "status": status,
        "correct": correct,
        "baseline_correct": case != "payment-down",
        "change_correct": correct,
        "category": "x",
        "resource": "y",
        "confidence": "high",
        "problem": "broke down",
    } | more


def test_every_fault_has_an_expected_answer():
    assert set(CASES) == set(FAULTS)
    assert TUNING == ["code-defect", "timeout", "concurrency", "table-capacity", "payment-down"]


def test_category_and_resource_must_both_match():
    function = f"function:{SHOP}-orders"
    assert is_correct("timeout", SHOP, Answer("timeout_setting", function, True))
    assert not is_correct("timeout", SHOP, Answer("memory_setting", function, True))
    assert not is_correct("timeout", SHOP, Answer("timeout_setting", f"table:{SHOP}-orders", True))
    assert is_correct("false-alarm", SHOP, Answer("undetermined", "unknown", False))


@pytest.mark.parametrize(("case", "right"), [("code-defect", True), ("timeout", True), ("payment-down", False)])
def test_the_baseline_blames_the_latest_change(case, right):
    telemetry = RecordedTelemetry(RECORDINGS / f"{case}.json.gz")
    assert is_correct(case, telemetry.shop, baseline(telemetry)) == right


def test_the_interval_matches_known_values():
    assert [round(edge, 2) for edge in interval(36, 45)] == [0.66, 0.89]
    assert [round(edge, 2) for edge in interval(5, 5)] == [0.57, 1.0]


def test_the_report_counts_breakdowns_as_wrong_and_leaves_out_runs_without_an_alarm():
    runs = [run(), run(number=2, correct=False), run(number=3, status="failed", correct=False), run(number=4, status="no alarm")]
    text = report([*runs, run("payment-down")])
    assert "| timeout | 1 of 3 | 3 of 3 |" in text and "| payment-down | 1 of 1 | 0 of 1 |" in text
    assert "**2 of 4 (50%" in text and "Not counted: 1 x no alarm" in text and "broke down" in text
    assert "Held-out" not in text


def test_the_report_keeps_held_out_cases_and_providers_apart():
    assert "### Held-out cases" in report([run(), run("memory")])
    with pytest.raises(ValueError, match="different"):
        report([run(), run(provider="bedrock")])


def test_the_cost_uses_each_models_price():
    used = {"input_tokens": 1_000_000, "output_tokens": 100_000}
    assert cost("openai", {"logs": used, "writer": used}) == pytest.approx(0.15 + 3)
    assert cost("bedrock", {"writer": used}) is None


@pytest.mark.parametrize("arguments", [["replay", "memory"], ["live", "false-alarm"], ["replay", "nonsense"]])
def test_held_out_and_unknown_cases_are_refused(monkeypatch, capsys, arguments):
    monkeypatch.setattr("sys.argv", ["evaluation", *arguments])
    assert main() == 1
    assert "Error" in capsys.readouterr().err
