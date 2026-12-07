"""
synth/ground_truth.py
---------------------
Ground-truth and dataset manifest serialization helpers for M16.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

# 1.1.0: dataset splits, per-file checksums + dataset fingerprint, deterministic image PDFs.
GENERATOR_VERSION = "1.1.0"
MANIFEST_FILENAME = "dataset.json"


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


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_dataset_fingerprint(dataset_dir: Path) -> tuple[dict[str, str], str]:
    """
    Return `({relative_posix_path: sha256}, dataset_sha256)` over every file in the dataset
    except the manifest itself. The dataset hash covers paths and contents, so adding, removing
    or editing any case changes it.
    """
    files: dict[str, str] = {}
    for path in sorted(p for p in dataset_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(dataset_dir).as_posix()
        if rel == MANIFEST_FILENAME:
            continue
        files[rel] = _sha256_path(path)
    combined = "\n".join(f"{rel}  {sha}" for rel, sha in files.items())
    return files, hashlib.sha256(combined.encode("utf-8")).hexdigest()


def write_dataset_manifest(
    *,
    dataset_dir: Path,
    name: str,
    seed: int,
    count: int,
    months: int,
    persona_counts: dict[str, int],
    layout_counts: dict[str, int],
    split: str | None = None,
    seed_range: tuple[int, int] | None = None,
    layouts: dict[str, bool] | None = None,
    images_ratio: float = 0.0,
    degradation: dict[str, object] | None = None,
) -> Path:
    """Write `dataset.json`: settings, mixes, per-file checksums and the dataset fingerprint."""
    files, dataset_sha256 = compute_dataset_fingerprint(dataset_dir)
    manifest = {
        "name": name,
        "split": split,
        "seed": seed,
        "seed_range": list(seed_range) if seed_range else None,
        "generator_version": GENERATOR_VERSION,
        "case_count": count,
        "months": months,
        "images_ratio": images_ratio,
        "degradation": degradation,
        "layouts": layouts or {},
        "persona_mix": persona_counts,
        "layout_mix": layout_counts,
        "files": files,
        "dataset_sha256": dataset_sha256,
    }
    path = dataset_dir / MANIFEST_FILENAME
    path.write_text(canonical_ground_truth_json(manifest), encoding="utf-8")
    return path
