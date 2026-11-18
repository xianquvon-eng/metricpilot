"""Build journal features from inputs visible at the scoring cutoff."""

from bisect import bisect_left
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from operator import attrgetter
from statistics import median


PERIOD_END_DAYS = 3
HISTORY_DAYS = 90
MIN_HISTORY = 3
RARE_MAX_PERCENT = 5
POSTED_AT = attrgetter("posted_at")


@dataclass(frozen=True, slots=True)
class _JournalFacts:
    key: tuple[str, str, str]
    posted_at: datetime
    ready_at: datetime
    ledger_currency: str
    amount: Decimal
    debit_accounts: tuple[str, ...]
    credit_accounts: tuple[str, ...]

    @property
    def scope(self):
        return (*self.key[:2], self.ledger_currency)

    @property
    def account_group(self):
        return (self.scope, self.debit_accounts, self.credit_accounts)


def _facts(journal: dict) -> _JournalFacts:
    header = journal["header"]
    lines = journal["lines"]
    with localcontext() as context:
        context.prec = 40
        amount = sum(line["ledger_debit"] for line in lines)
    return _JournalFacts(
        journal["journal_key"], header["posted_at"], journal["ready_at"], header["ledger_currency"], amount,
        tuple(sorted({line["account_code"] for line in lines if line["ledger_debit"] > 0})),
        tuple(sorted({line["account_code"] for line in lines if line["ledger_credit"] > 0})),
    )


def _bounds(rows: list[_JournalFacts], start: datetime, end: datetime) -> tuple[int, int]:
    left = bisect_left(rows, start, key=POSTED_AT)
    return left, bisect_left(rows, end, lo=left, key=POSTED_AT)


def _history(current: _JournalFacts, scope_rows: list[_JournalFacts], matches: list[_JournalFacts]) -> dict:
    earliest = datetime.min.replace(tzinfo=UTC)
    start = current.posted_at - min(timedelta(days=HISTORY_DAYS), current.posted_at - earliest)
    left, right = _bounds(scope_rows, start, current.posted_at)
    first_match, end_match = _bounds(matches, start, current.posted_at)
    matching_rows = matches[first_match:end_match]
    reference_amount, deviation = None, None
    if len(matching_rows) >= MIN_HISTORY:
        with localcontext() as context:
            context.prec = 40
            context.rounding = ROUND_HALF_EVEN
            reference_amount = median(row.amount for row in matching_rows)
            deviation = (current.amount - reference_amount) / reference_amount
    return {
        "posted_at_from": start,
        "posted_at_before": current.posted_at,
        "reference_count": right - left,
        "same_combination_count": len(matching_rows),
        "same_combination_max_ready_at": max((row.ready_at for row in matching_rows), default=None),
        "amount_median": reference_amount,
        "amount_deviation": deviation,
    }


def _feature_row(journal: dict, current: _JournalFacts, history: dict, as_of: datetime) -> dict:
    header = journal["header"]
    observed_at = header["available_at"]
    period = header["accounting_period"]
    year, month = map(int, period.split("-"))
    period_end = date(year, month, monthrange(year, month)[1])
    days_to_end = (period_end - date.fromisoformat(header["business_date"])).days

    approval = journal["approvals"][-1] if journal["approvals"] else None
    links = journal["reversals"]
    roles = {"original" if link["original_journal_id"] == current.key[-1] else "reversal" for link in links}
    reversal_role = "both" if len(roles) == 2 else next(iter(roles), "unknown")
    reversal_at = max((max(observed_at, link["available_at"], link["counterpart_available_at"]) for link in links),
                      default=as_of)

    reference_count = history["reference_count"]
    match_count = history["same_combination_count"]
    frequency = match_count / reference_count if reference_count else None
    rare = 100 * match_count <= reference_count * RARE_MAX_PERCENT if reference_count >= MIN_HISTORY else None
    deviation = history["amount_deviation"]
    values = {
        "ledger_amount": current.amount,
        "ledger_currency": current.ledger_currency,
        "period_end_manual": header["source"] == "manual" and 0 <= days_to_end < PERIOD_END_DAYS,
        "account_combination_frequency": frequency,
        "rare_account_combination": rare,
        "amount_deviation_from_history": deviation,
        "approval_status": approval["approval_result"] if approval else "unknown",
        "reversal_role": reversal_role,
    }
    return {
        "journal_key": current.key,
        "accounting_period": period,
        "carryover": journal["carryover"],
        "ready_at": current.ready_at,
        "values": values,
        "feature_available_at": {
            "ledger_amount": current.ready_at,
            "ledger_currency": observed_at,
            "period_end_manual": observed_at,
            "account_combination_frequency": as_of if frequency is not None else None,
            "rare_account_combination": as_of if rare is not None else None,
            "amount_deviation_from_history": as_of if deviation is not None else None,
            "approval_status": max(observed_at, approval["available_at"]) if approval else as_of,
            "reversal_role": reversal_at,
        },
        "evidence": {
            "header": dict(header),
            "lines": [dict(line) for line in journal["lines"]],
            "history_scope": current.scope,
            "debit_accounts": current.debit_accounts,
            "credit_accounts": current.credit_accounts,
            "history": history,
            "approval": dict(approval) if approval else None,
            "reversal_links": [dict(link) for link in links],
        },
    }


def build_journal_features(imported: dict) -> dict:
    """Use the scoring cohort and complete reference journals from a feature-mode import."""
    if imported["quality_report"]["import_status"] != "accepted" or "reference_journals" not in imported:
        raise ValueError("features require an accepted journal import with for_features=True")
    facts = sorted(map(_facts, imported["reference_journals"]), key=POSTED_AT)
    scopes = defaultdict(list)
    groups = defaultdict(list)
    for row in facts:
        scopes[row.scope].append(row)
        groups[row.account_group].append(row)
    by_key = {row.key: row for row in facts}
    batch = imported["batch"]
    features = []
    for journal in imported["scoring_objects"]:
        current = by_key[journal["journal_key"]]
        history = _history(current, scopes[current.scope], groups[current.account_group])
        features.append(_feature_row(journal, current, history, batch["as_of"]))
    return {
        "feature_version": "1.0",
        "batch": dict(batch),
        "definition": {
            "period_end_calendar_days": PERIOD_END_DAYS,
            "history_days": HISTORY_DAYS,
            "minimum_reference_count": MIN_HISTORY,
            "rare_max_frequency": RARE_MAX_PERCENT / 100,
        },
        "features": features,
    }
