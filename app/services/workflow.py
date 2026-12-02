"""
app/services/workflow.py
------------------------
GovernanceAI — LangGraph orchestration for the financial document review pipeline.

Architecture overview
---------------------
  START
    │
    ▼
[validate]  ─── Pydantic validation of FinLens extracted evidence
    │
    ▼
[cross_examiner] ─── Agent 1 (Detective): Flags anomalies, grouped by risk category.
    │                Observability: LangSmith traces every token; MLflow logs lineage.
    │
    ▼
[proposal_generator] ─── Agent 2 (Architect): Proposes corrective field changes.
    │
    ▼
[risk_tiering] ─── Deterministic rule engine assigns Tier 1-4.
    │
    ├── risk_tier 1-2 ─────────────────────────────► [execute]
    │
    └── risk_tier 3-4 (high/critical) ──► [human_gate] ──► [execute]
                                               │
                                    interrupt() saves full state
                                    to PostgreSQL checkpointer.
                                    Resumed via POST /api/v1/workflows/{thread_id}/resume

Prompt strategy
---------------
All prompts live in app/services/prompts.py and are imported here.
This decouples prompt iteration (product concern) from workflow logic (engineering concern).
"""

import json
import logging
import os
from typing import TypedDict, Optional, Any

import mlflow
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.core.config import settings
from app.models.schemas import FinancialEvidence, IdentifiedAnomalies, ProposedDiff, ChunkAnomalies
from app.services.llm import build_llm, get_llm, llm_identity, llm_retry
from app.services.prompts import (
    CROSS_EXAMINER_SYSTEM_PROMPT,
    CROSS_EXAMINER_USER_PROMPT,
    MAP_CROSS_EXAMINER_SYSTEM_PROMPT,
    MAP_CROSS_EXAMINER_USER_PROMPT,
    REDUCE_CROSS_REFERENCE_SYSTEM_PROMPT,
    REDUCE_CROSS_REFERENCE_USER_PROMPT,
    PROPOSAL_GENERATOR_SYSTEM_PROMPT,
    PROPOSAL_GENERATOR_USER_PROMPT,
    PROMPT_VERSION,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# AI HARNESS SETUP
# ---------------------------------------------------------------------------

def _configure_harness() -> None:
    """Configures LangSmith and MLflow observability at module load time."""
    if settings.LANGCHAIN_TRACING_V2.lower() == "true":
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
        if settings.LANGCHAIN_API_KEY:
            os.environ["LANGCHAIN_API_KEY"] = settings.LANGCHAIN_API_KEY
        os.environ["LANGCHAIN_PROJECT"] = settings.LANGCHAIN_PROJECT
        logger.info(
            "LangSmith AI harness ENABLED — project: '%s'", settings.LANGCHAIN_PROJECT
        )
    else:
        logger.info(
            "LangSmith tracing DISABLED. Set LANGCHAIN_TRACING_V2=true to enable."
        )

    try:
        import requests
        # Ping the tracking server with a fast timeout to avoid hanging startup
        # if the MLflow UI is not running. urllib3 otherwise retries for minutes.
        tracking_uri = settings.MLFLOW_TRACKING_URI
        if tracking_uri.startswith("http"):
            requests.get(f"{tracking_uri.rstrip('/')}/api/2.0/mlflow/experiments/list", timeout=1.0)

        mlflow.set_tracking_uri(tracking_uri)
        mlflow.set_experiment(settings.LANGCHAIN_PROJECT)
        mlflow.langchain.autolog()
        logger.info(
            "MLflow AI harness ENABLED — tracking URI: '%s'", tracking_uri
        )
    except Exception as exc:
        logger.warning("MLflow harness could not be configured (server offline?): %s", exc)


# ---------------------------------------------------------------------------
# LANGGRAPH STATE
# ---------------------------------------------------------------------------

# The entire AgenticState uses only JSON-native types (dict, list, str, int, None).
# Storing Pydantic models directly causes LangGraph's msgpack checkpointer to
# emit 'Deserializing unregistered type' warnings and will be blocked in future
# LangGraph versions. All Pydantic objects are serialised via .model_dump() before
# being placed into state, and reconstructed from dict inside each node.
from operator import add
from typing import Annotated
from langgraph.types import Send

class AgenticState(TypedDict):
    borrower_id: str
    evidence: dict                     # Raw evidence dict from the DB
    financial_data: Optional[dict]     # FinancialEvidence.model_dump() — plain dict
    identified_anomalies: Optional[dict]   # IdentifiedAnomalies.model_dump()
    chunk_anomalies: Annotated[list[dict], add]  # For Map-Reduce fan-out/fan-in
    proposed_diff: Optional[dict]          # ProposedDiff.model_dump()
    risk_tier: Optional[int]
    status: str

class MapState(TypedDict):
    chunk_path: str
    document_id: str

# ---------------------------------------------------------------------------
# LLM FACTORY — built once at module load, reused across all requests.
# ---------------------------------------------------------------------------

# Tier at or above which the workflow pauses for human review.
HUMAN_REVIEW_TIER_THRESHOLD = 3


def _build_llm():
    """Delegate to app.services.llm.build_llm."""
    return build_llm()


def _get_llm():
    """Lazy accessor delegating to app.services.llm.get_llm."""
    return get_llm()


_llm_retry = llm_retry

def _get_evidence(state: AgenticState) -> Optional[FinancialEvidence]:
    """
    Reconstructs the FinancialEvidence Pydantic model from the plain dict stored
    in state. This indirection is necessary because AgenticState must contain only
    JSON-native types for LangGraph's msgpack checkpointer to serialise cleanly.
    """
    raw = state.get("financial_data")
    if raw is None:
        return None
    return FinancialEvidence(**raw)


def _system_anomaly(flag: str, ref: str = "system", severity: str = "HIGH") -> dict:
    """Build a neutral SYSTEM anomaly dict compatible with IdentifiedAnomalies."""
    return {
        "transaction_ref": ref,
        "date": None,
        "amount": None,
        "flag": flag,
        "severity": severity,
    }


def _merge_system_anomaly(
    existing: Optional[dict], flag: str, ref: str = "system", severity: str = "HIGH"
) -> dict:
    """Return a copy of IdentifiedAnomalies dict with an added SYSTEM anomaly."""
    base = dict(existing) if existing else {}
    by_cat = {k: list(v) for k, v in base.get("anomalies_by_category", {}).items()}
    by_cat.setdefault("SYSTEM", []).append(_system_anomaly(flag, ref=ref, severity=severity))
    total = sum(len(items) for items in by_cat.values())
    return {"anomalies_by_category": by_cat, "total_anomalies": total}


# ---------------------------------------------------------------------------
# NODE 1: Evidence Validation
# ---------------------------------------------------------------------------

def validate_evidence(state: AgenticState) -> dict:
    """
    Deserialises the raw evidence dict from the database into a typed
    FinancialEvidence model. Validation failures record a SYSTEM anomaly
    and route toward human review with tier >= 3 (R-12).
    """
    logger.info("[ validate ] Running FinLens evidence validation...")
    raw = state.get("evidence", {})
    try:
        validated = FinancialEvidence(**raw)
        logger.info(
            "[ validate ] ✓ Evidence validated — document_id=%s, borrower_id=%s",
            validated.document_id,
            state.get("borrower_id"),
        )
        return {
            "financial_data": validated.model_dump(mode="json"),
            "status": "evidence_validated",
        }
    except Exception as exc:
        logger.error("[ validate ] ✗ Validation failed: %s", exc)
        return {
            "financial_data": None,
            "identified_anomalies": _merge_system_anomaly(
                state.get("identified_anomalies"),
                f"Evidence validation failed ({type(exc).__name__}).",
                ref="evidence",
            ),
            "status": f"validation_error: {exc}",
        }

def route_document_size(state: AgenticState):
    """
    Checks the evidence to see if it's a large document.
    Missing/invalid evidence -> risk_tiering (with SYSTEM anomaly, tier >= 3)
    Small documents -> cross_examiner (fast path)
    Large documents -> map_cross_examiner (Map-Reduce path)
    """
    evidence = _get_evidence(state)
    if not evidence:
        return "risk_tiering"

    extracted = evidence.extracted_entities
    if extracted.get("is_large_doc"):
        chunks = extracted.get("chunks", [])
        if chunks:
            return [
                Send("map_cross_examiner", {"chunk_path": chunk, "document_id": evidence.document_id})
                for chunk in chunks
            ]
    return "cross_examiner"
# NODE 2: Cross-Examiner (The Detective)
# ---------------------------------------------------------------------------

def run_cross_examiner(state: AgenticState) -> dict:
    """
    Agent 1: Compares extracted financial figures against document content to
    identify anomalies. Returns a structured IdentifiedAnomalies dict grouped
    by risk category (e.g. revenue_inflation, undeclared_debt).

    MLflow tracking: Opens a named parent run and logs prompt_version plus
    result metrics. The autologged LangChain call nests under this parent run,
    so you can filter the MLflow UI by prompt_version to compare experiments.
    """
    evidence = _get_evidence(state)
    if not evidence:
        return {"status": "error_no_evidence"}

    logger.info("[ cross_examiner ] Initiating Detective node (prompt_version=%s)...", PROMPT_VERSION)
    llm = _get_llm()
    if not llm:
        # Mock mode for unit tests — return structured mock matching the schema.
        mock = IdentifiedAnomalies(
            anomalies_by_category={"mock": []},
            total_anomalies=0,
        )
        return {"identified_anomalies": mock.model_dump(), "status": "anomalies_flagged"}

    metadata = (
        f"<document_id>{evidence.document_id}</document_id>\n"
        f"<extracted_revenue>{evidence.total_revenue}</extracted_revenue>\n"
        f"<extracted_expenses>{evidence.total_expenses}</extracted_expenses>"
    )
    formatted_user_prompt = CROSS_EXAMINER_USER_PROMPT.format(
        metadata=metadata,
        full_markdown=evidence.extracted_entities.get("full_markdown", ""),
    )

    messages = [
        SystemMessage(content=CROSS_EXAMINER_SYSTEM_PROMPT),
        HumanMessage(content=formatted_user_prompt),
    ]

    structured_llm = llm.with_structured_output(IdentifiedAnomalies)
    try:
        # Open a named MLflow run so every LLM call is tagged with the prompt
        # version that produced it. The autologged LangChain run nests under this
        # parent, letting you filter & compare experiments by version in the UI.
        with mlflow.start_run(
            run_name=f"cross_examiner_{PROMPT_VERSION}",
            nested=True,
        ):
            mlflow.set_tags({
                "agent": "cross_examiner",
                "borrower_id": state.get("borrower_id", "unknown"),
            })
            mlflow.log_params({
                "prompt_version": PROMPT_VERSION,
                "agent_name": "cross_examiner",
                "llm_provider": llm_identity()[0],
                "llm_model": llm_identity()[1] or "mock",
            })

            # _llm_retry wraps the call with exponential backoff — handles
            # transient 429 rate-limit and 503 service-unavailable errors.
            invoke_with_retry = _llm_retry(structured_llm.invoke)
            result: IdentifiedAnomalies = invoke_with_retry(messages)

            # Log result metrics so you can compare anomaly detection rates
            # across prompt versions in the MLflow Experiments view.
            mlflow.log_metrics({
                "total_anomalies": result.total_anomalies,
                "anomaly_categories": len(result.anomalies_by_category),
            })

        logger.info(
            "[ cross_examiner ] ✓ Found %d anomalies across %d categories.",
            result.total_anomalies,
            len(result.anomalies_by_category),
        )
        return {"identified_anomalies": result.model_dump(), "status": "anomalies_flagged"}
    except Exception as exc:
        logger.exception("[ cross_examiner ] ✗ LLM structured-output failed: %s", exc)
        return {
            "identified_anomalies": _merge_system_anomaly(
                state.get("identified_anomalies"),
                f"Cross-examiner LLM call failed ({type(exc).__name__}).",
                ref="cross_examiner",
            ),
            "status": f"llm_error: {exc}",
        }


# ---------------------------------------------------------------------------
# MAP-REDUCE NODES (Agent 1 for Large Docs)
# ---------------------------------------------------------------------------

def map_cross_examiner(state: MapState) -> dict:
    """Agent 1-Map: Analyzes a single chunk of a large document."""
    chunk_path = state["chunk_path"]
    logger.info("[ map ] Analyzing chunk: %s", chunk_path)
    
    # Load chunk data
    try:
        with open(chunk_path, "r", encoding="utf-8") as f:
            chunk_data = json.load(f)
    except Exception as exc:
        logger.error("[ map ] Failed to load chunk %s: %s", chunk_path, exc)
        return {
            "chunk_anomalies": [
                {
                    "chunk_index": -1,
                    "anomalies": [
                        _system_anomaly(
                            f"Chunk read failed ({type(exc).__name__}).",
                            ref=str(chunk_path),
                        )
                    ],
                }
            ]
        }
        
    llm = _get_llm()
    if not llm:
        return {"chunk_anomalies": [{"chunk_index": chunk_data["chunk_index"], "anomalies": []}]}

    formatted_user_prompt = MAP_CROSS_EXAMINER_USER_PROMPT.format(
        chunk_index=chunk_data["chunk_index"],
        section_title=chunk_data.get("section_title", "Unknown"),
        chunk_text=chunk_data.get("text", "")
    )
    
    messages = [
        SystemMessage(content=MAP_CROSS_EXAMINER_SYSTEM_PROMPT),
        HumanMessage(content=formatted_user_prompt),
    ]
    
    structured_llm = llm.with_structured_output(ChunkAnomalies)
    try:
        invoke_with_retry = _llm_retry(structured_llm.invoke)
        result: ChunkAnomalies = invoke_with_retry(messages)
        return {"chunk_anomalies": [result.model_dump()]}
    except Exception as exc:
        logger.exception("[ map ] LLM failed for chunk %s: %s", chunk_path, exc)
        return {
            "chunk_anomalies": [
                {
                    "chunk_index": chunk_data.get("chunk_index", -1),
                    "anomalies": [
                        _system_anomaly(
                            f"Map cross-examiner LLM call failed ({type(exc).__name__}).",
                            ref=f"chunk:{chunk_data.get('chunk_index', -1)}",
                        )
                    ],
                }
            ]
        }

def reduce_cross_reference(state: AgenticState) -> dict:
    """
    Agent 1-Reduce: Aggregates anomalies from all chunks, performs cross-reference checks,
    and produces the final IdentifiedAnomalies dict.
    """
    logger.info("[ reduce ] Aggregating anomalies from %d chunks...", len(state.get("chunk_anomalies", [])))
    
    chunk_anomalies = state.get("chunk_anomalies", [])
    
    llm = _get_llm()
    if not llm:
        mock = IdentifiedAnomalies(anomalies_by_category={"mock": []}, total_anomalies=0)
        return {"identified_anomalies": mock.model_dump(), "status": "anomalies_flagged_reduce"}

    formatted_user_prompt = REDUCE_CROSS_REFERENCE_USER_PROMPT.format(
        chunk_anomalies_json=json.dumps(chunk_anomalies, indent=2)
    )
    
    messages = [
        SystemMessage(content=REDUCE_CROSS_REFERENCE_SYSTEM_PROMPT),
        HumanMessage(content=formatted_user_prompt),
    ]
    
    structured_llm = llm.with_structured_output(IdentifiedAnomalies)
    try:
        with mlflow.start_run(run_name=f"reduce_cross_ref_{PROMPT_VERSION}", nested=True):
            invoke_with_retry = _llm_retry(structured_llm.invoke)
            result: IdentifiedAnomalies = invoke_with_retry(messages)
        
        logger.info("[ reduce ] ✓ Found %d aggregated anomalies.", result.total_anomalies)
        return {"identified_anomalies": result.model_dump(), "status": "anomalies_flagged"}
    except Exception as exc:
        logger.exception("[ reduce ] ✗ LLM structured-output failed: %s", exc)
        return {
            "identified_anomalies": _merge_system_anomaly(
                state.get("identified_anomalies"),
                f"Reduce cross-reference LLM call failed ({type(exc).__name__}).",
                ref="reduce_cross_reference",
            ),
            "status": f"llm_error: {exc}",
        }

# ---------------------------------------------------------------------------
# NODE 3: Proposal Generator (The Architect)
# ---------------------------------------------------------------------------

def run_proposal_generator(state: AgenticState) -> dict:
    """
    Agent 2: Reads the anomalies flagged by the Detective and produces a
    structured ProposedDiff — a list of field corrections with a concise
    two-sentence reason for the underwriter.

    MLflow tracking: Opens a named parent run and logs prompt_version plus
    result metrics. The autologged LangChain call nests under this parent run.
    """
    evidence = _get_evidence(state)
    anomalies: Optional[dict] = state.get("identified_anomalies")
    if not evidence:
        return {"status": "error_no_evidence"}

    logger.info("[ proposal_gen ] Initiating Architect node (prompt_version=%s)...", PROMPT_VERSION)
    llm = _get_llm()
    if not llm:
        mock = ProposedDiff(field_changes=[], reason="Mock proposal — no LLM configured.")
        return {"proposed_diff": mock.model_dump(), "status": "proposal_generated"}

    metadata = (
        f"<document_id>{evidence.document_id}</document_id>\n"
        f"<extracted_revenue>{evidence.total_revenue}</extracted_revenue>"
    )
    # Serialise the structured anomaly dict as pretty JSON for the LLM prompt.
    anomaly_text = json.dumps(anomalies, indent=2) if anomalies else "None detected"

    formatted_user_prompt = PROPOSAL_GENERATOR_USER_PROMPT.format(
        anomalies=anomaly_text,
        metadata=metadata,
        full_markdown=evidence.extracted_entities.get("full_markdown", ""),
    )

    messages = [
        SystemMessage(content=PROPOSAL_GENERATOR_SYSTEM_PROMPT),
        HumanMessage(content=formatted_user_prompt),
    ]

    structured_llm = llm.with_structured_output(ProposedDiff)
    try:
        with mlflow.start_run(
            run_name=f"proposal_generator_{PROMPT_VERSION}",
            nested=True,
        ):
            mlflow.set_tags({
                "agent": "proposal_generator",
                "borrower_id": state.get("borrower_id", "unknown"),
            })
            mlflow.log_params({
                "prompt_version": PROMPT_VERSION,
                "agent_name": "proposal_generator",
                "llm_provider": llm_identity()[0],
                "llm_model": llm_identity()[1] or "mock",
                "input_anomaly_count": anomalies.get("total_anomalies", 0) if anomalies else 0,
            })

            # Apply the same retry policy as cross_examiner.
            invoke_with_retry = _llm_retry(structured_llm.invoke)
            result: ProposedDiff = invoke_with_retry(messages)

            # Log result metrics to track how many fields are corrected per version.
            mlflow.log_metrics({
                "field_changes_count": len(result.field_changes),
            })
            # Log the two-sentence reason as a text artifact for human review.
            mlflow.log_text(result.reason, artifact_file="proposal_reason.txt")

        logger.info(
            "[ proposal_gen ] ✓ Proposal generated with %d field change(s).",
            len(result.field_changes),
        )
        return {"proposed_diff": result.model_dump(), "status": "proposal_generated"}
    except Exception as exc:
        logger.exception("[ proposal_gen ] ✗ LLM structured-output failed: %s", exc)
        return {
            "identified_anomalies": _merge_system_anomaly(
                anomalies,
                f"Proposal generator LLM call failed ({type(exc).__name__}).",
                ref="proposal_generator",
            ),
            "proposed_diff": None,
            "status": f"llm_error: {exc}",
        }


# ---------------------------------------------------------------------------
# NODE 4: Risk-Tiering Gatekeeper (Deterministic)
# ---------------------------------------------------------------------------

def run_risk_tiering(state: AgenticState) -> dict:
    """
    Assigns a risk tier (1–4) based on what the agents found.
    This is intentionally deterministic — no LLM involved.

    Tier 4: CRITICAL anomaly detected, or revenue/debt restatement proposed (highest credit risk).
    Tier 3: HIGH/MEDIUM anomaly detected, or any other field change proposed.
    Tier 2: LLM ran successfully but found no anomalies (clean-pass audit trail).
    Tier 1: No LLM ran at all (validation-only, or LLM skipped entirely).
    """
    logger.info("[ risk_tiering ] Evaluating proposal risk...")
    diff: Optional[dict] = state.get("proposed_diff")
    anomalies: Optional[dict] = state.get("identified_anomalies")

    tier = 1

    # Check anomaly severity
    if anomalies:
        if anomalies.get("total_anomalies", 0) > 0:
            tier = max(tier, 3) # At least Tier 3 if any anomaly exists
            
        for category, items in anomalies.get("anomalies_by_category", {}).items():
            for item in items:
                sev = item.get("severity", "LOW")
                if sev == "CRITICAL":
                    tier = 4
                elif sev in ("HIGH", "MEDIUM"):
                    tier = max(tier, 3)

    # Check field changes
    if diff and diff.get("field_changes"):
        tier = max(tier, 3)
        changed_fields = " ".join(
            fc.get("field", "").lower() for fc in diff.get("field_changes", [])
        )
        if any(kw in changed_fields for kw in ("revenue", "debt", "income", "credit", "emi", "loan")):
            tier = 4

    # Tier 2: LLM ran and found nothing (audit trail still valuable)
    if tier == 1 and anomalies is not None:
        tier = 2

    # Fail towards human review (R-12): any error status or SYSTEM anomaly forces tier >= 3.
    status = str(state.get("status", ""))
    if status.startswith(("validation_error", "llm_error", "error_")):
        tier = max(tier, HUMAN_REVIEW_TIER_THRESHOLD)

    logger.info("[ risk_tiering ] ✓ Assigned Risk Tier %d.", tier)
    return {"risk_tier": tier, "status": "risk_evaluated"}


def route_proposal(state: AgenticState) -> str:
    """Every case passes through human_gate regardless of risk tier (D-012)."""
    tier = state.get("risk_tier", 1)
    logger.info("[ router ] Tier %d → routing to Human Gate (mandatory per D-012).", tier)
    return "human_gate"


# ---------------------------------------------------------------------------
# NODE 5: Human Gate (Human-in-the-Loop Interceptor)
# ---------------------------------------------------------------------------

def human_review(state: AgenticState) -> dict:
    """
    Durably pauses the workflow using LangGraph's interrupt() mechanism.
    The full state is serialised to the PostgreSQL checkpointer so the workflow
    can be resumed from any server instance via POST /api/v1/workflows/{thread_id}/resume.
    """
    logger.info("[ human_gate ] ⏸  Durably pausing workflow for human review.")
    
    anomalies = state.get("identified_anomalies")
    crit_count = 0
    high_count = 0
    top_flags = []
    
    if anomalies:
        for category, items in anomalies.get("anomalies_by_category", {}).items():
            for item in items:
                sev = item.get("severity", "LOW")
                if sev == "CRITICAL":
                    crit_count += 1
                    top_flags.append(item.get("flag", ""))
                elif sev == "HIGH":
                    high_count += 1
                    
    message = "A high-risk action awaits your review."
    if crit_count > 0 or high_count > 0:
        message = f"Workflow Paused: {crit_count} CRITICAL anomaly(s) and {high_count} HIGH anomaly(s) detected."
        if top_flags:
            message += f" Example: {top_flags[0]}"

    human_decision = interrupt({
        "message": message,
        "risk_tier": state.get("risk_tier"),
        "identified_anomalies": state.get("identified_anomalies"),
        "proposed_diff": state.get("proposed_diff"),
        "instructions": (
            "Review the proposal. POST to /api/v1/workflows/{thread_id}/resume "
            "with {\"decision\": \"APPROVED\" | \"REJECTED\", \"comments\": \"...\"}."
        ),
    })
    if human_decision.get("approved"):
        logger.info("[ human_gate ] ✓ Human reviewer APPROVED.")
        return {"status": "human_approved"}
    logger.warning("[ human_gate ] ✗ Human reviewer REJECTED.")
    return {"status": "human_rejected"}


# ---------------------------------------------------------------------------
# NODE 6: Audited Execution
# ---------------------------------------------------------------------------

def execute_state_change(state: AgenticState) -> dict:
    """
    Applies the authorised field changes to the banking system.
    Skipped if the human reviewer rejected the proposal.
    """
    if state.get("status") == "human_rejected":
        logger.info("[ execute ] Execution skipped — proposal rejected by underwriter.")
        return {"status": "execution_aborted"}

    diff: Optional[dict] = state.get("proposed_diff")
    field_changes = diff.get("field_changes", []) if diff else []

    if not field_changes:
        logger.warning("[ execute ] No field changes in proposal — skipping execution.")
        return {"status": "execution_skipped_no_diff"}

    logger.info("[ execute ] Applying authorised state change — %d field(s).", len(field_changes))
    for fc in field_changes:
        logger.info(
            "[ execute ] >> Banking DB: SET %s: %s → %s",
            fc.get("field"),
            fc.get("current_value"),
            fc.get("proposed_value"),
        )
    return {"status": "execution_completed"}


# ---------------------------------------------------------------------------
# GRAPH ASSEMBLY — compiled once at startup, reused across all requests.
# ---------------------------------------------------------------------------

builder = StateGraph(AgenticState)

builder.add_node("validate", validate_evidence)
builder.add_node("cross_examiner", run_cross_examiner)
builder.add_node("map_cross_examiner", map_cross_examiner)
builder.add_node("reduce_cross_reference", reduce_cross_reference)
builder.add_node("proposal_generator", run_proposal_generator)
builder.add_node("risk_tiering", run_risk_tiering)
builder.add_node("human_gate", human_review)
builder.add_node("execute", execute_state_change)

builder.add_edge(START, "validate")
builder.add_conditional_edges(
    "validate",
    route_document_size,
    {
        "cross_examiner": "cross_examiner",
        "map_cross_examiner": "map_cross_examiner",
        "risk_tiering": "risk_tiering",
    },
)
builder.add_edge("cross_examiner", "proposal_generator")
builder.add_edge("map_cross_examiner", "reduce_cross_reference")
builder.add_edge("reduce_cross_reference", "proposal_generator")
builder.add_edge("proposal_generator", "risk_tiering")
builder.add_edge("risk_tiering", "human_gate")
builder.add_edge("human_gate", "execute")
builder.add_edge("execute", END)

# The graph singleton is compiled once at startup by initialize_graph().
# human_review uses LangGraph interrupt() directly (D-022); no interrupt_before.
_compiled_graph = None


def initialize_graph(checkpointer) -> None:
    """Called once during application lifespan startup to compile and cache the graph."""
    _configure_harness()
    global _compiled_graph
    _compiled_graph = builder.compile(checkpointer=checkpointer)
    logger.info("LangGraph state machine compiled and cached.")


def get_compiled_graph(checkpointer=None):
    """
    Returns the pre-compiled graph singleton.
    Falls back to on-demand compilation if initialize_graph() was not called
    (e.g. in unit tests or local scripts).
    """
    if _compiled_graph is not None:
        return _compiled_graph
    logger.warning(
        "Graph not pre-compiled; compiling on-demand. "
        "Call initialize_graph() at startup for production use."
    )
    _configure_harness()
    return builder.compile(checkpointer=checkpointer)
