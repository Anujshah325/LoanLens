"""
synth/generate.py
-----------------
CLI entry point for generating deterministic synthetic MSME borrower datasets (M16 §7).

Usage:
    uv run python -m synth.generate --seed 42 --count 50 --name dev_v1
    uv run python -m synth.generate --split test --seed 100001 --count 200 --name test_v1

With `--split`, the seed range, allowed bank layouts and defaults (image ratio, statement
length, scan degradation) come from `synth/splits.py` (EVALUATION_PLAN EV-01, D-067).
"""

import argparse
import random
import shutil
from collections import Counter
from pathlib import Path

from synth.docs.builders import assemble_case_documents
from synth.docs.image_render import STANDARD_DEGRADATION
from synth.ground_truth import write_case_outputs, write_dataset_manifest
from synth.layouts.bank_layouts import LAYOUT_SPECS
from synth.ledger_sim import simulate_case
from synth.personas import PHASE1_PERSONAS, SYNTHETIC_BANKS, Persona
from synth.splits import get_split


def _parse_persona_specs(raw: str | None) -> list[list[Persona]]:
    if not raw:
        return []
    specs: list[list[Persona]] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        combo = [Persona(part.strip().upper()) for part in token.split("+") if part.strip()]
        specs.append(combo)
    return specs


def _build_persona_schedule(
    *, count: int, specs: list[list[Persona]], rng: random.Random
) -> list[list[Persona]]:
    if specs:
        return [specs[i % len(specs)] for i in range(count)]

    # Default mix (M16 §7): ~30% CLEAN, rest evenly across other Phase-1 personas;
    # at least one case per persona when count >= len(PHASE1_PERSONAS).
    non_clean = [p for p in PHASE1_PERSONAS if p != Persona.CLEAN]
    clean_count = max(1, round(count * 0.30)) if count > len(non_clean) else 1
    schedule: list[list[Persona]] = [[Persona.CLEAN] for _ in range(min(count, clean_count))]

    idx = 0
    while len(schedule) < count:
        schedule.append([non_clean[idx % len(non_clean)]])
        idx += 1

    rng.shuffle(schedule)
    return schedule


def _prepare_dataset_dir(dataset_dir: Path, *, overwrite: bool) -> None:
    """Refuse to mix a new dataset with files left over from an earlier generation."""
    if dataset_dir.exists() and any(dataset_dir.iterdir()):
        if not overwrite:
            raise FileExistsError(
                f"{dataset_dir} is not empty. Pass overwrite=True (--overwrite) to replace it; "
                "stale cases would otherwise end up in the evaluation and its checksum."
            )
        shutil.rmtree(dataset_dir)
    dataset_dir.mkdir(parents=True, exist_ok=True)


def generate_dataset(
    *,
    seed: int = 42,
    count: int = 50,
    name: str = "dev_v1",
    personas_arg: str | None = None,
    months: int | None = None,
    layouts_arg: str | None = None,
    images_ratio: float | None = None,
    out_dir: Path | None = None,
    split: str | None = None,
    overwrite: bool = False,
) -> Path:
    """Generate `count` synthetic cases deterministically under `out_dir / name`."""
    split_spec = get_split(split) if split else None
    if months is None:
        months = split_spec.default_months if split_spec else 12
    if images_ratio is None:
        images_ratio = split_spec.default_images_ratio if split_spec else 0.0
    degradation = split_spec.degradation if split_spec else STANDARD_DEGRADATION

    if count < 1:
        raise ValueError("count must be >= 1")
    if count >= 10_000:
        raise ValueError("count must be < 10000 (case seeds are seed * 10000 + index)")
    if months < 1:
        raise ValueError("months must be >= 1")
    if not 0.0 <= images_ratio <= 1.0:
        raise ValueError("images_ratio must be in [0.0, 1.0]")

    if layouts_arg:
        layout_ids = [tok.strip().upper() for tok in layouts_arg.split(",") if tok.strip()]
    elif split_spec:
        layout_ids = list(split_spec.allowed_layouts)
    else:
        layout_ids = list(SYNTHETIC_BANKS.keys())
    for lid in layout_ids:
        if lid not in SYNTHETIC_BANKS:
            raise ValueError(f"Unknown layout '{lid}'. Valid: {', '.join(SYNTHETIC_BANKS)}")
    if split_spec:
        split_spec.check_seed(seed)
        split_spec.check_layouts(layout_ids)

    base_out = out_dir if out_dir is not None else Path("synth/output")
    dataset_dir = base_out / name
    _prepare_dataset_dir(dataset_dir, overwrite=overwrite)

    master_rng = random.Random(seed)
    parsed_specs = _parse_persona_specs(personas_arg)
    persona_schedule = _build_persona_schedule(count=count, specs=parsed_specs, rng=master_rng)

    persona_counts: Counter[str] = Counter()
    layout_counts: Counter[str] = Counter()

    for i in range(count):
        case_id = f"case_{i + 1:04d}"
        case_seed = seed * 10000 + (i + 1)
        case_rng = random.Random(case_seed)
        personas = persona_schedule[i]
        layout_id = layout_ids[i % len(layout_ids)]
        bank = SYNTHETIC_BANKS[layout_id]

        sim_case = simulate_case(
            case_id=case_id,
            seed=case_seed,
            personas=personas,
            bank=bank,
            months=months,
        )
        combined_pdf, ground_truth, per_doc_files, files_manifest = assemble_case_documents(
            sim_case, case_rng, images_ratio=images_ratio, degradation=degradation
        )
        write_case_outputs(
            dataset_dir=dataset_dir,
            case_id=case_id,
            combined_pdf=combined_pdf,
            ground_truth=ground_truth,
            per_doc_files=per_doc_files,
            files_manifest=files_manifest,
        )
        for p in personas:
            persona_counts[p.value] += 1
        layout_counts[layout_id] += 1

    write_dataset_manifest(
        dataset_dir=dataset_dir,
        name=name,
        seed=seed,
        count=count,
        months=months,
        persona_counts=dict(sorted(persona_counts.items())),
        layout_counts=dict(sorted(layout_counts.items())),
        split=split_spec.name if split_spec else None,
        seed_range=(split_spec.seed_min, split_spec.seed_max) if split_spec else None,
        layouts={lid: LAYOUT_SPECS[lid].held_out for lid in sorted(set(layout_ids))},
        images_ratio=images_ratio,
        degradation=degradation.as_dict(),
    )
    return dataset_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="LoanLens Synthetic Dataset Generator (M16)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--name", type=str, default="dev_v1")
    parser.add_argument("--personas", type=str, default=None)
    parser.add_argument("--months", type=int, default=None)
    parser.add_argument("--layouts", type=str, default=None)
    parser.add_argument("--images-ratio", type=float, default=None)
    parser.add_argument("--out-dir", type=Path, default=Path("synth/output"))
    parser.add_argument("--split", choices=["dev", "test", "stress", "ci"], default=None)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()

    out_path = generate_dataset(
        seed=args.seed,
        count=args.count,
        name=args.name,
        personas_arg=args.personas,
        months=args.months,
        layouts_arg=args.layouts,
        images_ratio=args.images_ratio,
        out_dir=args.out_dir,
        split=args.split,
        overwrite=args.overwrite,
    )
    print(f"Generated {args.count} synthetic cases at {out_path}")


if __name__ == "__main__":
    main()
