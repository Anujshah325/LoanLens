"""
app/services/policy_service.py
------------------------------
M11 policy profile loading, versioning and lookup.

* Reads `policies/profiles/*.yaml` (yaml.safe_load only — never eval, R-18/D-019).
* Validates each file into `PolicyProfileSpec`; any invalid file stops startup (M11 §4).
* Snapshots profiles into `policy_profiles` with a content hash:
    - same (key, version) + same hash → no-op (re-activated if it was inactive);
    - same (key, version) + different hash → error "changed without version bump";
    - new version → inserted and activated, older versions of the key deactivated;
    - key no longer on disk → its versions are deactivated (rows kept for history).
* Emits POLICY_PROFILE_LOADED audit events (M14).
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError, PolicyProfileNotFoundError
from app.domain.enums import AuditEventType
from app.engine.policy import PolicyProfileSpec, PolicyValidationError, validate_profile
from app.repositories.policies_repo import (
    PolicyProfile,
    deactivate_policy_profiles,
    get_active_policy_profile,
    get_policy_profile_by_id,
    get_policy_profile_by_version,
    insert_policy_profile,
    list_active_policy_profiles,
)
from app.services.audit_service import Actor, append_event, canonical_json

logger = logging.getLogger(__name__)

_ACTOR = Actor.system("policy_loader")


@dataclass(frozen=True, slots=True)
class LoadedProfile:
    """A validated profile read from disk, with its canonical content and hash."""

    spec: PolicyProfileSpec
    content: dict[str, Any]
    content_hash: str
    source: str


@dataclass(frozen=True, slots=True)
class SyncReport:
    inserted: list[str]
    unchanged: list[str]
    reactivated: list[str]
    deactivated_keys: list[str]


def content_of(spec: PolicyProfileSpec) -> dict[str, Any]:
    """Canonical JSON-safe content: decimals as strings, enums as values, no floats.
    Hashing this (not the raw YAML) means comments/formatting never change the hash."""
    return spec.model_dump(mode="json")


def hash_content(content: dict[str, Any]) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(content).encode("utf-8")).hexdigest()


def parse_profile_text(text: str, *, source: str = "<profile>") -> PolicyProfileSpec:
    """Parse YAML text and validate it as a policy profile."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise PolicyValidationError(f"Invalid YAML in policy profile {source}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyValidationError(f"Policy profile {source} must be a YAML mapping.")
    return validate_profile(data, source=source)


def load_profile_file(path: Path) -> LoadedProfile:
    spec = parse_profile_text(path.read_text(encoding="utf-8"), source=str(path))
    content = content_of(spec)
    return LoadedProfile(
        spec=spec, content=content, content_hash=hash_content(content), source=str(path)
    )


def load_profiles_from_dir(directory: str | Path) -> list[LoadedProfile]:
    """Read and validate every *.yaml/*.yml file. Raises on the first invalid file or a
    profile_key defined twice."""
    root = Path(directory)
    if not root.is_dir():
        raise PolicyValidationError(f"POLICY_PROFILES_DIR '{root}' does not exist.")
    files = sorted([*root.glob("*.yaml"), *root.glob("*.yml")])
    loaded = [load_profile_file(p) for p in files]
    seen: dict[str, str] = {}
    for item in loaded:
        key = item.spec.profile_key
        if key in seen:
            raise PolicyValidationError(
                f"profile_key '{key}' is defined in both {seen[key]} and {item.source}."
            )
        seen[key] = item.source
    if not loaded:
        logger.warning("No policy profiles found in %s; applications cannot be created.", root)
    return loaded


async def sync_profiles(db: AsyncSession, loaded: list[LoadedProfile]) -> SyncReport:
    """Snapshot loaded profiles into the DB (rules in the module docstring). Commits."""
    inserted: list[str] = []
    unchanged: list[str] = []
    reactivated: list[str] = []

    for item in loaded:
        spec = item.spec
        label = f"{spec.profile_key}@{spec.version}"
        existing = await get_policy_profile_by_version(db, spec.profile_key, spec.version)

        if existing is not None:
            if existing.content_hash != item.content_hash:
                raise PolicyValidationError(
                    f"Policy profile {label} ({item.source}) changed without a version bump. "
                    "Bump `version` in the file; existing versions are immutable (R-14)."
                )
            if existing.is_active:
                unchanged.append(label)
                continue
            # The file on disk is the source of truth: re-activate this version.
            await deactivate_policy_profiles(db, spec.profile_key)
            existing.is_active = True
            await db.flush()
            reactivated.append(label)
            action = "REACTIVATED"
        else:
            await deactivate_policy_profiles(db, spec.profile_key)
            await insert_policy_profile(
                db,
                PolicyProfile(
                    id=uuid.uuid4(),
                    profile_key=spec.profile_key,
                    version=spec.version,
                    name=spec.name,
                    content=item.content,
                    content_hash=item.content_hash,
                    is_active=True,
                    loaded_at=datetime.now(UTC),
                ),
            )
            inserted.append(label)
            action = "LOADED"

        await append_event(
            db,
            event_type=AuditEventType.POLICY_PROFILE_LOADED,
            actor=_ACTOR,
            payload={
                "profile_key": spec.profile_key,
                "version": spec.version,
                "content_hash": item.content_hash,
                "action": action,
            },
        )

    on_disk = {item.spec.profile_key for item in loaded}
    deactivated_keys: list[str] = []
    for row in await list_active_policy_profiles(db):
        if row.profile_key not in on_disk:
            await deactivate_policy_profiles(db, row.profile_key)
            deactivated_keys.append(row.profile_key)
            logger.warning(
                "Policy profile '%s' is no longer on disk; deactivated (history kept).",
                row.profile_key,
            )

    await db.commit()
    report = SyncReport(inserted, unchanged, reactivated, deactivated_keys)
    logger.info(
        "Policy profiles synced: inserted=%s unchanged=%s reactivated=%s deactivated=%s",
        inserted,
        unchanged,
        reactivated,
        deactivated_keys,
    )
    return report


async def get_active_profile(
    db: AsyncSession, profile_key: str
) -> tuple[PolicyProfile, PolicyProfileSpec]:
    """Active profile row + parsed spec for `profile_key` (M03 validation, M12 run pinning)."""
    row = await get_active_policy_profile(db, profile_key)
    if row is None:
        raise PolicyProfileNotFoundError(
            f"No active policy profile '{profile_key}'.",
            details={"policy_profile_key": profile_key},
        )
    return row, PolicyProfileSpec.model_validate(row.content)


async def get_profile_by_id(
    db: AsyncSession, profile_id: uuid.UUID
) -> tuple[PolicyProfile, PolicyProfileSpec]:
    """Exact profile version used by an analysis run (reproducibility, R-14)."""
    row = await get_policy_profile_by_id(db, profile_id)
    if row is None:
        raise NotFoundError(f"Policy profile '{profile_id}' not found.")
    return row, PolicyProfileSpec.model_validate(row.content)


async def get_profile_version(
    db: AsyncSession, profile_key: str, version: str
) -> tuple[PolicyProfile, PolicyProfileSpec]:
    row = await get_policy_profile_by_version(db, profile_key, version)
    if row is None:
        raise NotFoundError(
            f"Policy profile '{profile_key}' version '{version}' not found.",
            details={"policy_profile_key": profile_key, "version": version},
        )
    return row, PolicyProfileSpec.model_validate(row.content)


async def list_active_profiles(db: AsyncSession) -> list[tuple[PolicyProfile, PolicyProfileSpec]]:
    return [
        (row, PolicyProfileSpec.model_validate(row.content))
        for row in await list_active_policy_profiles(db)
    ]
