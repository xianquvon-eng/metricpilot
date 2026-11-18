"""Develop, freeze, or run equal-budget rankings for three journal review methods."""

from argparse import ArgumentParser
from collections import Counter
from datetime import datetime
from decimal import Decimal, DecimalException
from hashlib import file_digest, sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "configs/risk_next/05_demo_protocol.json"
DELIVERY = ".cache/risk_next/05_demo_input"
FROZEN = "reports/risk_next/05_frozen"
DEPENDENCIES = ("numpy", "scipy", "scikit-learn", "joblib", "threadpoolctl")
FROZEN_SCHEMA = 1


def _json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False, default=_json_value) + "\n"


def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_protocol(protocol, accounting_period, models):
    budget = protocol["review_budget"]
    if not protocol["version"] or protocol["data_kind"] not in {"synthetic", "business"}:
        raise ValueError("protocol requires a version and data_kind synthetic or business")
    if type(budget) is not int or budget < 0:
        raise ValueError("review_budget must be a nonnegative integer")
    for currency, value in protocol["high_impact_thresholds"].items():
        threshold = Decimal(value)
        if not re.fullmatch(r"[A-Z]{3}", currency) or not threshold.is_finite() or threshold <= 0:
            raise ValueError("high impact thresholds require currency codes and positive amounts")
    rule = protocol["rule"]
    weights = rule["weights"]
    deviation = Decimal(rule["large_amount_deviation"])
    if (not rule["version"] or not rule["source"] or set(weights) != set(models.RULE_TERMS)
            or any(type(weight) is not int or weight < 0 for weight in weights.values())
            or not deviation.is_finite() or deviation < 0
            or not isinstance(rule["approval_exception_results"], list)
            or any(not isinstance(item, str) or not item for item in rule["approval_exception_results"])):
        raise ValueError("invalid rule version, source, weights, amount deviation or approval results")

    train_batches = protocol["training"]
    dev_batches = protocol["development"]
    if not train_batches or not dev_batches:
        raise ValueError("training and development each require at least one batch")
    batches = train_batches + dev_batches
    ids = [batch["batch_id"] for batch in batches]
    periods = [accounting_period(batch["period"]) for batch in batches]
    cutoffs = [models.snapshot_time(batch["as_of"], "as_of") for batch in batches]
    if (not all(isinstance(batch_id, str) and batch_id.strip() for batch_id in ids) or len(set(ids)) != len(ids)
            or periods != sorted(set(periods)) or cutoffs != sorted(set(cutoffs))):
        raise ValueError("batches require unique IDs, strictly increasing periods and scoring cutoffs")
    train_labels_at = models.snapshot_time(protocol["training_labels_as_of"], "training_labels_as_of")
    dev_labels_at = models.snapshot_time(protocol["development_labels_as_of"], "development_labels_as_of")
    holdout = models.snapshot_time(protocol["holdout_starts_at"], "holdout_starts_at")
    split = len(train_batches)
    if not cutoffs[split - 1] <= train_labels_at < cutoffs[split] <= cutoffs[-1] <= dev_labels_at < holdout:
        raise ValueError("expected training scores <= training label cutoff < development scores <= development label cutoff < holdout")
    return cutoffs, split, train_labels_at, dev_labels_at


def _load_cohorts(delivery, protocol, models):
    from metricpilot_v2.adapters.journal_batch import accounting_period, load_journal_batch
    from metricpilot_v2.journal_features import build_journal_features
    from metricpilot_v2.journal_labels import build_journal_labels

    cutoffs, split, train_labels_at, dev_labels_at = _validate_protocol(protocol, accounting_period, models)
    cohorts = []
    definition = None
    seen = set()
    delivery_ids = None
    for index, batch in enumerate(protocol["training"] + protocol["development"]):
        kwargs = {"batch_id": batch["batch_id"], "period": batch["period"], "as_of": cutoffs[index],
                  "previous_as_of": cutoffs[index - 1] if index else None}
        label_cutoff = train_labels_at if index < split else dev_labels_at
        feature_import = load_journal_batch(delivery, **kwargs, for_features=True)
        label_import = load_journal_batch(delivery, **kwargs)
        for source in (feature_import, label_import):
            quality = source["quality_report"]
            if quality["import_status"] != "accepted":
                raise ValueError(f"rejected delivery for {batch['batch_id']}: {quality['issue_examples']}")
        feature_sources = feature_import["quality_report"]["sources"]
        label_sources = label_import["quality_report"]["sources"]
        current_ids = (feature_import["batch"]["snapshot_id"], label_import["batch"]["snapshot_id"])
        if (any(source.get("sha256") != label_sources[name].get("sha256") for name, source in feature_sources.items())
                or (delivery_ids is not None and current_ids != delivery_ids)):
            raise ValueError("delivery changed while preparing scoring cohorts")
        delivery_ids = current_ids
        snapshot = build_journal_features(feature_import)
        label_snapshot = build_journal_labels(label_import, labels_as_of=label_cutoff)
        features = models.index_features(snapshot)
        labels = models.pair_labels(features, snapshot, label_snapshot, label_cutoff)
        if seen.intersection(features):
            raise ValueError("one or more journals recur across scoring batches")
        seen.update(features)
        definition = {"feature_version": snapshot["feature_version"], "definition": snapshot["definition"]}
        cohorts.append({"snapshot": snapshot["batch"], "features": features, "labels": labels,
                        "label_snapshot_id": label_snapshot["batch"]["snapshot_id"],
                        "labels_as_of": label_cutoff})
    return cohorts[:split], cohorts[split:], definition


def _flatten(cohorts, field):
    return {key: row for cohort in cohorts for key, row in cohort[field].items()}


def _provenance(cohorts):
    return [{**cohort["snapshot"], "label_snapshot_id": cohort["label_snapshot_id"],
             "labels_as_of": cohort["labels_as_of"], "candidates": len(cohort["features"]),
             "label_status_counts": dict(sorted(Counter(row["review_status"] for row in cohort["labels"].values()).items()))}
            for cohort in cohorts]


def _comparison(cohorts, protocol, models, predict):
    selections = set()
    batches = []
    thresholds = protocol["high_impact_thresholds"]
    budget = protocol["review_budget"]
    for cohort in cohorts:
        ranking = models.rank_journals(predict(cohort["features"]), budget)
        picked = {row["journal_key"] for row in ranking["rows"] if row["selected"]}
        selections.update(picked)
        batches.append({"batch_id": cohort["snapshot"]["batch_id"], "as_of": cohort["snapshot"]["as_of"],
                        "cutoff_score": ranking["cutoff_score"],
                        "metrics": models.review_metrics(cohort["labels"], picked, thresholds),
                        "selected_journal_keys": [row["journal_key"] for row in ranking["rows"] if row["selected"]]})
    return {"overall": models.review_metrics(_flatten(cohorts, "labels"), selections, thresholds), "batches": batches}


def _selection_key(result):
    metrics = result["overall"]
    return (metrics["hits"], sum(row["hits"] for row in metrics["high_impact_by_currency"].values()),
            -(metrics["selected_pending"] + metrics["selected_unreviewed"]))


def _develop(delivery, protocol, models):
    train, development, contract = _load_cohorts(delivery, protocol, models)
    training = _flatten(train, "features")
    targets = {key: row["target"] for key, row in _flatten(train, "labels").items() if row["target"] is not None}
    if not any(row["target"] == 1 for row in _flatten(development, "labels").values()):
        raise ValueError("development requires observable confirmed issues for model selection")
    comparisons = {"rules": _comparison(development, protocol, models,
                                        lambda features: models.rule_scores(features, protocol["rule"]))}
    trials, variants, fitted = {}, {}, {}
    for algorithm in models.ALGORITHMS:
        results, models_by_set = {}, {}
        for feature_set in models.FEATURE_SETS:
            estimator = models.fit_journal_model(algorithm, feature_set, training, targets)
            models_by_set[feature_set] = estimator
            results[feature_set] = _comparison(development, protocol, models,
                                              lambda features: models.model_scores(features, feature_set, estimator))
        choice = max(results, key=lambda name: _selection_key(results[name]))
        trials[algorithm] = results
        variants[algorithm] = {"feature_set": choice, "encoded_features": models.FEATURE_SETS[choice],
                               "parameters": models.MODEL_PARAMETERS[algorithm]}
        fitted[algorithm] = models_by_set[choice]
        comparisons[algorithm] = results[choice]
    selected = max(models.ALGORITHMS, key=lambda name: _selection_key(comparisons[name]))
    development_leader = max(models.METHODS, key=lambda name: _selection_key(comparisons[name]))
    source_root = Path(models.__file__).parent
    source_files = ("adapters/journal_batch.py", "journal_features.py", "journal_labels.py", "journal_models.py")
    manifest = {
        "schema_version": FROZEN_SCHEMA, "protocol": protocol, "feature_contract": contract,
        "trained_models": variants, "selected_candidate": selected, "development_leader": development_leader,
        "operating_point": {"strategy": "top_k_per_batch", "review_budget": protocol["review_budget"],
                            "tie_break": models.TIE_BREAK},
        "selection_order": ["hits", "high_impact_hits", "fewer_selected_undecided", "candidate_order"],
        "candidate_order": {"methods": models.METHODS, "feature_sets": tuple(models.FEATURE_SETS)},
        "training": _provenance(train), "development": _provenance(development),
        "training_examples": {"positive": sum(targets.values()), "normal": len(targets) - sum(targets.values())},
        "dependencies": {name: version(name) for name in DEPENDENCIES},
        "source_sha256": {**{name: _digest(source_root / name) for name in source_files},
                          Path(__file__).name: _digest(Path(__file__))},
    }
    report = {"data_kind": protocol["data_kind"], "selected_candidate": selected,
              "development_leader": development_leader, "requested_budget_per_batch": protocol["review_budget"],
              "comparison": comparisons, "candidate_trials": trials}
    return fitted, manifest, report


def _model_version(manifest):
    contents = {key: value for key, value in manifest.items() if key != "model_version"}
    return f"journal-v1-{sha256(_json(contents).encode()).hexdigest()}"


def _publish(output, fitted, manifest, report, joblib):
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staging = Path(temporary) / "frozen"
        staging.mkdir()
        joblib.dump(fitted, staging / "models.joblib")
        manifest["model_sha256"] = _digest(staging / "models.joblib")
        manifest["model_version"] = _model_version(manifest)
        report["model_version"] = manifest["model_version"]
        (staging / "frozen.json").write_text(_json(manifest), encoding="utf-8")
        (staging / "development.json").write_text(_json(report), encoding="utf-8")
        if not output.exists():
            try:
                staging.rename(output)
                return
            except OSError:
                if not output.is_dir():
                    raise
        if any(not (output / path.name).is_file() or _digest(output / path.name) != _digest(path)
               for path in staging.iterdir()):
            raise ValueError(f"frozen result already exists with different contents: {output}")


def _score(directory, snapshot, requested, models, joblib):
    manifest = _read_json(directory / "frozen.json")
    if manifest["schema_version"] != FROZEN_SCHEMA or manifest["model_version"] != _model_version(manifest):
        raise ValueError("invalid frozen model manifest")
    contract = {field: snapshot[field] for field in ("feature_version", "definition")}
    if contract != manifest["feature_contract"]:
        raise ValueError("feature snapshot does not match the frozen feature contract")
    protocol = manifest["protocol"]
    if models.batch_identity(snapshot["batch"])[2] < models.snapshot_time(
            protocol["development_labels_as_of"], "development_labels_as_of"):
        raise ValueError("scoring cutoff predates the frozen model selection cutoff")
    features = models.index_features(snapshot)
    methods = models.METHODS if requested == "all" else (requested,)
    fitted = {}
    if any(method in models.ALGORITHMS for method in methods):
        if manifest["dependencies"] != {name: version(name) for name in DEPENDENCIES}:
            raise ValueError("runtime package versions differ from the frozen versions")
        artifact = directory / "models.joblib"
        if _digest(artifact) != manifest["model_sha256"]:
            raise ValueError("frozen model file digest does not match the manifest")
        fitted = joblib.load(artifact)
    rankings = {}
    for method in methods:
        if method == "rules":
            scores = models.rule_scores(features, protocol["rule"])
        else:
            kind = manifest["trained_models"][method]["feature_set"]
            scores = models.model_scores(features, kind, fitted[method])
        rankings[method] = models.rank_journals(scores, manifest["operating_point"]["review_budget"])
    return {"data_kind": protocol["data_kind"], "batch": snapshot["batch"], "model_version": manifest["model_version"],
            "operating_point": manifest["operating_point"], "rankings": rankings}


def main():
    parser = ArgumentParser(description=__doc__)
    try:
        import joblib
        from metricpilot_v2 import journal_models as models
        from metricpilot_v2.config import resolve_project_path
    except ModuleNotFoundError as exc:
        parser.error(f"{exc}. Run with uv run --frozen --extra journal-models from the v2 project.")
    commands = parser.add_subparsers(dest="command", required=True)
    develop = commands.add_parser("develop", help="fit candidates and freeze the development results")
    develop.add_argument("--input", default=DELIVERY)
    develop.add_argument("--protocol", default=PROTOCOL)
    develop.add_argument("--output", default=FROZEN)
    score = commands.add_parser("score", help="rank one unlabeled task 04 feature snapshot")
    score.add_argument("--features", required=True)
    score.add_argument("--frozen", default=FROZEN)
    score.add_argument("--method", choices=("all", *models.METHODS), default="all")
    args = parser.parse_args()
    try:
        if args.command == "develop":
            protocol = _read_json(resolve_project_path(ROOT, args.protocol, "protocol"))
            delivery = resolve_project_path(ROOT, args.input, "input")
            output = resolve_project_path(ROOT, args.output, "output")
            fitted, manifest, report = _develop(delivery, protocol, models)
            _publish(output, fitted, manifest, report, joblib)
            result = {"model_version": manifest["model_version"], "selected_candidate": manifest["selected_candidate"],
                      "frozen": args.output}
        else:
            snapshot = _read_json(resolve_project_path(ROOT, args.features, "features"))
            directory = resolve_project_path(ROOT, args.frozen, "frozen")
            result = _score(directory, snapshot, args.method, models, joblib)
    except (ValueError, KeyError, TypeError, DecimalException, OSError) as exc:
        parser.error(str(exc))
    sys.stdout.write(_json(result))


if __name__ == "__main__":
    main()
