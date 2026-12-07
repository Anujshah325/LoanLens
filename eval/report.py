"""
eval/report.py
--------------
Markdown and JSON report generator for the M15 evaluation harness (`eval/reports/`).
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def render_eval_markdown(summary: dict[str, Any], metadata: dict[str, Any]) -> str:
    """Render deterministic M15 §3.4 Markdown evaluation report."""
    policy_hash_short = str(metadata.get("policy_hash", ""))[:12]
    llm_info = f"`{metadata.get('llm_provider')}` / `{metadata.get('llm_model')}`"
    lines: list[str] = [
        f"# LoanLens Evaluation Report — `{metadata.get('dataset_name', 'unknown')}`",
        "",
        f"- **Generated (UTC):** {metadata.get('generated_at')}",
        f"- **Dataset path:** `{metadata.get('dataset_path')}`",
        f"- **Cases evaluated:** {summary['case_count']}",
        f"- **Mode / LLM:** `{metadata.get('llm_mode')}` ({llm_info})",
        f"- **Upload mode:** `{metadata.get('upload_mode')}`",
        (
            f"- **Policy profile:** `{metadata.get('policy_profile_key')}` "
            f"v{metadata.get('policy_version')} (`{policy_hash_short}`)"
        ),
        f"- **Prompt versions:** `{metadata.get('prompt_versions')}`",
        f"- **Git commit:** `{metadata.get('git_commit')}`",
        f"- **Tag:** {metadata.get('tag') or '—'}",
        "",
        "## Dataset",
        f"- **Split:** `{metadata.get('dataset_split') or 'none (legacy)'}`",
        f"- **Dataset SHA-256:** `{metadata.get('dataset_sha256') or '—'}`",
        f"- **Integrity:** {metadata.get('dataset_integrity') or '—'}",
        f"- **Case limit:** {metadata.get('case_limit') or 'all'}",
        "",
        "## Success Criteria (SC-1..SC-11)",
        (
            "95% CI: case-level bootstrap (2,000 resamples) for pooled ratios; Wilson interval "
            "for per-case rates and as a conservative fallback when every resample agrees. "
            "*At 95%* = the interval's lower bound clears the target; 100% targets are "
            "invariants judged on the observed value (N/A in that column)."
        ),
        "",
        "| SC | Measure | Actual | 95% CI | Sample | Target | Point | At 95% |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in summary["sc_results"]:
        actual = row["actual"] if row["actual"] is not None else "N/A"
        status = _status(row["passed"])
        ci = f"{row['ci_low']}–{row['ci_high']}" if row.get("ci_low") is not None else "—"
        lines.append(
            f"| {row['id']} | {row['measure']} | {actual} | {ci} | {row.get('sample') or '—'} | "
            f"{row['target']} | {status} | {_status(row.get('meets_target_at_95'))} |"
        )

    extras = summary["extras"]
    timing = summary["timing"]
    lines.extend(
        [
            "",
            "## Additional Checks & Latency",
            (
                f"- **Latency (s):** p50={timing['p50_seconds']}, "
                f"p95={timing['p95_seconds']}, mean={timing['mean_seconds']}"
            ),
            (
                "- **Finding precision (excl. Phase-2 deferred GST/ITR missing-doc findings):** "
                f"{extras['finding_precision_excluding_phase2_missing_docs'] or 'N/A'}"
            ),
            (
                "- **Verified revenue within ±0.5%:** "
                f"{extras['verified_revenue_within_0_5_pct'] or 'N/A'}"
            ),
            f"- **EMI detection match (±2%):** {extras['emi_detection_match_rate'] or 'N/A'}",
            (
                "- **Label verification recall / false-alarm:** "
                f"{extras['label_verification_recall'] or 'N/A'} / "
                f"{extras['label_verification_false_alarm'] or 'N/A'}"
            ),
            (
                f"- **Packs refused before analysis:** {extras.get('rejected_cases', 0)} "
                f"{extras.get('rejected_reasons') or ''}"
            ),
            "",
            "## Per-Persona Breakdown",
            "| Persona | Cases | Planted Recall | Finding Precision | Human Gate |",
            "|---|---|---|---|---|",
        ]
    )
    for persona, stats in summary["per_persona"].items():
        lines.append(
            f"| {persona} | {stats['cases']} | "
            f"{stats['planted_recall'] or 'N/A'} | "
            f"{stats['finding_precision'] or 'N/A'} | "
            f"{stats['human_gate_rate'] or 'N/A'} |"
        )

    lines.extend(_cost_lines(summary.get("cost") or {}, metadata))
    lines.extend(_breakdown_lines(summary))

    lines.extend(
        [
            "",
            "## Per-Label Classification Summary",
            "| Label | Support | Precision | Recall |",
            "|---|---|---|---|",
        ]
    )
    for label, stats in summary["per_label"].items():
        lines.append(
            f"| {label} | {stats['support']} | "
            f"{stats['precision'] or 'N/A'} | {stats['recall'] or 'N/A'} |"
        )

    lines.extend(
        [
            "",
            "## Top Non-Zero Confusion Cells (Ground Truth -> Predicted)",
            "| Ground Truth | Predicted | Count |",
            "|---|---|---|",
        ]
    )
    flat_cells: list[tuple[int, str, str]] = []
    for gt_lbl, row_map in summary["confusion_matrix"].items():
        for pred_lbl, cnt in row_map.items():
            if gt_lbl != pred_lbl and cnt > 0:
                flat_cells.append((cnt, gt_lbl, pred_lbl))
    flat_cells.sort(reverse=True)
    if not flat_cells:
        lines.append("| — | — | 0 mismatches |")
    else:
        for cnt, gt_lbl, pred_lbl in flat_cells[:20]:
            lines.append(f"| {gt_lbl} | {pred_lbl} | {cnt} |")

    lines.extend(
        [
            "",
            "## Worst 20 Cases by Error Score",
            (
                "| Case | Personas | Layout | Score | Missed | "
                "False Positives | Invalid Cit. | Txn Miss |"
            ),
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    if not summary["worst_errors"]:
        lines.append("| — | — | — | 0 | — | — | — | 0 |")
    else:
        for item in summary["worst_errors"]:
            lines.append(
                f"| {item['case_id']} | {', '.join(item['personas'])} | {item['layout']} | "
                f"{item['error_score']} | {', '.join(item['missed_planted']) or '—'} | "
                f"{', '.join(item['false_positives']) or '—'} | "
                f"{', '.join(item['invalid_citations']) or '—'} | {item['txn_misses']} |"
            )

    return "\n".join(lines).strip() + "\n"


def _status(value: bool | None) -> str:
    return "PASS" if value is True else ("FAIL" if value is False else "N/A")


def _cost_lines(cost: dict[str, Any], metadata: dict[str, Any]) -> list[str]:
    lines = ["", "## Cost & LLM Usage (EV-02)"]
    if not cost:
        return lines + ["- Not recorded."]
    if not cost.get("llm_calls_total"):
        lines.append("- **No LLM calls** in this run (stub mode or LLM disabled): ₹0.")
    lines.extend(
        [
            (
                f"- **LLM calls:** {cost.get('llm_calls_total')} "
                f"(failed: {cost.get('llm_failed_calls_total')})"
            ),
            (
                f"- **Tokens:** input {cost.get('input_tokens_total')}, "
                f"output {cost.get('output_tokens_total')}, "
                f"mean per application {cost.get('tokens_per_case_mean')}"
            ),
            (
                f"- **₹ per application:** mean {cost.get('inr_per_case_mean') or 'N/A'}, "
                f"p50 {cost.get('inr_per_case_p50') or 'N/A'}, "
                f"p95 {cost.get('inr_per_case_p95') or 'N/A'}; "
                f"₹ per page {cost.get('inr_per_page_mean') or 'N/A'}"
            ),
            (
                f"- **Pricing:** as of {metadata.get('pricing_as_of') or '—'}, "
                f"USD→INR {metadata.get('usd_inr') or '—'}; "
                f"priced cases {cost.get('cases_priced')}/"
                f"{cost.get('cases_priced', 0) + cost.get('cases_unpriced', 0)}"
            ),
        ]
    )
    if cost.get("unpriced_models"):
        lines.append(
            "- **Unpriced models** (add them to `eval/pricing.yaml`): "
            + ", ".join(f"`{m}`" for m in cost["unpriced_models"])
        )
    purposes = cost.get("by_purpose") or {}
    if purposes:
        lines.extend(
            [
                "",
                "| Purpose | Calls | Failed | Input tokens | Output tokens | Mean latency (ms) |",
                "|---|---|---|---|---|---|",
            ]
        )
        for purpose, st in purposes.items():
            lines.append(
                f"| {purpose} | {st['calls']} | {st['failed_calls']} | {st['input_tokens']} | "
                f"{st['output_tokens']} | {st.get('latency_ms_mean') or '—'} |"
            )
    return lines


def _breakdown_lines(summary: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    per_source = summary.get("per_source") or {}
    if per_source:
        lines.extend(
            [
                "",
                "## By Page Source (text PDF vs scanned image)",
                "| Source | Pages | Page accuracy | Bank rows | Balance pass rate |",
                "|---|---|---|---|---|",
            ]
        )
        for src, st in per_source.items():
            lines.append(
                f"| {src} | {st['pages']} | {st['page_accuracy'] or 'N/A'} | "
                f"{st['bank_rows']} | {st['balance_pass_rate'] or 'N/A'} |"
            )
    per_layout = summary.get("per_layout") or {}
    if per_layout:
        lines.extend(
            [
                "",
                "## By Bank Layout",
                "| Layout | Held out | Cases | Page accuracy | Balance pass rate | Txn accuracy |",
                "|---|---|---|---|---|---|",
            ]
        )
        for layout, st in per_layout.items():
            lines.append(
                f"| {layout} | {'yes' if st['held_out'] else 'no'} | {st['cases']} | "
                f"{st['page_accuracy'] or 'N/A'} | {st['balance_pass_rate'] or 'N/A'} | "
                f"{st['txn_accuracy'] or 'N/A'} |"
            )
    per_code = summary.get("per_finding_code") or {}
    if per_code:
        lines.extend(
            [
                "",
                "## By Finding Code (error analysis input)",
                "| Code | Correct (TP) | Unexpected (FP) | Missed (FN) | Precision | Recall |",
                "|---|---|---|---|---|---|",
            ]
        )
        ordered = sorted(per_code.items(), key=lambda kv: (-kv[1]["fp"] - kv[1]["fn"], kv[0]))
        for code, st in ordered:
            lines.append(
                f"| {code} | {st['tp']} | {st['fp']} | {st['fn']} | "
                f"{st['precision'] or 'N/A'} | {st['recall'] or 'N/A'} |"
            )
    return lines


def write_eval_reports(
    summary: dict[str, Any],
    metadata: dict[str, Any],
    *,
    out_dir: Path = Path("eval/reports"),
) -> tuple[Path, Path]:
    """Write Markdown and JSON evaluation reports and return `(md_path, json_path)`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dataset_slug = str(metadata.get("dataset_name") or "dataset").replace(" ", "_")
    base_name = f"{stamp}_{dataset_slug}"
    md_path = out_dir / f"{base_name}.md"
    json_path = out_dir / f"{base_name}.json"

    md_path.write_text(render_eval_markdown(summary, metadata), encoding="utf-8")
    json_payload = {"metadata": metadata, "summary": summary}
    json_path.write_text(
        json.dumps(json_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return md_path, json_path
