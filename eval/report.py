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
        "## Success Criteria (SC-1..SC-11)",
        "| SC | Measure | Actual | Target | Status |",
        "|---|---|---|---|---|",
    ]
    for row in summary["sc_results"]:
        actual = row["actual"] if row["actual"] is not None else "N/A"
        status = "PASS" if row["passed"] is True else ("FAIL" if row["passed"] is False else "N/A")
        lines.append(f"| {row['id']} | {row['measure']} | {actual} | {row['target']} | {status} |")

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
