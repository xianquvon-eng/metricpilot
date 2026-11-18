from dataclasses import replace
from datetime import date, timedelta

import pytest

from metricpilot_v2.diagnostics import DiagnosticWindow, diagnose_onset
from metricpilot_v2.errors import ContractError
from metricpilot_v2.incidents import IncidentMachine
from metricpilot_v2.policies import AlertPolicy, Confirmation


ONSET = date(2026, 1, 5)


def setup(s5_inputs):
    metrics, score = s5_inputs
    machine = IncidentMachine(metrics, AlertPolicy(confirmation=Confirmation(min_candidates=1)))
    machine.process(score(0, 40))
    incident, = machine.incidents
    window = DiagnosticWindow(ONSET - timedelta(days=5), ONSET - timedelta(days=1), ONSET,
                              window_days=2, minimum_event_points=2, top_k=1)
    history = [score(day, 100 if day == -5 and entity == "market_a" else 0, entity=entity)
               for entity in ("market_a", "market_b") for day in range(-5, -1)]
    return incident, window, history, score


def test_stable_ranking_uses_robust_history_and_fixed_candidate_scope(s5_inputs):
    incident, window, history, score = setup(s5_inputs)
    dates = (-1, 0, 1, 2)
    signals = [score(day, delta, entity=entity) for entity, delta in (("market_a", 40), ("market_b", 15)) for day in dates]
    new = [score(day, 500, entity="only_seen_in_event") for day in dates]
    other_dataset = replace(signals[0], result=replace(signals[0].result, observation=replace(
        signals[0].result.observation, dataset_id="other",
    )))
    cutoff = signals[-1].result.scored_at
    result = diagnose_onset(incident, reversed(history + signals + new + [other_dataset]),
                            window=window, timezone="Europe/London", as_of=cutoff)
    assert result.status == "stable" and result.stable
    assert tuple(key[1] for key in result.candidates) == ("market_a", "market_b")
    assert all(item.ranking[0].scope[1] == "market_a" for item in result.rankings)
    assert all(item.ranking[0].signed_shift == 8 for item in result.rankings)
    assert all(item.top_k_agreement == 1 for item in result.rankings)
    assert result.retrospective


def test_perturbed_top_candidate_changes_even_though_base_has_a_leader(s5_inputs):
    incident, window, history, score = setup(s5_inputs)
    signals = [score(day, delta, entity=entity)
               for entity, values in (("market_a", (40, 40, 5, 5)), ("market_b", (5, 5, 30, 30)))
               for day, delta in zip((-1, 0, 1, 2), values)]
    report = diagnose_onset(incident, history + signals, window=window, timezone="Europe/London",
                            as_of=signals[-1].result.scored_at)
    assert report.stable is False and report.status == "insufficient_evidence"
    assert report.reason == "top_candidate_changes"
    assert [row.ranking[0].scope[1] for row in report.rankings] == ["market_a", "market_a", "market_b"]
    assert report.rankings[-1].top_k_agreement == 0


def test_first_report_cannot_rank_future_windows_or_include_late_history(s5_inputs):
    incident, window, history, score = setup(s5_inputs)
    signals = [score(day, 40) for day in (-1, 0, 1, 2)]
    late_history = score(-2, 800, entity="late_only", delay=timedelta(days=3))
    early = diagnose_onset(incident, history + signals + [late_history], window=window, timezone="Europe/London")
    assert not early.retrospective and early.stable is None
    assert early.reason == "insufficient_comparable_windows"
    assert early.rankings[-1].reason == "window_not_closed"
    assert all("late_only" not in scope for scope in early.candidates)


def test_same_top_series_but_direction_flips_is_not_stable(s5_inputs):
    incident, window, history, score = setup(s5_inputs)
    signals = [score(day, delta) for day, delta in zip((-1, 0, 1, 2), (40, 40, -20, -70))]
    others = [score(day, 1, entity="market_b") for day in (-1, 0, 1, 2)]
    result = diagnose_onset(incident, history + signals + others, window=window, timezone="Europe/London",
                            as_of=signals[-1].result.scored_at)
    assert result.reason == "top_candidate_direction_changes" and result.stable is False
    with pytest.raises(ContractError, match="precede all"):
        replace(window, reference_end=ONSET)
