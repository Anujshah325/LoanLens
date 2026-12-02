# M14 — Audit Ledger

| Status | Phase | Code |
|---|---|---|
| DONE (`audit_events` v2; legacy `strict_audit_ledger` retained read-only until P1-14) | 0 (P0-02) | `migrations/` (table + triggers), `app/services/audit_service.py`, `app/repositories/audit_repo.py`, `app/api/routers/audit.py` |

## 1. Purpose
An **append-only, tamper-evident** record of every state-changing event, so a lender or auditor can prove who did what, when, on which file and under which policy — and detect any later modification or deletion.

## 2. Responsibilities
- `audit_events` table, hash-chain trigger, update/delete prevention.
- `append_event()` used by all modules (in the caller's transaction).
- Canonical JSON and payload hashing.
- Chain verification and read endpoints.

## 3. Design (D-017)
### 3.1 Canonical JSON (Python, `audit_service.canonical_json`)
```python
def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
```
- Payload values allowed: `str`, `int`, `bool`, `None`, `list`, `dict` with `str` keys. **Floats are rejected** (`ValueError`); `Decimal`, `UUID`, `date`, `datetime` must be converted to strings by the caller (helper `to_audit_value()` does it: Decimal → `str(d)`, UUID → `str(u)`, date → ISO, datetime → UTC ISO with `Z`).
- `payload_hash = sha256(canonical_json(payload).encode("utf-8")).hexdigest()`.
These rules guarantee that the payload read back from JSONB re-serialises to the same string (JSONB normalises key order and whitespace; we only use types that round-trip exactly).

### 3.2 Table
As [DATA_MODEL.md](../DATA_MODEL.md) §2.15, with one clarification: **`seq` is `BIGINT PRIMARY KEY` assigned by the trigger** under the advisory lock (not BIGSERIAL), so chain order and `seq` order are always identical even with concurrent writers.

### 3.3 Insert trigger (Postgres)
```sql
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE OR REPLACE FUNCTION audit_events_before_insert() RETURNS trigger AS $$
DECLARE
  last_seq  BIGINT;
  last_hash TEXT;
BEGIN
  -- Serialise all audit inserts until the end of this transaction.
  PERFORM pg_advisory_xact_lock(720100100);

  SELECT seq, self_hash INTO last_seq, last_hash
  FROM audit_events ORDER BY seq DESC LIMIT 1;

  NEW.seq       := COALESCE(last_seq, 0) + 1;
  NEW.prev_hash := COALESCE(last_hash, repeat('0', 64));
  NEW.self_hash := encode(digest(concat_ws('|',
        NEW.seq::text,
        NEW.event_id::text,
        NEW.event_type,
        COALESCE(NEW.application_id::text, ''),
        COALESCE(NEW.analysis_run_id::text, ''),
        NEW.actor_type,
        NEW.actor_id,
        to_char(NEW.occurred_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        NEW.payload_hash,
        NEW.prev_hash), 'sha256'), 'hex');
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_events_hash BEFORE INSERT ON audit_events
FOR EACH ROW EXECUTE FUNCTION audit_events_before_insert();

CREATE OR REPLACE FUNCTION audit_events_block_change() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_events is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_events_no_update BEFORE UPDATE OR DELETE ON audit_events
FOR EACH ROW EXECUTE FUNCTION audit_events_block_change();
-- Also: REVOKE UPDATE, DELETE, TRUNCATE ON audit_events FROM <app_role>; (deployment step, P4-06)
```
Notes:
- `concat_ws('|', …)` with explicit separators fixes BUG-17. Fields cannot contain `|` ambiguity issues because each field is fixed-format (UUIDs, enums, hex) except `actor_id`, which is restricted to `[A-Za-z0-9:_-]`.
- Requires the default `READ COMMITTED` isolation (each statement in the function sees committed rows after the lock is obtained). Do not run audit inserts in `SERIALIZABLE` transactions.
- Any app-supplied `seq`, `prev_hash`, `self_hash` are overwritten.

### 3.4 Python verifier (must mirror the trigger exactly)
```python
def expected_self_hash(e: AuditEventRow) -> str:
    parts = [str(e.seq), str(e.event_id), e.event_type, str(e.application_id or ""), str(e.analysis_run_id or ""),
             e.actor_type, e.actor_id, e.occurred_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
             e.payload_hash, e.prev_hash]
    return sha256("|".join(parts).encode("utf-8")).hexdigest()

async def verify_chain(db, from_seq: int = 1, to_seq: int | None = None) -> VerifyResult
```
Checks, streaming rows in `seq` order (batches of 1,000):
1. `SEQ_GAP`: seq must be previous + 1 (first = `from_seq`; a missing row = deletion).
2. `PREV_LINK_MISMATCH`: `prev_hash` == previous row's `self_hash` (for `from_seq > 1`, read row `from_seq − 1` first; for seq 1, 64 zeros).
3. `PAYLOAD_HASH_MISMATCH`: `sha256(canonical_json(payload))` == `payload_hash`.
4. `HASH_MISMATCH`: `expected_self_hash(row)` == `self_hash`.
Result: `chain_intact`, `events_checked`, `first_broken_seq`, `problems[]` (max 100 listed).
Note on `concat_ws`: it skips NULL arguments but not empty strings; all arguments are non-NULL (COALESCE), so the Python join is equivalent.

### 3.5 `append_event`
```python
async def append_event(db: AsyncSession, *, event_type: AuditEventType, actor: Actor, payload: dict,
                       application_id: UUID | None = None, analysis_run_id: UUID | None = None) -> None
```
- Validates payload types, computes `payload_hash`, sets `event_id = uuid4()`, `occurred_at = now(UTC)` truncated to microseconds.
- Adds to the **caller's session**; it is committed with the caller's business change (atomic: no event without the change, no change without the event).
- `Actor`: `Actor.reviewer(reviewer_id)` → (`REVIEWER`, str(uuid)); `Actor.system("ingestion")` → (`SYSTEM`, `system:ingestion`).

### 3.6 Events
Catalogue in [DATA_MODEL.md](../DATA_MODEL.md) §4. Never include secrets; hash free-text comments (`comments_hash`) rather than storing them twice (the text lives in `decisions`).

## 4. Endpoints
API_SPEC §2.6: `GET /applications/{id}/audit`, `GET /audit/verify`, `GET /applications/{id}/audit/verify`.

## 5. Legacy
`strict_audit_ledger` stays read-only (D-023). During Phase 0, the legacy resume path additionally writes `DECISION_RECORDED` events to `audit_events`. The legacy `/audit/ledger/{borrower_id}` and `/audit/verify/{borrower_id}` endpoints are removed in P1-14 (with approval).

## 6. Tests and acceptance (P0-02)
- Unit: canonical JSON (key order, unicode, nested), float rejection, `to_audit_value`, `expected_self_hash` against a known vector.
- `@pytest.mark.postgres` (needs `TEST_DATABASE_URL`): insert N events (including two concurrent transactions) → verify intact; UPDATE/DELETE raise; tamper simulation (in the test DB: `ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update`, modify payload, re-enable) → verifier reports `PAYLOAD_HASH_MISMATCH` at that seq; delete simulation → `SEQ_GAP`.
- Python and SQL hash agree on the same row (the core regression test for BUG-01).

## 7. Dependencies
M01. Used by M02, M03, M04, M11, M12, M13.
