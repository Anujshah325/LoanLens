"""
eval/dataset_integrity.py
-------------------------
Check that an evaluation dataset is exactly the one the generator wrote (EVALUATION_PLAN EV-01).

Headline numbers are only comparable over time if the test set never changes. The generator
records a SHA-256 for every file plus a dataset fingerprint in `dataset.json`; this module
recomputes them before a run.
"""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from synth.ground_truth import MANIFEST_FILENAME, compute_dataset_fingerprint

logger = logging.getLogger(__name__)

VERIFIED = "verified"
UNVERIFIED = "unverified"  # legacy dataset generated before checksums existed
MODIFIED = "modified"  # checksum mismatch, allowed explicitly for debugging only


class DatasetIntegrityError(RuntimeError):
    """The dataset on disk does not match its manifest."""


@dataclass(frozen=True)
class DatasetIdentity:
    split: str | None
    dataset_sha256: str | None
    integrity: str
    changed_files: tuple[str, ...] = ()

    def as_metadata(self) -> dict[str, object]:
        return {
            "dataset_split": self.split,
            "dataset_sha256": self.dataset_sha256,
            "dataset_integrity": self.integrity,
            "dataset_changed_files": list(self.changed_files[:20]),
        }


def verify_dataset(dataset_dir: Path, *, allow_modified: bool = False) -> DatasetIdentity:
    """
    Recompute the dataset fingerprint and compare it with `dataset.json`.

    - No manifest checksum (legacy dataset): allowed, reported as `unverified`, except for the
      `test` split, which must always be verifiable.
    - Mismatch: raises `DatasetIntegrityError` unless `allow_modified`, then `modified`.
    """
    manifest_path = dataset_dir / MANIFEST_FILENAME
    manifest: dict[str, object] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    split = manifest.get("split") if isinstance(manifest.get("split"), str) else None
    expected_hash = manifest.get("dataset_sha256")
    expected_files = manifest.get("files")

    if not isinstance(expected_hash, str) or not isinstance(expected_files, dict):
        if split == "test":
            raise DatasetIntegrityError(
                f"{dataset_dir} is a test split without checksums; regenerate it."
            )
        logger.warning("Dataset %s has no checksums; results are unverified.", dataset_dir)
        return DatasetIdentity(split=split, dataset_sha256=None, integrity=UNVERIFIED)

    actual_files, actual_hash = compute_dataset_fingerprint(dataset_dir)
    if actual_hash == expected_hash:
        return DatasetIdentity(split=split, dataset_sha256=actual_hash, integrity=VERIFIED)

    changed = sorted(
        {k for k in actual_files if actual_files.get(k) != expected_files.get(k)}
        | {k for k in expected_files if k not in actual_files}
    )
    message = (
        f"{dataset_dir} differs from its manifest ({len(changed)} file(s) changed, e.g. "
        f"{', '.join(changed[:3])}). Regenerate it, or pass --allow-modified-dataset to debug."
    )
    if not allow_modified:
        raise DatasetIntegrityError(message)
    logger.warning(message)
    return DatasetIdentity(
        split=split,
        dataset_sha256=actual_hash,
        integrity=MODIFIED,
        changed_files=tuple(changed),
    )
