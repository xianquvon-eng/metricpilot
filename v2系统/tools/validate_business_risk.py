"""Select business risk alerts on development days, then score the locked holdout."""

from argparse import ArgumentParser
from collections import defaultdict
import csv
from datetime import date
from math import ceil
from zoneinfo import ZoneInfo

from metricpilot_v2.adapters.csv_series import load_replay
from metricpilot_v2.artifacts import code_state, write_json
from metricpilot_v2.config import CsvFormat, EngineConfig, load_config
from metricpilot_v2.contracts import DatasetSpec, MetricSpec
from metricpilot_v2.pipeline import ReplayPlan, replay, source_digest
from metricpilot_v2.policies import load_alert_policy
from metricpilot_v2.quality import day_start

from tools.prepare_business_risk import DAY, PROTOCOL, ROOT, features_path, outcomes_path, path_in, raw_path, read_json


DEVELOPMENT = ROOT / "docs/BUSINESS_RISK_DEVELOPMENT.json"
REPORTS = "reports/business_risk"
S8_REGISTRATION = ROOT / "configs/confirmation/s8_protocol.json"
S8_FREEZE = ROOT / "docs/S8_CONFIRMATION_FREEZE.json"
MODES = ("volume_change", "behavior_change", "behavior_level")


def engine(name, spec, baseline):
    dataset = DatasetSpec(
        dataset_id=name, source=features_path(name).relative_to(ROOT).as_posix(),
        input_type="aggregated_csv", timezone=spec["timezone"], frequency="1D", availability="next_local_day",
        entities=tuple(spec["entities"]), field_mapping={"timestamp": "date", "entity_id": "entity",
                                                       "volume": "volume", "events": "signal", "base": "signal_base"},
    )
    metrics = (
        MetricSpec("volume", "record", "additive", "sum", "both", "neutral", minimum=0),
        MetricSpec("behavior_share", "ratio", "ratio", "ratio_of_sums", "up", "higher_is_worse",
                   numerator="events", denominator="base", minimum=0, maximum=1),
    )
    return EngineConfig(dataset, metrics, baseline, f"{REPORTS}/{name}", ROOT, csv_format=CsvFormat(layout="wide"))


def frozen_inputs(registration):
    s8 = read_json(S8_REGISTRATION)
    freeze = read_json(S8_FREEZE)
    policy = ROOT / s8["candidate"]["alert_policy"]
    reference = ROOT / s8["confirmation_sources"]["cta_daily_boardings"]["config"]
    package = code_state(ROOT)["package_source_sha256"]
    if package != freeze["package_source_sha256"]:
        raise ValueError("business validation expects the frozen S8 detector code")
    for file in (policy, reference):
        if source_digest(file) != freeze["files"][str(file.relative_to(ROOT))]:
            raise ValueError(f"{file.name} differs from the S8 snapshot")
    files = [PROTOCOL, policy, reference, S8_REGISTRATION, S8_FREEZE, ROOT / "pyproject.toml", ROOT / "uv.lock"]
    files.extend(ROOT / "tools" / name for name in (
        "prepare_cross_dataset.py", "prepare_business_risk.py", "validate_business_risk.py",
    ))
    for name, spec in registration["datasets"].items():
        files.extend((raw_path(spec), features_path(name), outcomes_path(name)))
    manifest = {"version": registration["version"], "package_source_sha256": package,
                "files": {str(file.relative_to(ROOT)): source_digest(file) for file in sorted(files)}}
    return manifest, load_config(reference).baseline, load_alert_policy(policy)


def rate_rows(name, start, end, minimum, delay, available_by):
    outcome_rates = {}
    seen = set()
    with outcomes_path(name).open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["date"])
            if not (start <= day <= end and day + delay * DAY <= available_by):
                continue
            count, events = int(row["labeled"]), int(row["events"])
            key = (day, row["entity"])
            if not 0 <= events <= count or key in seen:
                raise ValueError("inconsistent or duplicate business outcome counts")
            seen.add(key)
            if count >= minimum:
                outcome_rates[key] = events / count
    return outcome_rates


def quantile(values, level):
    return sorted(values)[ceil(level * len(values)) - 1]


def per_cohort_cutoffs(values, level, minimum_days):
    by_cohort = defaultdict(list)
    for (_, cohort), value in values.items():
        by_cohort[cohort].append(value)
    return {cohort: quantile(sample, level) for cohort, sample in sorted(by_cohort.items()) if len(sample) >= minimum_days}


def positive_days(rates, cutoffs):
    return {key: rate > cutoffs[key[1]] for key, rate in rates.items() if key[1] in cutoffs}


def signals(config, spec, policy, last_day, file_hash, minimum):
    fit, cal, dev = (date.fromisoformat(spec[key])
                     for key in ("fit_start", "calibration_start", "development_start"))
    zone = ZoneInfo(config.dataset.timezone)
    plan = ReplayPlan(day_start(last_day + DAY, zone), fit, cal, dev, dev, last_day, "business_risk")
    _, stream = load_replay(config, plan.as_of, start=fit, end=last_day)
    scored = replay(config, stream, plan=plan, policy=policy, data_version=file_hash)
    by_key = {(item.evidence.business_date, item.result.observation.entity_id, item.result.observation.metric_id): item
              for item in scored.scores}
    candidates = {mode: {} for mode in MODES}
    for (day, cohort, metric), item in by_key.items():
        count = by_key[day, cohort, "volume"].result.observation.value
        if count is None or count < minimum:
            continue
        obs = item.result.observation
        if metric == "behavior_share" and obs.value is not None:
            candidates["behavior_level"][day, cohort] = obs.value
        if item.result.valid:
            mode = "volume_change" if metric == "volume" else "behavior_change"
            candidates[mode][day, cohort] = item.result.score * (-1 if item.result.direction.value == "down" else 1)
    first_reports = {(notice.evidence_timestamp.astimezone(zone).date(), notice.scope[1])
                     for notice in scored.events.notifications if notice.direction.value == "up"}
    return candidates, first_reports


def alert_days(scores, thresholds):
    return {key for key, score in scores.items() if key[1] in thresholds and score > thresholds[key[1]]}


def performance(labels, alerts):
    tp = sum(positive and key in alerts for key, positive in labels.items())
    fp = sum(not positive and key in alerts for key, positive in labels.items())
    positives = sum(labels.values())
    fn = positives - tp
    issued = len(alerts)
    return {
        "days": len(labels), "positive_days": positives, "tp": tp, "fp": fp, "fn": fn,
        "unlabeled_alert_days": issued - tp - fp,
        "precision": tp / (tp + fp) if tp + fp else None, "recall": tp / positives if positives else None,
        "alert_rate_on_labeled_days": (tp + fp) / len(labels) if labels else None,
        "f0_5": 5 * tp / (5 * tp + fn + 4 * fp) if positives or fp else None,
    }


def selection(name, spec, experiment, config, policy, digest):
    fit, dev, test = (date.fromisoformat(spec[key]) for key in ("fit_start", "development_start", "test_start"))
    delay, minimum = spec["outcome_delay_days"], experiment["min_daily_records"]
    first_reference_day = dev - (delay + experiment["outcome_reference_calendar_days"] - 1) * DAY
    history = rate_rows(name, max(fit, first_reference_day), dev - DAY, minimum, delay, dev)
    label_cutoffs = per_cohort_cutoffs(history, experiment["risk_label_quantile"], minimum_days=30)
    development = rate_rows(name, dev, test - DAY, minimum, delay, test)
    labels = positive_days(development, label_cutoffs)
    if not labels or not any(labels.values()):
        raise ValueError(f"{name}: no positive development labels available by the test start")
    scores, _ = signals(config, spec, policy, test - DAY, digest, minimum)
    trials = []
    for mode, values in scores.items():
        # Estimate the score cutoffs from available inputs. Select the mode and
        # quantile using only outcomes already mature before holdout starts.
        for level in experiment["alert_reference_quantiles"]:
            cutoffs = per_cohort_cutoffs(values, level, minimum_days=30)
            alerts = alert_days(values, cutoffs)
            workload = len(alerts) / len(values) if values else 0
            trials.append({"mode": mode, "reference_quantile": level, "score_cutoffs": cutoffs,
                           "development_input_alert_rate": workload, **performance(labels, alerts)})
    feasible = [trial for trial in trials if trial["development_input_alert_rate"] <= experiment["development_max_alert_rate"]]
    if not feasible:
        raise ValueError(f"{name}: no development candidate meets the registered workload constraint")
    chosen = max(feasible, key=lambda trial: (trial["f0_5"] or 0, trial["precision"] or 0,
                                               -trial["development_input_alert_rate"]))
    return {"label_cutoffs": label_cutoffs, "selected": chosen, "trials": trials}


def confirm(name, spec, experiment, config, policy, digest, lock):
    start, end = map(date.fromisoformat, (spec["test_start"], spec["test_end"]))
    delay, minimum = spec["outcome_delay_days"], experiment["min_daily_records"]
    rates = rate_rows(name, start, end, minimum, delay, end + delay * DAY)
    labels = positive_days(rates, lock["label_cutoffs"])
    scores, primary = signals(config, spec, policy, end, digest, minimum)
    choice = lock["selected"]
    predictions = {
        "frozen_s8": primary,
        "volume_change": alert_days(scores["volume_change"], next(
            trial["score_cutoffs"] for trial in lock["trials"]
            if trial["mode"] == "volume_change" and trial["reference_quantile"] == choice["reference_quantile"]
        )),
        "selected": alert_days(scores[choice["mode"]], choice["score_cutoffs"]),
    }
    predictions = {mode: {key for key in alerts if start <= key[0] <= end} for mode, alerts in predictions.items()}
    comparison = {mode: performance(labels, pred) for mode, pred in predictions.items()}
    by_cohort = {cohort: {mode: performance(
        {key: truth for key, truth in labels.items() if key[1] == cohort}, {key for key in pred if key[1] == cohort}
    ) for mode, pred in predictions.items()} for cohort in spec["entities"]}
    result, target = comparison["selected"], experiment["test_targets"]
    checks = {
        "sample_size": result["positive_days"] >= target["min_positive_days"],
        "precision": (result["precision"] or 0) >= target["precision"],
        "recall": (result["recall"] or 0) >= target["recall"],
        "workload": result["alert_rate_on_labeled_days"] is not None and result["alert_rate_on_labeled_days"] <= target["alert_rate"],
    }
    detail = [{"date": day, "cohort": cohort, "outcome_rate": rates.get((day, cohort)),
               "high_risk_label": labels.get((day, cohort)),
               "alerts": {mode: (day, cohort) in predicted for mode, predicted in predictions.items()},
               "signals": {mode: values.get((day, cohort)) for mode, values in scores.items()}}
              for cohort in spec["entities"] for offset in range((end - start).days + 1) for day in (start + offset * DAY,)]
    details_file = path_in(REPORTS, f"{name}_holdout.json")
    details_file.parent.mkdir(parents=True, exist_ok=True)
    write_json(details_file, detail)
    return {"test_start": start, "test_end": end, "outcome_days_above_minimum": len(rates), "selection": choice,
            "comparison": comparison, "by_cohort": by_cohort, "target_checks": checks,
            "meets_experimental_targets": all(checks.values())}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("develop", "confirm"))
    args = parser.parse_args()
    experiment = read_json(PROTOCOL)
    manifest, baseline, policy = frozen_inputs(experiment)
    data = experiment["datasets"]
    configs = {name: engine(name, spec, baseline) for name, spec in data.items()}
    hashes = {name: manifest["files"][config.dataset.source] for name, config in configs.items()}
    if args.command == "develop":
        result = {"manifest": manifest, "datasets": {
            name: selection(name, spec, experiment, configs[name], policy, hashes[name]) for name, spec in data.items()
        }}
        if DEVELOPMENT.exists():
            if read_json(DEVELOPMENT) != result:
                raise ValueError("development lock differs from the deterministic result")
        else:
            write_json(DEVELOPMENT, result)
        print(f"Development locked: {DEVELOPMENT.relative_to(ROOT)}")
        return
    if not DEVELOPMENT.exists():
        parser.error("run develop before opening the holdout")
    lock = read_json(DEVELOPMENT)
    if manifest != lock["manifest"]:
        raise ValueError("inputs or implementation differ from the development lock")
    results = {name: confirm(name, spec, experiment, configs[name], policy, hashes[name], lock["datasets"][name])
               for name, spec in data.items()}
    summary = path_in(REPORTS, "summary.json")
    write_json(summary, {"version": experiment["version"], "development_lock_sha256": source_digest(DEVELOPMENT),
                         "targets": experiment["test_targets"], "datasets": results})
    print(f"Holdout report: {summary.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
