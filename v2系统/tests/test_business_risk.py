from datetime import date

from tools import validate_business_risk as validation
from tools.prepare_business_risk import aggregate


def test_label_delay_excludes_immature_outcomes_at_temporal_cutoff(monkeypatch, tmp_path):
    outcomes = tmp_path / "outcomes.csv"
    outcomes.write_text(
        "date,entity,labeled,events\n2024-01-01,Ads,40,8\n2024-01-02,Ads,40,9\n2024-01-01,SEO,29,8\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(validation, "outcomes_path", lambda _: outcomes)
    first, second = date(2024, 1, 1), date(2024, 1, 2)
    actual = validation.rate_rows("demo", first, second, minimum=30, delay=30, available_by=date(2024, 1, 31))
    assert actual == {(first, "Ads"): 0.2}


def test_outcomes_do_not_change_visible_feature_counts():
    day = date(2024, 1, 1)
    first = [(day, "Ads", True, 1), (day, "Ads", False, 0)]
    second = [(day, "Ads", True, None), (day, "Ads", False, 1)]
    feature_a, outcomes_a = aggregate(first, ("Ads",), day, day)
    feature_b, outcomes_b = aggregate(second, ("Ads",), day, day)
    assert feature_a == feature_b == {(day, "Ads"): {"volume": 2, "signal": 1}}
    assert outcomes_a[day, "Ads"]["labeled"] == 2
    assert outcomes_b[day, "Ads"]["labeled"] == 1


def test_unadjudicated_alerts_remain_visible_without_counting_as_false_positives():
    day = date(2024, 1, 1)
    result = validation.performance({(day, "Ads"): True, (day, "SEO"): False}, {(day, "Ads"), (day, "Direct")})
    assert result["precision"] == result["recall"] == 1
    assert result["unlabeled_alert_days"] == 1
