"""
synth/ground_truth.py
---------------------
Ground-truth and dataset manifest serialization helpers for M16.
"""

import json
from pathlib import Path
from typing import Any

GENERATOR_VERSION = "1.0.0"


def canonical_ground_truth_json(data: dict[str, Any]) -> str:
    """Serialize a ground-truth dict deterministically."""
    return json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def write_case_outputs(
    *,
    dataset_dir: Path,
    case_id: str,
    combined_pdf: bytes,
    ground_truth: dict[str, Any],
    per_doc_files: dict[str, bytes],
    files_manifest: list[dict[str, Any]],
) -> None:
    """Write combined PDF, ground truth JSON, and per-document files folder for one case."""
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / f"{case_id}.pdf").write_bytes(combined_pdf)
    (dataset_dir / f"{case_id}.ground_truth.json").write_text(
        canonical_ground_truth_json(ground_truth), encoding="utf-8"
    )

    files_dir = dataset_dir / f"{case_id}_files"
    files_dir.mkdir(parents=True, exist_ok=True)
    for filename, pdf_bytes in per_doc_files.items():
        (files_dir / filename).write_bytes(pdf_bytes)
    (files_dir / "files.json").write_text(
        json.dumps(files_manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def write_dataset_manifest(
    *,
    dataset_dir: Path,
    name: str,
    seed: int,
    count: int,
    months: int,
    persona_counts: dict[str, int],
    layout_counts: dict[str, int],
) -> Path:
    """Write `dataset.json` summarizing the generated dataset."""
    manifest = {
        "name": name,
        "seed": seed,
        "generator_version": GENERATOR_VERSION,
        "case_count": count,
        "months": months,
        "persona_mix": persona_counts,
        "layout_mix": layout_counts,
    }
    path = dataset_dir / "dataset.json"
    path.write_text(canonical_ground_truth_json(manifest), encoding="utf-8")
    return path
