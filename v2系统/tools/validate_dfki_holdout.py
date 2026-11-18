"""Evaluate the frozen DFKI journal rankers on preregistered later batches."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import joblib

from compare_journal_models import _digest, _json, _read_json, _score
from metricpilot_v2 import journal_models as models
from metricpilot_v2.adapters.journal_batch import accounting_period, load_journal_batch
from metricpilot_v2.config import resolve_project_path
from metricpilot_v2.journal_features import build_journal_features
from metricpilot_v2.journal_labels import build_journal_labels


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "configs/risk_next/06_dfki_holdout_protocol.json"
DELIVERY = "data/processed/risk_next/dfki_4203_holdout"
FROZEN = "reports/risk_next/05_dfki_frozen"
REPORT = "reports/risk_next/06_dfki_holdout.json"
GROUP_FLAGS = ("carryover", "period_end_manual")
CRITERION = "candidate_total_confirmed_hits_strictly_greater_than_baseline"
WORST_BATCH_DEFINITION = "lowest_hits_per_100_reviews_then_earliest_as_of"


def _period_number(period):
    year, month = map(int, accounting_period(period).split("-"))
    return year * 12 + month


def _validated_batches(protocol, manifest):
    methods = (protocol["baseline"], protocol["candidate"], protocol["additional_comparator"])
    if (protocol["model_version"] != manifest["model_version"]
            or protocol["data_kind"] != manifest["protocol"]["data_kind"]
            or protocol["candidate"] != manifest["selected_candidate"]
            or protocol["baseline"] != "rules" or set(methods) != set(models.METHODS)):
        raise ValueError("protocol methods or version differ from the frozen comparison")
    primary = protocol["primary_budget"]
    secondary = protocol["secondary_budget"]
    if (type(primary) is not int or primary != manifest["operating_point"]["review_budget"]
            or type(secondary) is not int or not 0 < secondary < primary):
        raise ValueError("primary budget must match the frozen budget; secondary budget must be smaller")
    if (protocol["primary_criterion"] != CRITERION or protocol["worst_batch_definition"] != WORST_BATCH_DEFINITION
            or protocol["subgroups"] != [*GROUP_FLAGS, "finding_code"]):
        raise ValueError("registered outcome or subgroup definitions differ from the evaluator")
    models.snapshot_time(protocol["registered_at"], "registered_at")
    previous = models.snapshot_time(protocol["previous_as_of"], "previous_as_of")
    last_dev = manifest["development"][-1]
    if previous != models.snapshot_time(last_dev["as_of"], "development as_of"):
        raise ValueError("initial prior cutoff must be the final development cutoff")
    start = models.snapshot_time(manifest["protocol"]["holdout_starts_at"], "holdout_starts_at")
    labels_as_of = models.snapshot_time(protocol["labels_as_of"], "labels_as_of")
    prior_period = _period_number(last_dev["accounting_period"])
    batches, seen = [], set()
    for declared in protocol["batches"]:
        period = declared["period"]
        batch_id = declared["batch_id"]
        cutoff = models.snapshot_time(declared["as_of"], "as_of")
        if _period_number(period) != prior_period + 1 or batch_id in seen or not previous < cutoff <= labels_as_of:
            raise ValueError("holdout requires distinct, consecutive batches with increasing cutoffs")
        if (not batches and cutoff != start) or cutoff < start:
            raise ValueError("first scoring cutoff must match the frozen holdout start")
        batches.append({"batch_id": batch_id, "period": period, "as_of": cutoff, "previous_as_of": previous})
        seen.add(batch_id)
        previous, prior_period = cutoff, _period_number(period)
    if not batches:
        raise ValueError("no holdout batches registered")
    return batches, labels_as_of


def _accepted_import(delivery, batch, *, for_features):
    result = load_journal_batch(delivery, **batch, for_features=for_features)
    quality = result["quality_report"]
    if quality["import_status"] != "accepted":
        raise ValueError(f"rejected batch {batch['batch_id']}: {quality['issue_examples']}")
    sources = {name: record.get("sha256") for name, record in quality["sources"].items()}
    return result, sources


def _score_before_labels(delivery, frozen, batches, final_development_as_of, model_version):
    scored, keys_seen = [], set()
    delivery_hashes = None
    for batch in batches:
        imported, source_hashes = _accepted_import(delivery, batch, for_features=True)
        if delivery_hashes is not None and source_hashes != delivery_hashes:
            raise ValueError("business delivery changed during holdout scoring")
        delivery_hashes = source_hashes
        snapshot = build_journal_features(imported)
        ranking = _score(frozen, snapshot, "all", models, joblib)
        if ranking["model_version"] != model_version:
            raise ValueError("model changed during holdout scoring")
        features = {tuple(row["journal_key"]): row for row in snapshot["features"]}
        if keys_seen.intersection(features):
            raise ValueError("a journal occurs in multiple holdout batches")
        if any(row["carryover"] and row["ready_at"] <= final_development_as_of for row in features.values()):
            raise ValueError("holdout carryover journal was available by the development cutoff")
        keys_seen.update(features)
        scored.append({"batch_spec": batch, "batch": snapshot["batch"], "features": features,
                       "rankings": ranking["rankings"]})
    return scored, delivery_hashes


def _add_labels(delivery, scored, business_hashes, labels_as_of):
    label_hashes = None
    for cohort in scored:
        imported, sources = _accepted_import(delivery, cohort["batch_spec"], for_features=False)
        if (any(sources[name] != digest for name, digest in business_hashes.items())
                or (label_hashes is not None and sources != label_hashes)):
            raise ValueError("delivery changed between scoring and evaluation")
        label_hashes = sources
        snapshot = build_journal_labels(imported, labels_as_of=labels_as_of)
        cohort["labels"] = models.pair_labels(cohort["features"], cohort, snapshot, labels_as_of)
        cohort["label_snapshot_id"] = snapshot["batch"]["snapshot_id"]
    return label_hashes


def _differences(labels, chosen, protocol):
    positives = {key for key, row in labels.items() if row["target"] == 1}
    candidate_hits = positives & chosen[protocol["candidate"]]
    baseline_hits = positives & chosen[protocol["baseline"]]
    return {"net_confirmed_hits": len(candidate_hits) - len(baseline_hits),
            "candidate_only_confirmed_hits": len(candidate_hits - baseline_hits),
            "baseline_only_confirmed_hits": len(baseline_hits - candidate_hits),
            "shared_confirmed_hits": len(candidate_hits & baseline_hits)}


def _evaluate_budget(scored, budget, protocol, impact_thresholds):
    all_labels = {key: row for cohort in scored for key, row in cohort["labels"].items()}
    all_selected = {method: set() for method in models.METHODS}
    batches = []
    for cohort in scored:
        selections, metrics = {}, {}
        labels = cohort["labels"]
        for method, rank in cohort["rankings"].items():
            picked = rank["rows"][:budget]
            selections[method] = {tuple(row["journal_key"]) for row in picked}
            all_selected[method].update(selections[method])
            metrics[method] = models.review_metrics(labels, selections[method], impact_thresholds)
            metrics[method]["cutoff_score"] = picked[-1]["score"] if picked else None
        batches.append({"batch": cohort["batch"], "label_snapshot_id": cohort["label_snapshot_id"],
                        "label_status_counts": dict(Counter(row["review_status"] for row in labels.values())),
                        "metrics": metrics, "difference_vs_rule": _differences(labels, selections, protocol)})
    worst_batches = {}
    for method in models.METHODS:
        worst = min((batch for batch in batches if batch["metrics"][method]["reviews"]),
                    key=lambda item: (item["metrics"][method]["hits_per_100_reviews"], item["batch"]["as_of"]),
                    default=None)
        worst_batches[method] = {"batch": worst["batch"], "metrics": worst["metrics"][method]} if worst else None
    return {
        "requested_budget_per_batch": budget, "batches": batches, "worst_batches": worst_batches,
        "overall": {method: models.review_metrics(all_labels, keys, impact_thresholds)
                    for method, keys in all_selected.items()},
        "difference_vs_rule": _differences(all_labels, all_selected, protocol),
    }, all_selected


def _subgroups(scored, selections, impact_thresholds):
    flags = {name: defaultdict(dict) for name in GROUP_FLAGS}
    findings = defaultdict(set)
    for cohort in scored:
        for key, row in cohort["features"].items():
            label = cohort["labels"][key]
            flags["carryover"][str(row["carryover"]).lower()][key] = label
            flags["period_end_manual"][str(row["values"]["period_end_manual"]).lower()][key] = label
            if label["target"] == 1:
                findings[label["finding_code"] or "unclassified"].add(key)
    groups = {name: {value: {method: models.review_metrics(labels, picked & labels.keys(), impact_thresholds)
                             for method, picked in selections.items()}
                     for value, labels in sorted(values.items())} for name, values in flags.items()}
    groups["finding_code"] = {code: {"known_positives": len(keys),
                                    "hits": {method: len(keys & picked) for method, picked in selections.items()},
                                    "missed": {method: len(keys - picked) for method, picked in selections.items()}}
                              for code, keys in sorted(findings.items())}
    return groups


def evaluate(delivery, frozen, protocol, protocol_sha256):
    registered_manifest = (frozen / "frozen.json").read_bytes()
    if sha256(registered_manifest).hexdigest() != protocol["frozen_manifest_sha256"]:
        raise ValueError("frozen manifest digest differs from registration")
    manifest = json.loads(registered_manifest)
    batches, labels_as_of = _validated_batches(protocol, manifest)
    source_quality = _read_json(delivery / "source_quality.json")
    if (source_quality["source_doi"] != protocol["source_doi"] or source_quality["source_md5"] != protocol["source_md5"]
            or source_quality["through_posting_period"] != batches[-1]["period"]):
        raise ValueError("source or final posting period differs from registration")
    scored, business_hashes = _score_before_labels(delivery, frozen, batches, batches[0]["previous_as_of"],
                                                   protocol["model_version"])
    source_hashes = _add_labels(delivery, scored, business_hashes, labels_as_of)
    impact = manifest["protocol"]["high_impact_thresholds"]
    primary, primary_selected = _evaluate_budget(scored, protocol["primary_budget"], protocol, impact)
    secondary, _ = _evaluate_budget(scored, protocol["secondary_budget"], protocol, impact)
    labels = [row for cohort in scored for row in cohort["labels"].values()]
    return {
        "registration": protocol, "protocol_sha256": protocol_sha256,
        "model_sha256": manifest["model_sha256"], "rule_version": manifest["protocol"]["rule"]["version"],
        "operating_point": manifest["operating_point"],
        "source_hashes": source_hashes, "source_quality": source_quality,
        "scored_journals": len(labels), "label_status_counts": dict(Counter(row["review_status"] for row in labels)),
        "carryovers": sum(row["carryover"] for cohort in scored for row in cohort["features"].values()),
        "high_impact_thresholds": impact, "high_impact_assessable": any(
            row["target"] == 1 and row["impact_amount"] is not None and row["impact_currency"] in impact
            for row in labels),
        "primary_criterion_met": primary["difference_vs_rule"]["net_confirmed_hits"] > 0,
        "primary": primary, "secondary": secondary,
        "primary_subgroups": _subgroups(scored, primary_selected, impact),
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--input", default=DELIVERY)
    parser.add_argument("--protocol", default=PROTOCOL)
    parser.add_argument("--frozen", default=FROZEN)
    parser.add_argument("--output", default=REPORT)
    args = parser.parse_args()
    try:
        protocol_path = resolve_project_path(ROOT, args.protocol, "protocol")
        delivery = resolve_project_path(ROOT, args.input, "input")
        frozen = resolve_project_path(ROOT, args.frozen, "frozen")
        output = resolve_project_path(ROOT, args.output, "output")
        registration = protocol_path.read_bytes()
        result = evaluate(delivery, frozen, json.loads(registration), sha256(registration).hexdigest())
        output.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=output.parent) as temporary:
            pending = Path(temporary) / "holdout.json"
            pending.write_text(_json(result), encoding="utf-8")
            try:
                output.hardlink_to(pending)
            except FileExistsError:
                if _digest(output) != _digest(pending):
                    raise ValueError(f"existing report differs: {output}") from None
    except (ValueError, TypeError, KeyError, OSError) as exc:
        parser.error(str(exc))
    print(_json({"report": args.output, "scored_journals": result["scored_journals"],
                 "primary_criterion_met": result["primary_criterion_met"]}), end="")


if __name__ == "__main__":
    main()
