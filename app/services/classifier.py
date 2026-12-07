"""
app/services/classifier.py
--------------------------
M07 transaction classifier: a deterministic rule pass first, then the LLM in batches for the
rest. The LLM only picks a label from a fixed list plus a confidence (R-09); every answer is
validated (known label, valid for the direction, confident enough, asked-for id) and anything
else becomes UNCLASSIFIED. Results are stored per analysis run.
"""

import asyncio
import difflib
import logging
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domain.enums import ClassificationMethod, TxnCategory, TxnDirection
from app.prompts.classifier import PROMPT_VERSION, SYSTEM_PROMPT, build_user_message
from app.repositories.transactions_repo import (
    TransactionClassification,
    list_transactions_for_submission,
)

logger = logging.getLogger(__name__)

RULE_CONFIDENCE = Decimal("0.990")
_ZERO = Decimal("0.000")
_Q = Decimal("0.001")
CLASSIFICATION_ID_NAMESPACE = uuid.UUID("3a9c6f1d-8b2e-4d57-a1c3-7e0f2b5d9c48")

CREDIT_LABELS = frozenset(
    {
        TxnCategory.OPERATING_REVENUE,
        TxnCategory.OWNER_CAPITAL,
        TxnCategory.LOAN_DISBURSAL,
        TxnCategory.SELF_TRANSFER,
        TxnCategory.RELATED_PARTY_CREDIT,
        TxnCategory.CASH_DEPOSIT,
        TxnCategory.REFUND_REVERSAL,
        TxnCategory.INTEREST_INCOME,
        TxnCategory.OTHER_CREDIT,
    }
)
DEBIT_LABELS = frozenset(
    {
        TxnCategory.EMI_REPAYMENT,
        TxnCategory.SUPPLIER_PAYMENT,
        TxnCategory.SALARY_PAYROLL,
        TxnCategory.TAX_PAYMENT,
        TxnCategory.RENT_UTILITIES,
        TxnCategory.CASH_WITHDRAWAL,
        TxnCategory.RELATED_PARTY_DEBIT,
        TxnCategory.SELF_TRANSFER_OUT,
        TxnCategory.BANK_CHARGES,
        TxnCategory.OTHER_DEBIT,
    }
)
EITHER_LABELS = frozenset({TxnCategory.BOUNCE_RETURN, TxnCategory.UNCLASSIFIED})


def valid_for_direction(category: TxnCategory, direction: TxnDirection | str) -> bool:
    if category in EITHER_LABELS:
        return True
    allowed = CREDIT_LABELS if str(direction) == TxnDirection.CREDIT else DEBIT_LABELS
    return category in allowed


class TxnLike(Protocol):
    id: uuid.UUID
    document_id: uuid.UUID
    direction: str
    amount: Decimal
    narration: str
    counterparty_key: str | None
    rule_tags: list[str]
    txn_date: Any


# --- amount bands (M07 §4.2) ---------------------------------------------------------------

_BANDS: tuple[tuple[Decimal, str], ...] = (
    (Decimal("10000"), "<10K"),
    (Decimal("100000"), "10K-1L"),
    (Decimal("500000"), "1L-5L"),
    (Decimal("2500000"), "5L-25L"),
)


def amount_band(amount: Decimal) -> str:
    """Lower bound inclusive: 10,000.00 is '10K-1L'; 25,00,000.00 is '>25L'."""
    for upper, label in _BANDS:
        if amount < upper:
            return label
    return ">25L"


# --- rule pass (M07 §4.1) ------------------------------------------------------------------

_TAX_RE = re.compile(r"GST|CBDT|\bTDS\b|ITNS|CHALLAN")
_BANK_CHARGE_RE = re.compile(r"CHGS|CHARGES|SMS ALERT|\bAMC\b|GST ON CHG")
# A cheque the owner cashes ("self cheque") is a cash withdrawal (label table), not a transfer.
_SELF_CHEQUE_RE = re.compile(r"SELF\s*CH(?:Q|EQUE)|CH(?:Q|EQUE)\s*(?:PAID\s*)?TO\s*SELF")
_COMPANY_SUFFIX_RE = re.compile(
    r"\b(?:PVT|PRIVATE|LTD|LIMITED|LLP|AND|CO|COMPANY|M/S|MS|THE|INC|CORP)\b"
)
SELF_MATCH_RATIO = 0.9


def normalise_name(value: str) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", value.upper().replace("&", " AND "))
    return " ".join(_COMPANY_SUFFIX_RE.sub(" ", s).split())


def is_own_name(counterparty: str | None, own_names: list[str]) -> bool:
    """Counterparty equals the account holder / business name (difflib ratio >= 0.9)."""
    if not counterparty:
        return False
    cp = normalise_name(counterparty)
    if not cp:
        return False
    for name in own_names:
        own = normalise_name(name)
        if own and difflib.SequenceMatcher(None, cp, own).ratio() >= SELF_MATCH_RATIO:
            return True
    return False


def rule_classify(txn: TxnLike, own_names: list[str]) -> tuple[TxnCategory, str] | None:
    """First matching rule wins. Returns (category, rule name) or None (→ LLM pass)."""
    tags = set(txn.rule_tags or [])
    credit = str(txn.direction) == TxnDirection.CREDIT
    narration = (txn.narration or "").upper()
    if tags & {"BOUNCE_PATTERN", "BOUNCE_CHARGE"}:
        return TxnCategory.BOUNCE_RETURN, "bounce"
    if "INTEREST" in tags and credit:
        return TxnCategory.INTEREST_INCOME, "interest"
    if "CASH" in tags:
        return (TxnCategory.CASH_DEPOSIT if credit else TxnCategory.CASH_WITHDRAWAL), "cash"
    if not credit and _SELF_CHEQUE_RE.search(narration):
        return TxnCategory.CASH_WITHDRAWAL, "self_cheque"
    is_bank_charge = bool(_BANK_CHARGE_RE.search(narration))
    # Spec order puts tax before charges; "GST ON CHG"/"CHARGES + GST" are bank charges, so a
    # bank-charge narration never counts as a tax payment.
    if "TAX_HINT" in tags and not credit and _TAX_RE.search(narration) and not is_bank_charge:
        return TxnCategory.TAX_PAYMENT, "tax"
    if "SELF_HINT" in tags or is_own_name(txn.counterparty_key, own_names):
        return (TxnCategory.SELF_TRANSFER if credit else TxnCategory.SELF_TRANSFER_OUT), "self"
    if is_bank_charge and not credit:
        return TxnCategory.BANK_CHARGES, "bank_charges"
    return None


# --- LLM pass (M07 §4.2) -------------------------------------------------------------------


class TxnLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: str
    confidence: str


class TxnLabelBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labels: list[TxnLabel]


_LONG_DIGITS_RE = re.compile(r"\d{6,}")


def mask_narration(narration: str) -> str:
    """No account numbers reach the LLM: runs of >= 6 digits become '#'. Max 200 chars."""
    return _LONG_DIGITS_RE.sub("#", narration or "")[:200]


def llm_input(short_id: str, txn: TxnLike) -> dict[str, Any]:
    return {
        "id": short_id,
        "date": txn.txn_date.isoformat() if txn.txn_date else None,
        "direction": str(txn.direction),
        "amount_band": amount_band(txn.amount),
        "narration": mask_narration(txn.narration),
        "counterparty_key": mask_narration(txn.counterparty_key or "") or None,
        "rule_tags": list(txn.rule_tags or []),
    }


@dataclass
class Verdict:
    category: TxnCategory
    confidence: Decimal
    method: ClassificationMethod
    detail: str = ""


@dataclass
class ClassificationStats:
    total: int = 0
    by_method: dict[str, int] = field(default_factory=lambda: {"RULE": 0, "LLM": 0, "NONE": 0})
    unclassified: int = 0
    invalid_llm_items: int = 0
    low_confidence: int = 0
    batches_failed: int = 0
    inconsistent_counterparties: int = 0
    prompt_version: str = PROMPT_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "by_method": dict(self.by_method),
            "unclassified": self.unclassified,
            "invalid_llm_items": self.invalid_llm_items,
            "low_confidence": self.low_confidence,
            "batches_failed": self.batches_failed,
            "inconsistent_counterparties": self.inconsistent_counterparties,
            "prompt_version": self.prompt_version,
        }


def _invoke(llm: Any, context: dict[str, Any], items: list[dict[str, Any]]) -> TxnLabelBatch:
    from app.services.llm import llm_retry
    from app.services.llm_usage import llm_call_config

    structured = llm.with_structured_output(TxnLabelBatch)
    messages = [("system", SYSTEM_PROMPT), ("human", build_user_message(context, items))]
    result = llm_retry(structured.invoke)(messages, config=llm_call_config("classifier"))
    if isinstance(result, dict):
        result = TxnLabelBatch.model_validate(result)
    return result


def _validate(label: TxnLabel, txn: TxnLike, stats: ClassificationStats) -> Verdict:
    unclassified = Verdict(TxnCategory.UNCLASSIFIED, _ZERO, ClassificationMethod.LLM)
    try:
        category = TxnCategory(label.category.strip().upper())
        confidence = Decimal(str(label.confidence).strip()).quantize(_Q)
    except (ValueError, InvalidOperation):
        stats.invalid_llm_items += 1
        return unclassified
    if not Decimal("0") <= confidence <= Decimal("1"):
        stats.invalid_llm_items += 1
        return unclassified
    if not valid_for_direction(category, txn.direction):
        stats.invalid_llm_items += 1
        return unclassified
    if category != TxnCategory.UNCLASSIFIED and confidence < settings.CLASSIFIER_MIN_CONFIDENCE:
        # The suggestion is logged for evaluation, never stored as the label (M07 §4.2).
        stats.low_confidence += 1
        logger.debug("Low-confidence label %s (%s) for %s", category, confidence, txn.id)
        return Verdict(TxnCategory.UNCLASSIFIED, _ZERO, ClassificationMethod.LLM, "low_confidence")
    return Verdict(category, confidence, ClassificationMethod.LLM)


def llm_classify(
    txns: list[TxnLike],
    llm: Any | None,
    context: dict[str, Any],
    stats: ClassificationStats,
) -> dict[uuid.UUID, Verdict]:
    """LLM pass in batches of CLASSIFIER_BATCH_SIZE. Never raises; a failed (or missing) LLM
    leaves the batch UNCLASSIFIED with method NONE so the run continues (R-12)."""
    out: dict[uuid.UUID, Verdict] = {}
    failed = Verdict(TxnCategory.UNCLASSIFIED, _ZERO, ClassificationMethod.NONE, "llm_unavailable")
    if not txns:
        return out
    size = max(1, settings.CLASSIFIER_BATCH_SIZE)
    for start in range(0, len(txns), size):
        batch = txns[start : start + size]
        by_short = {f"t{i}": t for i, t in enumerate(batch, start=1)}
        if llm is None:
            out.update({t.id: failed for t in batch})
            stats.batches_failed += 1
            continue
        try:
            result = _invoke(llm, context, [llm_input(sid, t) for sid, t in by_short.items()])
        except Exception as exc:
            logger.warning(
                "Classifier LLM batch failed (prompt %s): %s", PROMPT_VERSION, type(exc).__name__
            )
            out.update({t.id: failed for t in batch})
            stats.batches_failed += 1
            continue
        seen: set[str] = set()
        for label in result.labels:
            txn = by_short.get(label.id)
            if txn is None or label.id in seen:  # unknown or repeated id: ignored
                stats.invalid_llm_items += 1
                continue
            seen.add(label.id)
            out[txn.id] = _validate(label, txn, stats)
        for sid, txn in by_short.items():
            if sid not in seen:  # the model skipped it
                stats.invalid_llm_items += 1
                out[txn.id] = Verdict(TxnCategory.UNCLASSIFIED, _ZERO, ClassificationMethod.LLM)
    return out


def count_inconsistent_counterparties(
    txns: list[TxnLike], verdicts: dict[uuid.UUID, Verdict]
) -> int:
    """Counterparties seen >= 3 times in one document that got more than one label (logged
    for evaluation; labels are not overridden)."""
    groups: dict[tuple[uuid.UUID, str], set[TxnCategory]] = defaultdict(set)
    counts: Counter[tuple[uuid.UUID, str]] = Counter()
    for t in txns:
        if t.counterparty_key:
            key = (t.document_id, t.counterparty_key)
            counts[key] += 1
            groups[key].add(verdicts[t.id].category)
    return sum(1 for key, labels in groups.items() if counts[key] >= 3 and len(labels) > 1)


def classify(
    txns: list[TxnLike],
    *,
    llm: Any | None,
    context: dict[str, Any],
    own_names: list[str],
) -> tuple[dict[uuid.UUID, Verdict], ClassificationStats]:
    """Pure classification (rules → LLM) for a list of transactions."""
    stats = ClassificationStats(total=len(txns))
    verdicts: dict[uuid.UUID, Verdict] = {}
    pending: list[TxnLike] = []
    for t in txns:
        rule = rule_classify(t, own_names)
        if rule is None:
            pending.append(t)
        else:
            verdicts[t.id] = Verdict(rule[0], RULE_CONFIDENCE, ClassificationMethod.RULE, rule[1])
    verdicts.update(llm_classify(pending, llm, context, stats))
    for v in verdicts.values():
        stats.by_method[str(v.method)] += 1
        if v.category == TxnCategory.UNCLASSIFIED:
            stats.unclassified += 1
    stats.inconsistent_counterparties = count_inconsistent_counterparties(txns, verdicts)
    return verdicts, stats


# --- inputs + persistence (M07 §4.3) ---------------------------------------------------------


async def build_classifier_inputs(
    db: AsyncSession, application_id: uuid.UUID, submission_id: uuid.UUID
) -> tuple[dict[str, Any], list[str]]:
    """(prompt context, own names) from lender-side data: the application and the account
    holders printed on the submission's bank statements. Own names are the business and the
    account holders only; money from the owner personally is OWNER_CAPITAL, not a self
    transfer, so the applicant's name is context, not an own name."""
    from app.repositories.applications_repo import get_application_by_id
    from app.repositories.documents_repo import list_documents_for_submission

    app_row = await get_application_by_id(db, application_id)
    holders = sorted(
        {
            d.extraction_summary.get("account_holder")
            for d in await list_documents_for_submission(db, submission_id)
            if d.doc_type == "BANK_STATEMENT" and d.extraction_summary.get("account_holder")
        }
    )
    context = {
        "business_name": app_row.business_name if app_row else None,
        "applicant_name": app_row.applicant_name if app_row else None,
        "loan_purpose": app_row.loan_purpose if app_row else None,
        "account_holders": holders,
        "known_lenders": [],  # from the bureau report once it is extracted (Phase 3)
    }
    own_names = [n for n in [context["business_name"], *holders] if n]
    return context, own_names


# --- persistence (M07 §4.3) ----------------------------------------------------------------


async def classify_transactions(
    db: AsyncSession,
    analysis_run_id: uuid.UUID,
    submission_id: uuid.UUID,
    *,
    llm: Any | None,
    context: dict[str, Any],
    own_names: list[str],
) -> ClassificationStats:
    """Classify every transaction of the submission for this analysis run and upsert the
    results on (analysis_run_id, transaction_id). Not committed (the workflow commits).

    `context` (lender-side, e.g. business name/purpose) goes into the prompt; `own_names`
    (account holders, business name) drive the self-transfer rule.
    """
    txns = await list_transactions_for_submission(db, submission_id)
    verdicts, stats = await asyncio.to_thread(
        classify, txns, llm=llm, context=context, own_names=own_names
    )
    rows = [
        {
            "id": uuid.uuid5(CLASSIFICATION_ID_NAMESPACE, f"{analysis_run_id}:{t.id}"),
            "analysis_run_id": analysis_run_id,
            "transaction_id": t.id,
            "category": str(verdicts[t.id].category),
            "confidence": verdicts[t.id].confidence,
            "method": str(verdicts[t.id].method),
            "prompt_version": (
                PROMPT_VERSION if verdicts[t.id].method == ClassificationMethod.LLM else None
            ),
        }
        for t in txns
    ]
    for start in range(0, len(rows), 500):
        chunk = rows[start : start + 500]
        stmt = pg_insert(TransactionClassification).values(chunk)
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="uq_txn_classifications_run_txn",
                set_={
                    c: stmt.excluded[c]
                    for c in ("category", "confidence", "method", "prompt_version")
                },
            )
        )
    logger.info(
        "Classified %d transaction(s) for run %s: %s",
        stats.total,
        analysis_run_id,
        stats.as_dict(),
        extra={"analysis_run_id": str(analysis_run_id)},
    )
    return stats
