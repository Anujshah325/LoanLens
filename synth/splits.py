"""
synth/splits.py
---------------
Dataset splits for honest evaluation (docs/EVALUATION_PLAN.md EV-01, D-067).

A split fixes three things so a test set can never quietly overlap the data we tuned on:
  - a disjoint master-seed range (case seeds are `seed * 10000 + i`, so different master seeds
    never produce the same case while count < 10000);
  - which bank layouts it may use (`test` uses only the held-out layouts L5-L6, `dev` never
    does);
  - its default image ratio, statement length and scan degradation.
"""

from dataclasses import dataclass

from synth.docs.image_render import HARSH_DEGRADATION, STANDARD_DEGRADATION, DegradationProfile
from synth.layouts.bank_layouts import LAYOUT_SPECS

HELD_OUT_LAYOUTS: tuple[str, ...] = tuple(lid for lid, s in LAYOUT_SPECS.items() if s.held_out)
DEV_LAYOUTS: tuple[str, ...] = tuple(lid for lid, s in LAYOUT_SPECS.items() if not s.held_out)
ALL_LAYOUTS: tuple[str, ...] = tuple(LAYOUT_SPECS)


@dataclass(frozen=True, slots=True)
class SplitSpec:
    name: str
    seed_min: int
    seed_max: int
    allowed_layouts: tuple[str, ...]
    default_images_ratio: float
    default_months: int
    degradation: DegradationProfile
    purpose: str

    def check_seed(self, seed: int) -> None:
        if not self.seed_min <= seed <= self.seed_max:
            raise ValueError(
                f"Split '{self.name}' requires --seed in [{self.seed_min}, {self.seed_max}] "
                f"(got {seed}); seed ranges keep splits from sharing cases."
            )

    def check_layouts(self, layout_ids: list[str]) -> None:
        bad = [lid for lid in layout_ids if lid not in self.allowed_layouts]
        if bad:
            raise ValueError(
                f"Split '{self.name}' may only use layouts {', '.join(self.allowed_layouts)}; "
                f"got {', '.join(bad)}."
            )


SPLITS: dict[str, SplitSpec] = {
    "dev": SplitSpec(
        name="dev",
        seed_min=1,
        seed_max=99_999,
        allowed_layouts=DEV_LAYOUTS,
        default_images_ratio=0.0,
        default_months=12,
        degradation=STANDARD_DEGRADATION,
        purpose="Tune prompts, rules and thresholds freely.",
    ),
    "test": SplitSpec(
        name="test",
        seed_min=100_000,
        seed_max=199_999,
        allowed_layouts=HELD_OUT_LAYOUTS,
        default_images_ratio=0.3,
        default_months=12,
        degradation=STANDARD_DEGRADATION,
        purpose="Held-out headline numbers. Read results only at the end of a fix cycle.",
    ),
    "stress": SplitSpec(
        name="stress",
        seed_min=200_000,
        seed_max=299_999,
        allowed_layouts=ALL_LAYOUTS,
        default_images_ratio=1.0,
        default_months=24,
        degradation=HARSH_DEGRADATION,
        purpose="Robustness: every page scanned, harsher skew/blur, 24-month statements.",
    ),
    "ci": SplitSpec(
        name="ci",
        seed_min=300_000,
        seed_max=399_999,
        allowed_layouts=ALL_LAYOUTS,
        default_images_ratio=0.25,
        default_months=12,
        degradation=STANDARD_DEGRADATION,
        purpose="Small fixed set for the pull-request regression gate (EV-07).",
    ),
}


def get_split(name: str) -> SplitSpec:
    try:
        return SPLITS[name]
    except KeyError:
        raise ValueError(f"Unknown split '{name}'. Valid: {', '.join(SPLITS)}") from None
