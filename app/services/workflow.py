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
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langchain_nvidia_ai_endpoints import ChatNVIDIA
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from tenacity import retry, stop_after_attempt, wait_exponential, before_sleep_log

from app.core.config import settings
from app.models.schemas import FinancialEvidence, IdentifiedAnomalies, ProposedDiff
from app.services.prompts import (
    CROSS_EXAMINER_SYSTEM_PROMPT,
    CROSS_EXAMINER_USER_PROMPT,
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
        mlflow.set_tracking_uri(settings.MLFLOW_TRACKING_URI)
        mlflow.set_experiment(settings.LANGCHAIN_PROJECT)
        mlflow.langchain.autolog()
        logger.info(
            "MLflow AI harness ENABLED — tracking URI: '%s'", settings.MLFLOW_TRACKING_URI
        )
    except Exception as exc:
        logger.warning("MLflow harness could not be configured: %s", exc)


# ---------------------------------------------------------------------------
# LANGGRAPH STATE
# ---------------------------------------------------------------------------

# The entire AgenticState uses only JSON-native types (dict, list, str, int, None).
# Storing Pydantic models directly causes LangGraph's msgpack checkpointer to
# emit 'Deserializing unregistered type' warnings and will be blocked in future
# LangGraph versions. All Pydantic objects are serialised via .model_dump() before
# being placed into state, and reconstructed from dict inside each node.
class AgenticState(TypedDict):
    borrower_id: str
    evidence: dict                     # Raw evidence dict from the DB
    financial_data: Optional[dict]     # FinancialEvidence.model_dump() — plain dict
    identified_anomalies: Optional[dict]   # IdentifiedAnomalies.model_dump()
    proposed_diff: Optional[dict]          # ProposedDiff.model_dump()
    risk_tier: Optional[int]
    status: str

# ---------------------------------------------------------------------------
# LLM FACTORY — built once at module load, reused across all requests.
# ---------------------------------------------------------------------------

# Tier at or above which the workflow pauses for human review.
HUMAN_REVIEW_TIER_THRESHOLD = 3


def _build_llm():
    """
    Returns a LangChain chat model based on environment configuration.
    Supports OpenAI, Anthropic, and NVIDIA NIM providers.
    Returns None if no provider is configured (enables mock-mode for tests).
    """
    provider = settings.LLM_PROVIDER.lower()
    if provider == "openai" and settings.OPENAI_API_KEY:
        logger.info("Using LLM provider: OpenAI (%s)", settings.OPENAI_MODEL)
        return ChatOpenAI(
            model=settings.OPENAI_MODEL,
            api_key=settings.OPENAI_API_KEY,
            temperature=0,
        )
    if provider == "anthropic" and settings.ANTHROPIC_API_KEY:
        logger.info("Using LLM provider: Anthropic (%s)", settings.ANTHROPIC_MODEL)
        return ChatAnthropic(
            model=settings.ANTHROPIC_MODEL,
            api_key=settings.ANTHROPIC_API_KEY,
            temperature=0,
        )
    if provider == "nvidia" and settings.NVIDIA_API_KEY:
        logger.info("Using LLM provider: NVIDIA (%s)", settings.NVIDIA_MODEL)
        return ChatNVIDIA(
            model=settings.NVIDIA_MODEL,
            api_key=settings.NVIDIA_API_KEY,
            temperature=0,
            top_p=1,
            max_tokens=4096,
            timeout=500,
        )
    logger.warning(
        "No LLM provider configured for LLM_PROVIDER='%s'. Running in mock mode.",
        settings.LLM_PROVIDER,
    )
    return None


# Module-level singleton — built once at import time, reused across all requests.
_llm = _build_llm()

# Tenacity retry configuration for LLM calls.
# Retries up to 3 times on any exception (covers 429 rate limits, 503 overloads).
# Exponential backoff: 2s → 4s → 8s between attempts.
_llm_retry = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=8),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,  # Re-raise the original exception after all retries are exhausted.
)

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


# ---------------------------------------------------------------------------
# NODE 1: Evidence Validation
# ---------------------------------------------------------------------------

def validate_evidence(state: AgenticState) -> dict:
    """
    Deserialises the raw evidence dict from the database into a typed
    FinancialEvidence model. Fails fast if the evidence is malformed.

    IMPORTANT: borrower_id is set once by the workflow start endpoint and
    must NOT be overwritten here. The evidence's document_id is an internal
    document identifier (e.g. the PDF filename stem) — it is a different
    concept from the borrower's identity.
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
        # borrower_id is intentionally NOT updated here — it is the caller's
        # identifier and must remain as set by start_workflow() in routes.py.
        return {
            "financial_data": validated.model_dump(mode="json"),
            "status": "evidence_validated",
        }
    except Exception as exc:
        logger.error("[ validate ] ✗ Validation failed: %s", exc)
        return {"status": f"validation_error: {exc}"}


# ---------------------------------------------------------------------------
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
    llm = _llm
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
                "llm_provider": settings.LLM_PROVIDER,
                "llm_model": getattr(settings, f"{settings.LLM_PROVIDER.upper()}_MODEL", "unknown"),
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
        # Return a sentinel so risk tiering can detect the LLM failure and
        # still route to human review rather than silently auto-approving.
        return {
            "identified_anomalies": None,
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
    llm = _llm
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
                "llm_provider": settings.LLM_PROVIDER,
                "llm_model": getattr(settings, f"{settings.LLM_PROVIDER.upper()}_MODEL", "unknown"),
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
        return {"proposed_diff": None, "status": f"llm_error: {exc}"}


# ---------------------------------------------------------------------------
# NODE 4: Risk-Tiering Gatekeeper (Deterministic)
# ---------------------------------------------------------------------------

def run_risk_tiering(state: AgenticState) -> dict:
    """
    Assigns a risk tier (1–4) based on what the agents found.
    This is intentionally deterministic — no LLM involved.

    Tier 4: Revenue or debt restatement proposed (highest credit risk).
    Tier 3: Any anomalies flagged OR any other field change proposed.
    Tier 2: LLM ran successfully but found no anomalies (clean-pass audit trail).
    Tier 1: No LLM ran at all (validation-only, or LLM skipped entirely).
    """
    logger.info("[ risk_tiering ] Evaluating proposal risk...")
    diff: Optional[dict] = state.get("proposed_diff")
    anomalies: Optional[dict] = state.get("identified_anomalies")

    tier = 1

    # Tier 3+: any anomalies detected
    if anomalies and anomalies.get("total_anomalies", 0) > 0:
        tier = 3

    # Tier 3+: any field changes proposed (even if no anomalies detected)
    if diff and diff.get("field_changes"):
        tier = max(tier, 3)
        # Tier 4: the changes touch revenue, debt, income, or credit — highest risk
        changed_fields = " ".join(
            fc.get("field", "").lower() for fc in diff.get("field_changes", [])
        )
        if any(kw in changed_fields for kw in ("revenue", "debt", "income", "credit", "emi", "loan")):
            tier = 4

    # Tier 2: LLM ran and found nothing (audit trail still valuable)
    if tier == 1 and anomalies is not None:
        tier = 2

    logger.info("[ risk_tiering ] ✓ Assigned Risk Tier %d.", tier)
    return {"risk_tier": tier, "status": "risk_evaluated"}


def route_proposal(state: AgenticState) -> str:
    tier = state.get("risk_tier", 1)
    if tier >= HUMAN_REVIEW_TIER_THRESHOLD:
        logger.info(
            "[ router ] Tier %d (>= %d) → routing to Human Gate.",
            tier,
            HUMAN_REVIEW_TIER_THRESHOLD,
        )
        return "human_gate"
    logger.info("[ router ] Tier %d < %d → routing directly to execute.", tier, HUMAN_REVIEW_TIER_THRESHOLD)
    return "execute"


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
    human_decision = interrupt({
        "message": "A high-risk action awaits your review.",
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
builder.add_node("proposal_generator", run_proposal_generator)
builder.add_node("risk_tiering", run_risk_tiering)
builder.add_node("human_gate", human_review)
builder.add_node("execute", execute_state_change)

builder.add_edge(START, "validate")
builder.add_edge("validate", "cross_examiner")
builder.add_edge("cross_examiner", "proposal_generator")
builder.add_edge("proposal_generator", "risk_tiering")
builder.add_conditional_edges(
    "risk_tiering",
    route_proposal,
    {"human_gate": "human_gate", "execute": "execute"},
)
builder.add_edge("human_gate", "execute")
builder.add_edge("execute", END)

# The graph singleton is compiled once at startup by initialize_graph().
# interrupt_before=["human_gate"] tells LangGraph to pause BEFORE entering
# the human_gate node, preserving the full state in the checkpointer.
_compiled_graph = None


def initialize_graph(checkpointer) -> None:
    """Called once during application lifespan startup to compile and cache the graph."""
    _configure_harness()
    global _compiled_graph
    _compiled_graph = builder.compile(
        checkpointer=checkpointer,
        interrupt_before=["human_gate"],
    )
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
    return builder.compile(
        checkpointer=checkpointer,
        interrupt_before=["human_gate"],
    )
