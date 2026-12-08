"""Tests for EVALUATION_PLAN EV-01 (splits, checksums), EV-02 (usage, cost), EV-03 (intervals)."""

import contextvars
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from app.services.llm_usage import (
    LLMCallRecord,
    UsageCallbackHandler,
    llm_call_config,
    record_llm_usage,
)
from eval.cost import ModelPrice, Pricing, load_pricing, summarize_case_usage
from eval.dataset_integrity import (
    MODIFIED,
    UNVERIFIED,
    VERIFIED,
    DatasetIntegrityError,
    verify_dataset,
)
from eval.metrics import aggregate_evaluation
from eval.stats import bootstrap_ratio_interval, wilson_interval
from synth.generate import generate_dataset
from synth.splits import HELD_OUT_LAYOUTS, SPLITS

# --- EV-01: splits and dataset checksums ---------------------------------------------------


def test_split_seed_ranges_are_disjoint_and_test_uses_only_held_out_layouts():
    ranges = sorted((s.seed_min, s.seed_max) for s in SPLITS.values())
    for (_, prev_max), (next_min, _) in zip(ranges, ranges[1:], strict=False):
        assert prev_max < next_min
    assert set(SPLITS["test"].allowed_layouts) == set(HELD_OUT_LAYOUTS) == {"L5", "L6"}
    assert not set(SPLITS["dev"].allowed_layouts) & set(HELD_OUT_LAYOUTS)


def test_generator_enforces_split_rules(tmp_path: Path):
    with pytest.raises(ValueError, match="seed"):
        generate_dataset(split="test", seed=42, count=1, name="x", out_dir=tmp_path)
    with pytest.raises(ValueError, match="layouts"):
        generate_dataset(split="dev", seed=7, count=1, name="y", layouts_arg="L5", out_dir=tmp_path)


def test_generator_refuses_to_mix_with_stale_files(tmp_path: Path):
    generate_dataset(seed=3, count=1, name="d", months=2, out_dir=tmp_path)
    with pytest.raises(FileExistsError):
        generate_dataset(seed=3, count=1, name="d", months=2, out_dir=tmp_path)
    generate_dataset(seed=3, count=1, name="d", months=2, out_dir=tmp_path, overwrite=True)


def test_dataset_checksum_is_reproducible_and_detects_edits(tmp_path: Path):
    kwargs = {"split": "ci", "seed": 300_001, "count": 2, "months": 2, "images_ratio": 1.0}
    a = generate_dataset(name="a", out_dir=tmp_path, **kwargs)
    b = generate_dataset(name="b", out_dir=tmp_path, **kwargs)
    man_a = json.loads((a / "dataset.json").read_text(encoding="utf-8"))
    man_b = json.loads((b / "dataset.json").read_text(encoding="utf-8"))
    assert man_a["dataset_sha256"] == man_b["dataset_sha256"]
    assert man_a["split"] == "ci" and man_a["degradation"]["name"] == "standard"

    assert verify_dataset(a).integrity == VERIFIED

    gt = a / "case_0001.ground_truth.json"
    gt.write_text(gt.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(DatasetIntegrityError, match="case_0001.ground_truth.json"):
        verify_dataset(a)
    identity = verify_dataset(a, allow_modified=True)
    assert identity.integrity == MODIFIED
    assert "case_0001.ground_truth.json" in identity.changed_files


def test_legacy_dataset_is_unverified_but_a_test_split_must_have_checksums(tmp_path: Path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "dataset.json").write_text(json.dumps({"name": "legacy"}), encoding="utf-8")
    assert verify_dataset(legacy).integrity == UNVERIFIED

    (legacy / "dataset.json").write_text(json.dumps({"split": "test"}), encoding="utf-8")
    with pytest.raises(DatasetIntegrityError):
        verify_dataset(legacy)


# --- EV-02: usage telemetry and cost ------------------------------------------------------


def _fake_model(provider: str = "openai", model: str = "gpt-4o") -> GenericFakeChatModel:
    reply = AIMessage(
        content="ok",
        usage_metadata={"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500},
    )
    return GenericFakeChatModel(
        messages=iter([reply, reply]), callbacks=[UsageCallbackHandler(provider, model)]
    )


def test_usage_handler_records_purpose_tokens_and_latency():
    model = _fake_model()
    with record_llm_usage() as rec:
        model.invoke("hi", config=llm_call_config("classifier"))
    model.invoke("outside any recorder")  # logged, not collected
    [call] = rec.records
    assert (call.purpose, call.provider, call.model) == ("classifier", "openai", "gpt-4o")
    assert (call.input_tokens, call.output_tokens, call.ok) == (1200, 300, True)
    assert call.latency_ms >= 0


def test_usage_is_collected_from_worker_threads_that_copy_context():
    model = _fake_model()
    with record_llm_usage() as rec, ThreadPoolExecutor(max_workers=2) as pool:
        ctx_run = contextvars.copy_context().run
        pool.submit(ctx_run, model.invoke, "hi", config=llm_call_config("vision")).result()
    assert [r.purpose for r in rec.records] == ["vision"]


def _rec(model: str, inp: int | None, out: int | None, ok: bool = True) -> LLMCallRecord:
    return LLMCallRecord(
        purpose="classifier",
        provider="openai",
        model=model,
        input_tokens=inp,
        output_tokens=out,
        latency_ms=100,
        ok=ok,
    )


def test_cost_is_exact_decimal_and_unpriced_models_are_never_silently_zero():
    pricing = Pricing(
        as_of="2026-12-07",
        usd_inr=Decimal("85.00"),
        models={
            "gpt-4o": ModelPrice(Decimal("2.50"), Decimal("10.00")),
            "free-model": None,
        },
    )
    # 1M in + 100k out on gpt-4o = $2.50 + $1.00 = $3.50 = ₹297.50
    priced = summarize_case_usage([_rec("gpt-4o", 1_000_000, 100_000)], pricing)
    assert priced["cost_inr"] == Decimal("297.50")
    assert priced["llm_by_purpose"]["classifier"]["calls"] == 1

    mixed = summarize_case_usage(
        [_rec("gpt-4o", 10, 10), _rec("free-model", 10, 10), _rec("gpt-4o", None, None, False)],
        pricing,
    )
    assert mixed["cost_inr"] is None
    assert mixed["unpriced_models"] == ("free-model",)
    assert (mixed["llm_calls"], mixed["llm_failed_calls"]) == (3, 1)

    assert summarize_case_usage([], pricing)["cost_inr"] == Decimal("0.00")


def test_failed_calls_that_were_billed_are_priced():
    """A response cut off at max_tokens raises after the provider charged for it; ignoring it
    under-reports cost (seen in the first Bedrock run, 2026-12-08)."""
    pricing = Pricing("2026-12-08", Decimal("85.00"), {"m": ModelPrice(Decimal("1"), Decimal("1"))})
    # 500k in + 500k out at $1/M each = $1.00 = ₹85.00, from a FAILED call that has usage
    billed_failure = summarize_case_usage([_rec("m", 500_000, 500_000, False)], pricing)
    assert billed_failure["cost_inr"] == Decimal("85.00")
    assert billed_failure["llm_failed_calls"] == 1
    # A failure without usage (e.g. connection error) is counted but costs nothing known.
    unknown = summarize_case_usage([_rec("m", None, None, False)], pricing)
    assert unknown["cost_inr"] == Decimal("0.00") and unknown["unpriced_models"] == ()


def test_usage_handler_reads_usage_from_a_billed_error():
    class _Usage:
        prompt_tokens, completion_tokens = 541, 4096

    class _Completion:
        usage = _Usage()

    class LengthLimitError(Exception):
        completion = _Completion()

    handler = UsageCallbackHandler("bedrock", "nvidia.nemotron-super-3-120b")
    run_id = uuid.uuid4()
    with record_llm_usage() as recorder:
        handler.on_chat_model_start({}, [[]], run_id=run_id, metadata={"llm_purpose": "splitter"})
        handler.on_llm_error(LengthLimitError("cut off"), run_id=run_id)
    (rec,) = recorder.records
    assert (rec.ok, rec.input_tokens, rec.output_tokens) == (False, 541, 4096)
    assert rec.purpose == "splitter"


def test_repo_pricing_file_loads():
    pricing = load_pricing()
    assert pricing.usd_inr > 0
    assert pricing.price_for("gpt-4o") is not None
    assert pricing.price_for("nvidia/nemotron-3.5-super-vl-120b-a12b") is None


# --- EV-03: confidence intervals ----------------------------------------------------------


def test_wilson_interval_matches_known_values():
    low, high = wilson_interval(5, 5)  # "100% on 5 cases"
    assert (low, high) == (Decimal("0.5655"), Decimal("1.0000"))
    low, high = wilson_interval(0, 10)
    assert low == Decimal("0.0000") and Decimal("0.27") < high < Decimal("0.28")
    assert wilson_interval(0, 0) is None


def test_bootstrap_is_seeded_brackets_the_point_and_widens_degenerate_cases():
    pairs = [(9, 10), (18, 20), (10, 10), (7, 10), (19, 20), (8, 10)]
    first = bootstrap_ratio_interval(pairs)
    assert first == bootstrap_ratio_interval(pairs)
    point = Decimal(sum(a for a, _ in pairs)) / Decimal(sum(d for _, d in pairs))
    assert first[0] <= point <= first[1]

    # Every case perfect: percentile interval would be [1, 1]; fall back to Wilson on cases.
    assert bootstrap_ratio_interval([(30, 30)] * 5) == wilson_interval(5, 5)
    assert bootstrap_ratio_interval([(0, 0), (0, 0)]) is None


def test_aggregate_adds_intervals_breakdowns_and_cost(tmp_path: Path):
    from eval.run import run_evaluation

    dataset = generate_dataset(
        split="ci", seed=300_002, count=3, months=3, images_ratio=0.0, name="agg", out_dir=tmp_path
    )
    summary, md_path, json_path = run_evaluation(
        dataset_dir=dataset, llm_mode="stub", reports_dir=tmp_path / "reports"
    )
    rows = {r["id"]: r for r in summary["sc_results"]}
    assert rows["SC-2"]["ci_low"] is not None and rows["SC-2"]["sample"].endswith("cases")
    assert rows["SC-9"]["sample"] == "3 cases"
    assert summary["cost"]["llm_calls_total"] == 0
    assert summary["cost"]["inr_per_case_mean"] == "0.00"
    assert set(summary["per_source"]) == {"pdf_text", "image"}
    assert summary["per_layout"]

    report = md_path.read_text(encoding="utf-8")
    assert "95% CI" in report and "No LLM calls" in report and "By Finding Code" in report
    meta = json.loads(json_path.read_text(encoding="utf-8"))["metadata"]
    assert meta["dataset_split"] == "ci" and meta["dataset_integrity"] == VERIFIED


def test_aggregate_handles_empty_case_list():
    summary = aggregate_evaluation([])
    assert summary["case_count"] == 0
    assert all(r["ci_low"] is None for r in summary["sc_results"])


def _scored_case(case_id: str, *, memo_ok: bool, rejected: str | None = None):
    from dataclasses import replace

    from eval.metrics import CaseEvaluationInput, evaluate_case

    memo = "Revenue ₹0.00" if memo_ok else None
    result = evaluate_case(
        CaseEvaluationInput(
            case_id=case_id,
            personas=["CLEAN"],
            layout="L1",
            held_out_layout=False,
            duration_seconds=Decimal("1.0"),
            reached_human_gate=rejected is None,
            gt_pages=[{"page_number": 1, "doc_type": "BANK_STATEMENT", "source": "pdf_text"}],
            pred_pages=[{"page_number": 1, "detected_type": "BANK_STATEMENT"}],
            gt_transactions=[],
            pred_transactions=[],
            gt_expected_metrics={},
            pred_metrics={},
            gt_planted_anomalies=[],
            gt_expected_incidental=[],
            pred_findings=[],
            valid_page_numbers={1},
            valid_document_ids=set(),
            txn_pages_by_id={},
            memo_markdown=memo,
        )
    )
    return replace(result, rejected_reason=rejected)


def test_refused_packs_count_against_the_human_gate_but_not_memo_checks():
    cases = [
        _scored_case("a", memo_ok=True),
        _scored_case("b", memo_ok=True),
        _scored_case("c", memo_ok=False, rejected="submission_failed"),
    ]
    summary = aggregate_evaluation(cases)
    rows = {r["id"]: r for r in summary["sc_results"]}
    assert rows["SC-8"]["actual"] == "1.0000" and rows["SC-8"]["sample"] == "2 analysed cases"
    assert rows["SC-9"]["actual"] == "0.6667"
    assert summary["extras"]["rejected_cases"] == 1
    assert summary["extras"]["rejected_reasons"] == {"submission_failed": 1}


def test_hundred_percent_targets_are_invariants_not_interval_checks():
    summary = aggregate_evaluation([_scored_case(str(i), memo_ok=True) for i in range(200)])
    rows = {r["id"]: r for r in summary["sc_results"]}
    assert rows["SC-8"]["passed"] is True
    assert rows["SC-8"]["meets_target_at_95"] is None  # never "FAIL" just for being finite
    assert rows["SC-2"]["meets_target_at_95"] is True  # 200/200 pages: lower bound > 0.97


def test_vision_worker_threads_see_the_callers_context(monkeypatch):
    """Without copying context, LLM usage from parallel vision calls would go unrecorded."""
    from app.splitter import page_text

    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="missing")
    monkeypatch.setattr(page_text, "transcribe_image_page", lambda *_a, **_k: marker.get())
    file = page_text.LocalSubmissionFile(
        file_id=uuid.uuid4(),
        file_index=0,
        path=Path("unused.png"),
        content_type="image/png",
        declared_doc_type=None,
        file_checksum="abc",
        first_page_number=1,
        page_count=1,
    )
    token = marker.set("caller")
    scheduler = page_text._VisionScheduler(object(), None, 2)
    try:
        slot = scheduler.submit(file, 1, lambda: b"png")
        assert slot.future.result() == "caller"
    finally:
        scheduler.close()
        marker.reset(token)
