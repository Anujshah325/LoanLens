# M02 — Identity & Access

| Status | Phase | Code |
|---|---|---|
| DONE (`BOOTSTRAP_ADMIN_API_KEY`, `reviewers` RBAC, and `GET /auth/me` live; legacy `ADMIN_API_KEY` retained optional in config until P1-14) | 0 (P0-03) + 1 (FQ-1) | `app/api/deps.py`, `migrations/versions/20261201_1845_add_reviewers.py`, `app/repositories/reviewers_repo.py`, `app/services/reviewer_service.py`, `app/api/routers/admin.py`, `app/api/routers/auth.py` |

## 1. Purpose
Know **who** is calling (so audit records name a real person or system) and enforce **what** they may do.

## 2. Responsibilities
- Reviewer accounts with roles (`ADMIN`, `UNDERWRITER`, `INTAKE` — D-024).
- API key issuance, hashing, lookup, rotation, deactivation.
- FastAPI dependencies: `get_current_reviewer`, `require_role(*roles)`.
- Segregation of duties: the reviewer who created an application cannot decide it.
- Bootstrap first admin.
- Audit events for admin actions.

Out of scope (MVP): passwords, SSO/OAuth, multi-tenant orgs, per-application ACLs beyond the rules below.

## 3. Current implementation (legacy)
`verify_api_key` compares `X-API-Key` with `settings.ADMIN_API_KEY` using `hmac.compare_digest`; returns the constant `"admin_user"`; 401 missing, 403 invalid (BUG-10).

## 4. Target design
### 4.1 Key format and storage
- Key = `"ll_" + secrets.token_urlsafe(30)` (≈43 chars). Shown to the caller **once** at creation/rotation.
- Stored: `api_key_prefix` = first 12 characters (unique index, used for lookup), `api_key_hash` = SHA-256 hex of the full key. (Keys are high-entropy random strings, so a fast hash is acceptable; no need for bcrypt.)
- Lookup: take prefix → fetch row → `hmac.compare_digest(sha256(key), row.api_key_hash)` → check `is_active`.
- `last_used_at` updated at most once per minute per reviewer (avoid a write per request).

### 4.2 Dependencies (`app/api/deps.py`)
```python
async def get_current_reviewer(api_key: str | None = Security(api_key_header), db = Depends(get_db)) -> Reviewer
    # missing → UnauthenticatedError (401 ERR_UNAUTHENTICATED); unknown/inactive → InvalidApiKeyError (403)
def require_role(*roles: ReviewerRole) -> Callable[..., Awaitable[Reviewer]]
    # returns a dependency raising ForbiddenError if reviewer.role not in roles
```
Routers declare e.g. `reviewer: Reviewer = Depends(require_role(ReviewerRole.UNDERWRITER))`.

### 4.3 Permission matrix
See [API_SPEC.md](../API_SPEC.md) §1 (authoritative). Additional rules:
- INTAKE can read applications they created (and their submissions) only.
- UNDERWRITER can read all applications, cannot create applications or upload.
- ADMIN can do everything except record decisions.
- Decision rule: `reviewer.role == UNDERWRITER and application.created_by != reviewer.id`.

### 4.4 Bootstrap
On startup, if there is no active ADMIN and `BOOTSTRAP_ADMIN_API_KEY` is set (min 32 chars), create `ADMIN "bootstrap-admin"` with that key's hash, emit `REVIEWER_CREATED` (actor `system:bootstrap`), and log a WARNING recommending rotation. If no admin and no bootstrap key: log WARNING; admin endpoints unusable until configured.

### 4.5 Service functions (`reviewer_service.py`)
| Function | Behaviour |
|---|---|
| `create_reviewer(db, actor, display_name, email, role) -> (Reviewer, plaintext_key)` | Admin only; audit `REVIEWER_CREATED` |
| `rotate_key(db, actor, reviewer_id) -> plaintext_key` | Old key invalid immediately; audit `API_KEY_ROTATED` |
| `deactivate(db, actor, reviewer_id)` | Sets inactive; cannot deactivate the last active admin (`ERR_INVALID_STATE`); audit `REVIEWER_DEACTIVATED` |
| `authenticate(db, key) -> Reviewer` | As 4.1 |
| `serialize_reviewer(reviewer) -> dict` | Safe public JSON profile for admin list endpoints and `GET /api/v1/auth/me` (no key fields) |

### 4.6 Logging/audit rules
Never log keys or hashes. Log reviewer id and role on authentication failures at WARNING with request id (no key prefix either).

## 5. Configuration
`BOOTSTRAP_ADMIN_API_KEY`; legacy `ADMIN_API_KEY` is removed after P0-03 (keep reading it for one release only if the user wants a transition — ask).

## 6. Edge cases
- Two keys with the same prefix: practically impossible; unique index makes creation retry with a new key.
- Deactivated reviewer's past decisions remain valid and attributed.
- Requests during rotation: old key fails immediately (documented behaviour).

## 7. Tests and acceptance (P0-03)
- Missing key 401; wrong key 403; inactive 403; each role allowed/denied per matrix; creator-cannot-decide; last-admin protection; rotation invalidates old key; bootstrap creates admin once and is idempotent; audit events emitted without secrets.

## 8. Dependencies
M01 (config, db, errors), M14 (audit events).
