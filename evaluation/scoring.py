"""Turns the results of the single runs into the numbers to publish. Plain counting, no model."""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from evaluation.cases import CASES

# Dollars per million tokens, input and output. List prices, December 2026.
PRICES = {"openai": {"specialists": (0.10, 0.50), "writer": (2.00, 10.00)}}
SCORED = ("answered", "failed")  # a crew that breaks down is wrong; a run without an alarm says nothing about it


def interval(correct: int, total: int) -> tuple[float, float]:
    """The 95% Wilson interval for a success rate."""
    if not total:
        return 0.0, 1.0
    z, rate = 1.96, correct / total
    middle, spread = rate + z * z / (2 * total), z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
    return max(0.0, (middle - spread) / (1 + z * z / total)), min(1.0, (middle + spread) / (1 + z * z / total))


def cost(provider: str, usage: dict[str, dict[str, int]]) -> float | None:
    if provider not in PRICES:
        return None
    dollars = 0.0
    for agent, used in usage.items():
        price_in, price_out = PRICES[provider]["writer" if agent == "writer" else "specialists"]
        dollars += (used["input_tokens"] * price_in + used["output_tokens"] * price_out) / 1_000_000
    return round(dollars, 4)


def report(runs: list[dict[str, Any]]) -> str:
    """The results of one evaluation as Markdown. Different providers, models or modes are never mixed."""
    setups = {(run["mode"], run["provider"], str(run["models"])) for run in runs}
    if len(setups) != 1:
        raise ValueError("these runs come from different modes, providers or models, or there are none")
    mode, provider = runs[0]["mode"], runs[0]["provider"]
    models = ", ".join(f"{role}: {model}" for role, model in runs[0]["models"].items())
    lines = [f"## {mode.capitalize()} mode, {provider}", "", models]
    for title, held_out in (("Tuning cases", False), ("Held-out cases", True)):
        part = [run for run in runs if CASES[run["case"]].held_out == held_out]
        if part:
            lines += ["", f"### {title}", "", *_table(part)]
    return "\n".join(lines) + "\n"


def _table(runs: list[dict[str, Any]]) -> list[str]:
    scored = [run for run in runs if run["status"] in SCORED]
    lines = ["| Case | Crew | Baseline |", "|---|---|---|"]
    for name in CASES:
        if own := [run for run in scored if run["case"] == name]:
            lines.append(f"| {name} | {_count(own, 'correct')} | {_count(own, 'baseline_correct')} |")
    lines.append(f"| **All** | **{_rate(scored, 'correct')}** | **{_rate(scored, 'baseline_correct')}** |")

    lines += ["", "| Crew's confidence | Correct |", "|---|---|"]
    for level in ("high", "medium", "low"):
        if own := [run for run in scored if run.get("confidence") == level]:
            lines.append(f"| {level} | {_count(own, 'correct')} |")
    confident = sum(run.get("confidence") == "high" and not run["correct"] for run in scored)
    lines += ["", f"- Wrong with high confidence: {confident}"]
    lines.append(f"- Also right about whether a change caused it: {_count(scored, 'change_correct')}")
    if failed := [run for run in scored if run["status"] == "failed"]:
        lines.append(f"- Crew broke down, counted as wrong: {len(failed)}")
    left_out = Counter(run["status"] for run in runs if run["status"] not in SCORED)
    lines.append(f"- Not counted: {', '.join(f'{count} x {status}' for status, count in left_out.items()) or 'none'}")
    if costs := [run["dollars"] for run in scored if run.get("dollars") is not None]:
        lines.append(f"- Average cost: ${sum(costs) / len(costs):.2f} per investigation at list prices")
    if times := sorted(run["seconds"] for run in scored if run.get("seconds") is not None):
        lines.append(f"- Investigation time: median {times[len(times) // 2]:.0f} s, longest {times[-1]:.0f} s")
    if misses := [run for run in scored if not run["correct"]]:
        lines += ["", "Misses:", ""]
        for run in misses:
            answer = f"{run['category']}, {run['resource']}, {run['confidence']} confidence" if run["status"] == "answered" else run["problem"]
            lines.append(f"- {run['case']}, run {run['round']}: {answer}")
    return lines


def _count(runs: list[dict[str, Any]], key: str) -> str:
    return f"{sum(bool(run.get(key)) for run in runs)} of {len(runs)}"


def _rate(runs: list[dict[str, Any]], key: str) -> str:
    if not runs:
        return "no runs"
    correct = sum(bool(run.get(key)) for run in runs)
    low, high = interval(correct, len(runs))
    return f"{correct} of {len(runs)} ({correct / len(runs):.0%}, 95% interval {low:.0%} to {high:.0%})"
