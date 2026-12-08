"""
eval/cost.py
------------
Turn recorded LLM calls into per-application tokens, latency and ₹ cost
(docs/EVALUATION_PLAN.md EV-02, D-068). Decimal maths only.
"""

from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import yaml

from app.services.llm_usage import LLMCallRecord

DEFAULT_PRICING_PATH = Path("eval/pricing.yaml")
_MILLION = Decimal("1000000")
_PAISE = Decimal("0.01")


@dataclass(frozen=True)
class ModelPrice:
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal


@dataclass(frozen=True)
class Pricing:
    as_of: str | None
    usd_inr: Decimal
    models: dict[str, ModelPrice | None]

    def price_for(self, model: str) -> ModelPrice | None:
        return self.models.get(model)

    def as_metadata(self) -> dict[str, Any]:
        return {
            "pricing_as_of": self.as_of,
            "usd_inr": str(self.usd_inr),
            "priced_models": sorted(m for m, p in self.models.items() if p is not None),
        }


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def load_pricing(path: Path = DEFAULT_PRICING_PATH) -> Pricing:
    """Read the price table. A missing file means every model is unpriced."""
    if not path.exists():
        return Pricing(as_of=None, usd_inr=Decimal("0"), models={})
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    models: dict[str, ModelPrice | None] = {}
    for name, row in (data.get("models") or {}).items():
        row = row or {}
        in_p = _dec(row.get("input_usd_per_million"))
        out_p = _dec(row.get("output_usd_per_million"))
        models[str(name)] = (
            ModelPrice(input_usd_per_million=in_p, output_usd_per_million=out_p)
            if in_p is not None and out_p is not None
            else None
        )
    return Pricing(
        as_of=str(data["as_of"]) if data.get("as_of") else None,
        usd_inr=_dec(data.get("usd_inr")) or Decimal("0"),
        models=models,
    )


def call_cost_inr(record: LLMCallRecord, pricing: Pricing) -> Decimal | None:
    """₹ for one call, or None when the model is unpriced or the provider gave no usage."""
    price = pricing.price_for(record.model)
    if price is None or record.input_tokens is None or record.output_tokens is None:
        return None
    usd = (
        Decimal(record.input_tokens) * price.input_usd_per_million
        + Decimal(record.output_tokens) * price.output_usd_per_million
    ) / _MILLION
    return usd * pricing.usd_inr


def summarize_case_usage(records: list[LLMCallRecord], pricing: Pricing) -> dict[str, Any]:
    """
    Per-case usage fields for `CaseEvalResult`: call counts, tokens, ₹ and a per-purpose
    breakdown. `cost_inr` is None if any call could not be priced (never a silent undercount).
    """
    by_purpose: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 0,
        }
    )
    total = Decimal("0")
    unpriced: set[str] = set()
    for rec in records:
        bucket = by_purpose[rec.purpose]
        bucket["calls"] += 1
        bucket["failed_calls"] += 0 if rec.ok else 1
        bucket["input_tokens"] += rec.input_tokens or 0
        bucket["output_tokens"] += rec.output_tokens or 0
        bucket["latency_ms"] += rec.latency_ms
        if not rec.ok and (rec.input_tokens is None or rec.output_tokens is None):
            continue  # an error without usage data: nothing known to price (still counted)
        cost = call_cost_inr(rec, pricing)  # failed calls WITH usage were billed: priced too
        if cost is None:
            unpriced.add(rec.model)
        else:
            total += cost

    return {
        "llm_calls": len(records),
        "llm_failed_calls": sum(1 for r in records if not r.ok),
        "input_tokens": sum(r.input_tokens or 0 for r in records),
        "output_tokens": sum(r.output_tokens or 0 for r in records),
        "cost_inr": None if unpriced else total.quantize(_PAISE, ROUND_HALF_UP),
        "unpriced_models": tuple(sorted(unpriced)),
        "llm_by_purpose": {k: dict(v) for k, v in sorted(by_purpose.items())},
    }
