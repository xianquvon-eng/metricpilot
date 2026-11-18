from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from metricpilot_v2.adapters.retail import load_observations
from metricpilot_v2.adapters.retail_dimensions import load_retail_partitions
from metricpilot_v2.attribution import (
    AttributionWindow, DimensionSlice, decompose_additive, decompose_ratio, explain_notification,
)
from metricpilot_v2.config import load_config
from metricpilot_v2.errors import ContractError, ErrorCode
from metricpilot_v2.incidents import IncidentMachine
from metricpilot_v2.policies import AlertPolicy, Confirmation


ROOT = Path(__file__).resolve().parents[1]


def with_reference(item, references, **extras):
    return replace(item, evidence=replace(item.evidence, reference_observations=tuple(references), **extras))


def partition(row, values, *, available_at=None, dimension="segment", version="segment-v1"):
    return DimensionSlice(row, dimension, version, available_at or row.available_at, values)


@pytest.fixture
def additive(s5_inputs):
    metrics, score = s5_inputs
    metric = metrics[0]
    reference = tuple(score(day).result.observation for day in (-14, -7))
    onset = with_reference(score(0, 25), reference)
    trigger = with_reference(score(1, 25), tuple(score(day).result.observation for day in (-13, -6)))
    later = with_reference(score(2, 55), reference)
    machine = IncidentMachine(metrics, AlertPolicy())
    machine.process(onset)
    notice, = machine.process(trigger).notifications
    machine.process(later)
    machine.process(score(3))
    machine.process(score(4))
    incident, = machine.incidents
    window = AttributionWindow(reference[0].timestamp, onset.result.observation.timestamp,
                               onset.result.observation.timestamp, trigger.result.observation.timestamp, notice.notified_at)
    parts = tuple(partition(row, {"north": 60, "south": 40}) for row in reference) + (
        partition(onset.result.observation, {"north": 85, "south": 40}),
        partition(trigger.result.observation, {"north": 85, "south": 40}),
    )
    return metric, incident, notice, (onset, trigger, later), window, parts


def test_first_report_explains_original_score_and_only_visible_evidence(additive):
    metric, incident, notice, scores, _, _ = additive
    policy = AlertPolicy()
    basic = explain_notification(incident, notice, metric, scores, policy=policy)
    assert (basic.actual, basic.baseline, basic.signed_delta, basic.absolute_delta, basic.relative_delta) == (125, 100, 25, 25, 0.25)
    assert (basic.quality, basic.direction, basic.channel) == ("observed", "up", "confirmed")
    assert basic.confirmation.min_candidates == 2
    assert basic.limitations == ("dimension_data_unavailable",)
    assert basic.visible_evidence_count == 2 and basic.observed_span_hours == 24
    assert basic.resolved_at is None and not basic.retrospective
    later = explain_notification(incident, notice, metric, scores, as_of=incident.resolved_at)
    assert later.visible_evidence_count == 3 and later.retrospective and later.resolved_at == incident.resolved_at
    assert later.trigger == basic.trigger
    with pytest.raises(ContractError, match="policy version differs"):
        explain_notification(incident, notice, metric, scores, policy=replace(policy, recovery_observations=1))
    with pytest.raises(ContractError, match="first-report score is missing"):
        explain_notification(incident, notice, metric, scores[:1])


def test_additive_shares_use_onset_sample_and_conserve_multiple_member_days(additive):
    metric, incident, _, scores, window, parts = additive
    report = decompose_additive(incident, metric, scores, window=window, partitions=parts,
                                dimension="segment", partition_version="segment-v1")
    assert report.reference_sample_count == 2
    assert (report.scored_actual, report.scored_baseline, report.total_delta) == (250, 200, 50)
    assert report.historical_shares == {"north": 0.6, "south": 0.4, "__other__": 0.0}
    assert report.result.contributions == {"north": 50, "south": 0, "__other__": 0}
    assert report.result.checks["conserved"] and report.residual == 0
    assert len(report.evidence_ids) == 2


def test_unseen_event_group_goes_to_other_and_cannot_enter_top_k(additive):
    metric, incident, _, scores, window, parts = additive
    new = partition(scores[1].result.observation, {"north": 60, "south": 10, "new": 55})
    report = decompose_additive(incident, metric, scores, window=window, partitions=(*parts[:3], new),
                                dimension="segment", partition_version="segment-v1", top_k=1)
    assert report.historical_shares == {"north": 0.6, "__other__": 0.4}
    assert report.actual_by_group == {"north": 145, "__other__": 105}
    assert report.result.contributions == {"north": 25, "__other__": 25}


def test_future_partitions_and_other_entities_do_not_fill_missing_evidence(additive):
    metric, incident, _, scores, window, parts = additive
    current = scores[1].result.observation
    later = partition(current, {"north": 125}, available_at=window.evidence_cutoff + timedelta(hours=1))
    foreign = partition(replace(current, entity_id="market_b"), {"north": 125})
    options = dict(window=window, dimension="segment", partition_version="segment-v1")
    with pytest.raises(ContractError) as exc:
        decompose_additive(incident, metric, scores, partitions=(*parts[:-1], later, foreign), **options)
    assert exc.value.code is ErrorCode.INSUFFICIENT_ATTRIBUTION_EVIDENCE
    before = decompose_additive(incident, metric, scores, partitions=parts, **options)
    after = decompose_additive(incident, metric, scores, partitions=(*parts, later, foreign), **options)
    assert after == before
    options["window"] = replace(window, evidence_cutoff=later.available_at)
    revised = decompose_additive(incident, metric, scores, partitions=(*parts, later), **options)
    assert revised.actual_by_group["north"] == 210


def test_partition_reconciliation_and_reference_boundary_are_enforced(additive):
    metric, incident, _, scores, window, parts = additive
    with pytest.raises(ContractError, match="does not reconcile"):
        partition(scores[0].result.observation, {"north": 110, "overlap": 45})
    with pytest.raises(ContractError, match="by incident onset"):
        decompose_additive(incident, metric, scores,
                           window=replace(window, reference_end=window.event_end, event_start=window.event_end),
                           partitions=parts, dimension="segment", partition_version="segment-v1")
    with pytest.raises(ContractError, match="nonnegative"):
        signed = partition(parts[0].observation, {"north": 101, "south": -1})
        decompose_additive(incident, metric, scores, window=window, partitions=(signed, *parts[1:]),
                           dimension="segment", partition_version="segment-v1")


@pytest.mark.parametrize(("n0", "d0", "n1", "d1", "expected"), [
    (100, 10, 120, 8, (2.25, 2.75)),
    (100, 10, 0, 8, (-11.25, 1.25)),
    (0, 10, 120, 10, (12, 0)),
])
def test_ratio_uses_s4_components_and_conserves_even_with_zero_numerator(
    s5_inputs, n0, d0, n1, d1, expected,
):
    metrics, score = s5_inputs
    metric = metrics[1]
    ref = score(-7, 0, metric=metric, baseline=n0 / d0, volume=d0).result.observation
    raw = score(0, n1 / d1 - n0 / d0, metric=metric, baseline=n0 / d0, volume=d1, scaled_score=8)
    event = with_reference(raw, [ref], numerator_reference=n0, denominator_reference=d0)
    machine = IncidentMachine(metrics, AlertPolicy(confirmation=Confirmation(min_candidates=1)))
    notice, = machine.process(event).notifications
    incident, = machine.incidents
    moment = raw.result.observation.timestamp
    window = AttributionWindow(ref.timestamp, moment, moment, moment, notice.notified_at)
    report = decompose_ratio(incident, metric, event, window=window)
    assert tuple(report.result.contributions.values()) == pytest.approx(expected)
    assert report.total_delta == pytest.approx(n1 / d1 - n0 / d0)
    assert report.residual == pytest.approx(0)
    bad = replace(event, evidence=replace(event.evidence, denominator_reference=0))
    with pytest.raises(ContractError) as exc:
        decompose_ratio(incident, metric, bad, window=window)
    assert exc.value.code is ErrorCode.INVALID_DENOMINATOR


def test_retail_dimension_adapter_uses_s3_quantity_refund_and_entity_scope():
    config = load_config(ROOT / "configs/datasets/retail.yml")
    dataset = replace(config.dataset, source="tests/fixtures/s3_retail.csv",
                      entities=("all_markets", "United Kingdom", "France"))
    config = replace(config, dataset=dataset, retail=replace(config.retail, partial_dates=()))
    cutoff = datetime(2026, 1, 6, tzinfo=UTC)
    adapted = load_observations(config, cutoff)
    selected = tuple(row for row in adapted.observations
                     if row.metric_id == "positive_quantity_revenue_gbp" and row.entity_id != "France")
    parts = load_retail_partitions(config, selected, dimension="country", column="Country",
                                   partition_version="fixture-v1", as_of=cutoff)
    result = {part.observation.entity_id: part.values for part in parts}
    assert result["all_markets"] == {"United Kingdom": 50, "France": 35, "Iceland": -3}
    assert result["United Kingdom"] == {"United Kingdom": 50}



def test_delayed_reference_processing_cannot_change_reference_mix_at_onset(additive):
    metric, incident, _, scores, window, parts = additive
    onset = scores[0]
    observed = onset.evidence.reference_observations
    visible = (observed[0].available_at, onset.result.scored_at)
    adjusted = replace(onset, evidence=replace(onset.evidence, reference_visible_at=visible))
    rewritten_late = partition(parts[1].observation, {"north": 0, "south": 100})
    report = decompose_additive(incident, metric, (adjusted, *scores[1:]), window=window,
                                partitions=(parts[0], rewritten_late, *parts[2:]),
                                dimension="segment", partition_version="segment-v1")
    assert report.reference_sample_count == 1
    assert report.historical_shares["north"] == 0.6
