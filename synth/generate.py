"""
synth/generate.py
-----------------
CLI entry point for generating deterministic synthetic MSME borrower datasets (M16 §7).

Usage:
    uv run python -m synth.generate --seed 42 --count 50 --name dev_v1
"""

import argparse
import random
from collections import Counter
from pathlib import Path

from synth.docs.builders import assemble_case_documents
from synth.ground_truth import write_case_outputs, write_dataset_manifest
from synth.ledger_sim import simulate_case
from synth.personas import PHASE1_PERSONAS, SYNTHETIC_BANKS, Persona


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


def generate_dataset(
    *,
    seed: int = 42,
    count: int = 50,
    name: str = "dev_v1",
    personas_arg: str | None = None,
    months: int = 12,
    layouts_arg: str | None = None,
    images_ratio: float = 0.0,
    out_dir: Path | None = None,
) -> Path:
    """Generate `count` synthetic cases deterministically under `out_dir / name`."""
    if count < 1:
        raise ValueError("count must be >= 1")
    if months < 1:
        raise ValueError("months must be >= 1")
    if not 0.0 <= images_ratio <= 1.0:
        raise ValueError("images_ratio must be in [0.0, 1.0]")

    base_out = out_dir if out_dir is not None else Path("synth/output")
    dataset_dir = base_out / name

    layout_ids = (
        [tok.strip().upper() for tok in layouts_arg.split(",") if tok.strip()]
        if layouts_arg
        else list(SYNTHETIC_BANKS.keys())
    )
    for lid in layout_ids:
        if lid not in SYNTHETIC_BANKS:
            raise ValueError(f"Unknown layout '{lid}'. Valid: {', '.join(SYNTHETIC_BANKS)}")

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
            sim_case, case_rng, images_ratio=images_ratio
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
    )
    return dataset_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="LoanLens Synthetic Dataset Generator (M16)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--name", type=str, default="dev_v1")
    parser.add_argument("--personas", type=str, default=None)
    parser.add_argument("--months", type=int, default=12)
    parser.add_argument("--layouts", type=str, default=None)
    parser.add_argument("--images-ratio", type=float, default=0.0)
    parser.add_argument("--out-dir", type=Path, default=Path("synth/output"))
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
    )
    print(f"Generated {args.count} synthetic cases at {out_path}")


if __name__ == "__main__":
    main()
