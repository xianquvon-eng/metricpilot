"""Point-in-time model inputs, equal-budget journal ranking, and review metrics."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from math import isfinite, nan

from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits

from .contracts import JOURNAL_REVIEW_TARGETS, aware


FEATURE_FIELDS = {
    "ledger_amount", "ledger_currency", "period_end_manual", "account_combination_frequency",
    "rare_account_combination", "amount_deviation_from_history", "approval_status", "reversal_role",
}
CORE_FEATURES = ("period_end_manual", "account_combination_frequency", "rare_account_combination",
                 "amount_deviation_from_history")
APPROVAL_RESULTS = ("approved", "submitted", "rejected", "unknown")
FEATURE_SETS = {
    "core": CORE_FEATURES,
    "with_process": (*CORE_FEATURES, *(f"approval_{status}" for status in APPROVAL_RESULTS),
                     "approval_other", "visible_reversal"),
}
ALGORITHMS = ("logistic_regression", "gradient_boosting")
METHODS = ("rules", *ALGORITHMS)
TIE_BREAK = "score_desc_then_company_ledger_journal_asc"
RULE_TERMS = ("period_end_manual", "rare_account_combination", "large_amount_deviation", "approval_exception")
MODEL_PARAMETERS = {
    "logistic_regression": {"C": 1.0, "max_iter": 1000, "random_state": 42},
    "gradient_boosting": {"learning_rate": 0.08, "max_iter": 80, "max_leaf_nodes": 7, "min_samples_leaf": 4,
                          "l2_regularization": 1.0, "early_stopping": False, "random_state": 42},
}


def snapshot_time(value, field: str) -> datetime:
    return aware(datetime.fromisoformat(value) if isinstance(value, str) else value, field)


def batch_identity(batch: dict) -> tuple:
    previous = batch["previous_as_of"]
    return (batch["batch_id"], batch["accounting_period"], snapshot_time(batch["as_of"], "as_of"),
            snapshot_time(previous, "previous_as_of") if previous is not None else None)


def _index(rows: list[dict]) -> dict:
    result = {}
    for row in rows:
        key = row["journal_key"]
        if (not isinstance(key, (list, tuple)) or len(key) != 3
                or not all(isinstance(part, str) and part.strip() for part in key)):
            raise ValueError("journal_key requires company_id, ledger_id and journal_id")
        key = tuple(key)
        if key in result:
            raise ValueError(f"duplicate journal_key: {key}")
        result[key] = row
    return result


def index_features(snapshot: dict) -> dict:
    cutoff = batch_identity(snapshot["batch"])[2]
    indexed = _index(snapshot["features"])
    for key, row in indexed.items():
        values = row["values"]
        times = row["feature_available_at"]
        if set(values) != FEATURE_FIELDS or set(times) != FEATURE_FIELDS:
            raise ValueError(f"unexpected feature schema for {key}")
        if snapshot_time(row["ready_at"], "ready_at") > cutoff:
            raise ValueError(f"journal not ready at scoring cutoff: {key}")
        for field, value in values.items():
            at = times[field]
            if (value is None) != (at is None) or (at is not None and snapshot_time(at, field) > cutoff):
                raise ValueError(f"invalid {field} availability at scoring cutoff for {key}")
        if type(values["period_end_manual"]) is not bool or type(values["rare_account_combination"]) not in (bool, type(None)):
            raise ValueError(f"invalid boolean features for {key}")
        if not all(isinstance(values[name], str) and values[name] for name in
                   ("ledger_currency", "approval_status", "reversal_role")):
            raise ValueError(f"invalid categorical features for {key}")
        for name in ("ledger_amount", "account_combination_frequency", "amount_deviation_from_history"):
            if values[name] is not None and not isfinite(float(values[name])):
                raise ValueError(f"nonfinite {name} for {key}")
        if values["ledger_amount"] is None or Decimal(values["ledger_amount"]) <= 0:
            raise ValueError(f"ledger_amount must be positive for {key}")
    return indexed


def pair_labels(features: dict, snapshot: dict, label_snapshot: dict, labels_as_of: datetime) -> dict:
    """Join only matching scoring cohorts and outcomes visible by the specified cutoff."""
    identity = batch_identity(snapshot["batch"])
    if identity != batch_identity(label_snapshot["batch"]):
        raise ValueError("feature and label snapshots have different scoring batches")
    if not identity[2] <= snapshot_time(label_snapshot["labels_as_of"], "labels_as_of") == labels_as_of:
        raise ValueError("label snapshot cutoff differs from the requested cutoff")
    labels = _index(label_snapshot["labels"])
    if features.keys() != labels.keys():
        raise ValueError("feature and label snapshots have different journal cohorts")
    for key, row in labels.items():
        target = row["target"]
        status = row["review_status"]
        if status not in JOURNAL_REVIEW_TARGETS or JOURNAL_REVIEW_TARGETS[status] != target:
            raise ValueError(f"invalid review status and target for {key}")
        if target is not None and snapshot_time(row["label_available_at"], "label_available_at") > labels_as_of:
            raise ValueError(f"label is unavailable at requested cutoff for {key}")
    return labels


def rule_scores(features: dict, rule: dict) -> dict:
    scores = {}
    threshold = Decimal(rule["large_amount_deviation"])
    weights = rule["weights"]
    for key, row in features.items():
        values = row["values"]
        deviation = values["amount_deviation_from_history"]
        active = {
            "period_end_manual": values["period_end_manual"],
            "rare_account_combination": values["rare_account_combination"],
            "large_amount_deviation": deviation is not None and Decimal(deviation) >= threshold,
            "approval_exception": values["approval_status"] in rule["approval_exception_results"],
        }
        scores[key] = sum(weights[term] for term, present in active.items() if present)
    return scores


def _vector(values: dict, feature_set: str) -> list[float]:
    vector = [nan if values[name] is None else float(values[name]) for name in CORE_FEATURES]
    if feature_set == "with_process":
        status = values["approval_status"]
        vector.extend(float(status == result) for result in APPROVAL_RESULTS)
        vector.extend((float(status not in APPROVAL_RESULTS), float(values["reversal_role"] != "unknown")))
    return vector


def fit_journal_model(algorithm: str, feature_set: str, training: dict, targets: dict):
    if feature_set not in FEATURE_SETS or algorithm not in MODEL_PARAMETERS:
        raise ValueError("unknown journal model or feature set")
    if set(targets.values()) != {0, 1}:
        raise ValueError("training requires mature examples of both classes")
    keys = sorted(targets)
    inputs = [_vector(training[key]["values"], feature_set) for key in keys]
    parameters = MODEL_PARAMETERS[algorithm]
    if algorithm == "logistic_regression":
        model = make_pipeline(SimpleImputer(strategy="constant", fill_value=0, add_indicator=True,
                                           keep_empty_features=True), StandardScaler(), LogisticRegression(**parameters))
    else:
        model = HistGradientBoostingClassifier(**parameters)
    with threadpool_limits(limits=1):
        model.fit(inputs, [targets[key] for key in keys])
    return model


def model_scores(features: dict, feature_set: str, model) -> dict:
    keys = sorted(features)
    if not keys:
        return {}
    inputs = [_vector(features[key]["values"], feature_set) for key in keys]
    with threadpool_limits(limits=1):
        scores = model.predict_proba(inputs)[:, 1]
    return dict(zip(keys, map(float, scores), strict=True))


def rank_journals(scores: dict, budget: int) -> dict:
    if type(budget) is not int or budget < 0 or not all(isfinite(score) for score in scores.values()):
        raise ValueError("ranking requires a nonnegative integer budget and finite scores")
    ordered = sorted(scores, key=lambda key: (-scores[key], key))
    reviews = min(budget, len(ordered))
    return {
        "effective_budget": reviews,
        "cutoff_score": scores[ordered[reviews - 1]] if reviews else None,
        "rows": [{"journal_key": key, "rank": rank, "score": scores[key], "selected": rank <= reviews}
                 for rank, key in enumerate(ordered, start=1)],
    }


def review_metrics(labels: dict, selected: set, impact_thresholds: dict) -> dict:
    outcomes = Counter(labels[key]["review_status"] for key in selected)
    positives = {key: row for key, row in labels.items() if row["target"] == 1}
    thresholds = {currency: Decimal(amount) for currency, amount in sorted(impact_thresholds.items())}
    high_impact = {currency: {"threshold": str(amount), "known_positives": 0, "hits": 0, "missed": 0}
                   for currency, amount in thresholds.items()}
    missing_amount = unconfigured_currency = 0
    for key, row in positives.items():
        amount, currency = row["impact_amount"], row["impact_currency"]
        if amount is None:
            missing_amount += 1
        elif currency not in thresholds:
            unconfigured_currency += 1
        elif Decimal(amount) >= thresholds[currency]:
            high_impact[currency]["known_positives"] += 1
            high_impact[currency]["hits" if key in selected else "missed"] += 1
    for result in high_impact.values():
        result["recall"] = result["hits"] / result["known_positives"] if result["known_positives"] else None
    hits = outcomes["confirmed_issue"]
    return {
        "candidates": len(labels), "reviews": len(selected), "hits": hits,
        "false_positives": outcomes["reviewed_normal"], "selected_pending": outcomes["pending"],
        "selected_unreviewed": outcomes["unreviewed"], "known_positives": len(positives),
        "missed_known_positives": len(positives) - hits,
        "hits_per_100_reviews": 100 * hits / len(selected) if selected else None,
        "known_positive_recall": hits / len(positives) if positives else None,
        "high_impact_by_currency": high_impact, "positives_without_impact_amount": missing_amount,
        "positives_with_unconfigured_impact_currency": unconfigured_currency,
    }
