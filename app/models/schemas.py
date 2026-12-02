from pydantic import BaseModel, Field, AnyUrl
from typing import List, Dict, Literal, Optional
from decimal import Decimal
from datetime import date

class FinancialEvidence(BaseModel):
    document_id: str
    source_file: str
    extracted_entities: dict
    # Using Decimal instead of float to prevent binary floating-point precision loss
    total_revenue: Optional[Decimal] = None
    total_expenses: Optional[Decimal] = None
    net_income: Optional[Decimal] = None
    report_date: Optional[date] = None
    file_checksum: Optional[str] = None


# --- AGENT 1 OUTPUT SCHEMA ---

class AnomalyItem(BaseModel):
    """One flagged transaction or data discrepancy."""
    transaction_ref: str = Field(description="Exact transaction ID or field name from the document (e.g. 'NEFT-RAJESH KUMAR-CAPITAL INTRO')")
    date: Optional[str] = Field(default=None, description="Transaction date as written in the document")
    amount: str = Field(description="Exact amount as a string (e.g. '5,00,000.00')")
    flag: str = Field(description="One-line finding. Max 15 words. MUST use neutral, objective language (e.g. 'High-risk indicator', NOT 'fraud').")
    severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] = Field(description="Severity of the anomaly based on financial/audit impact.")
    confidence_score: float = Field(description="Confidence score between 0.0 and 1.0 (e.g. 0.95).")
    possible_root_cause: str = Field(description="A concise hypothesis for why this anomaly occurred (e.g., 'Typographical error', 'Undisclosed related-party transaction', 'Missing evidence').")

class IdentifiedAnomalies(BaseModel):
    """
    Anomalies grouped by risk category.
    Keys are risk types (e.g. 'revenue_inflation', 'undeclared_debt', 'gst_mismatch').
    Values are lists of individual flagged transactions under that category.
    """
    anomalies_by_category: Dict[str, List[AnomalyItem]] = Field(
        description="Grouped anomalies. Use snake_case category keys such as 'audit_opinions', 'missing_evidence', 'open_investigations', 'revenue_inflation', 'cross_reference_mismatch'."
    )
    total_anomalies: int = Field(description="Total count of all anomaly items across all categories.")

class ChunkAnomalies(BaseModel):
    """Anomalies found in a single chunk during the Map phase."""
    chunk_index: int = Field(description="The index of the chunk analyzed.")
    anomalies: List[AnomalyItem] = Field(description="List of anomalies found in this specific chunk.")

class CrossReferenceAnomalies(BaseModel):
    """Anomalies found by cross-referencing different sections."""
    discrepancies: List[AnomalyItem] = Field(description="List of discrepancies found between different sections (e.g., Income Statement vs Cash Flow).")



# --- AGENT 2 OUTPUT SCHEMA ---

class FieldChange(BaseModel):
    field: str = Field(description="The borrower profile field being corrected (e.g. 'monthly_revenue').")
    current_value: str = Field(description="The originally declared value.")
    proposed_value: str = Field(description="The corrected, evidence-backed value.")

class ProposedDiff(BaseModel):
    field_changes: List[FieldChange] = Field(description="List of fields being adjusted.")
    reason: str = Field(
        description=(
            "A concise underwriter summary. STRICT FORMAT: Exactly two sentences maximum. "
            "Sentence 1: State what was found wrong and cite the key transaction refs. "
            "Sentence 2: State what the proposed correction is and why."
        )
    )


# --- API SCHEMAS ---

class WorkflowStateResponse(BaseModel):
    thread_id: str
    status: str
    current_evidence: Optional[FinancialEvidence] = None
    identified_anomalies: Optional[IdentifiedAnomalies] = None
    proposed_diff: Optional[ProposedDiff] = None
    risk_tier: Optional[int] = None

class WorkflowStartRequest(BaseModel):
    borrower_id: str
    callback_url: Optional[AnyUrl] = Field(
        default=None,
        description=(
            "Optional webhook URL. If provided, the final workflow result "
            "(completed or paused-for-review) is POSTed to this URL as JSON. "
            "Useful for async callers that don't want to poll /pending-proposal."
        ),
    )

class WorkflowResumeRequest(BaseModel):
    decision: Literal["APPROVED", "REJECTED"] = Field(
        description="Must be exactly 'APPROVED' or 'REJECTED'."
    )
    comments: Optional[str] = Field(default=None, max_length=2000)
