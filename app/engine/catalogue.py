"""
app/engine/catalogue.py
-----------------------
Authoritative catalogues of aggregate metric keys (M08 §4) and finding codes (M09 §5).

Policy profiles (M11) are validated against these, so a profile can never reference a metric
or finding that does not exist. M08/M09/M10 must use exactly these names. When a module spec
adds a metric or finding, add it here in the same change.
"""

from app.domain.enums import FindingCategory, Severity

# Aggregate metrics (period = NULL) usable in policy rules. Monthly series are not rule inputs.
METRIC_KEYS: frozenset[str] = frozenset(
    {
        # Window (Phase 1)
        "window_months",
        # Credits and revenue (Phase 1)
        "verified_monthly_revenue",
        "verified_monthly_revenue_median",
        "revenue_volatility_ratio",
        "non_operating_credit_ratio",
        "cash_deposit_ratio",
        "unclassified_credit_ratio",
        "revenue_trend_ratio",
        # Obligations (Phase 1; bureau_emi_total Phase 3)
        "detected_emi_total",
        "detected_emi_count",
        "declared_emi_total",
        "bureau_emi_total",
        "existing_emi_total_used",
        "proposed_emi",
        "foir_ratio",
        # Banking behaviour (Phase 1)
        "bounce_count",
        "bounce_charge_count",
        "average_daily_balance",
        "minimum_balance",
        "negative_balance_days",
        "average_balance_to_emi_ratio",
        "round_trip_count",
        "round_trip_amount",
        "top_customer_concentration_ratio",
        "balance_check_ok_ratio",
        # GST and ITR (Phase 2)
        "gst_turnover_window_total",
        "gst_to_bank_ratio",
        "gst_filing_gap_count",
        "gst_late_filing_count",
        "itr_latest_turnover",
        "itr_latest_total_income",
        "itr_to_gst_annual_ratio",
        "declared_vs_gst_annual_ratio",
        # Financials and bureau (Phase 3)
        "dscr",
        "financials_to_gst_revenue_ratio",
        "leverage_ratio",
        "current_ratio",
        "bureau_max_dpd_12m",
        "bureau_active_accounts",
        "bureau_enquiries_6m",
    }
)

# Finding code → (category, default severity). Where M09 escalates by threshold (e.g. HIGH →
# CRITICAL), the default here is the lower level; M09 sets the escalated severity itself.
FINDING_CATALOGUE: dict[str, tuple[FindingCategory, Severity]] = {
    # 5.1 Declared vs proven
    "FND_REC_DECLARED_REVENUE_MISMATCH": (FindingCategory.DECLARED_VS_PROVEN, Severity.HIGH),
    "FND_REC_DECLARED_REVENUE_UNDERSTATED": (FindingCategory.DECLARED_VS_PROVEN, Severity.LOW),
    "FND_REC_UNDISCLOSED_EMI": (FindingCategory.DECLARED_VS_PROVEN, Severity.HIGH),
    "FND_REC_DECLARED_TURNOVER_MISMATCH": (FindingCategory.DECLARED_VS_PROVEN, Severity.MEDIUM),
    # 5.2 Banking behaviour
    "FND_BANK_HIGH_NON_OPERATING_CREDITS": (FindingCategory.BANKING_BEHAVIOUR, Severity.HIGH),
    "FND_BANK_OWNER_CAPITAL_AS_INFLOW": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_LOAN_DISBURSAL_INFLOW": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_HIGH_CASH_DEPOSITS": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_BOUNCES": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_ROUND_TRIPPING": (FindingCategory.BANKING_BEHAVIOUR, Severity.HIGH),
    "FND_BANK_NEGATIVE_BALANCE_DAYS": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_LOW_AVERAGE_BALANCE": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    "FND_BANK_REVENUE_VOLATILITY": (FindingCategory.BANKING_BEHAVIOUR, Severity.LOW),
    "FND_BANK_CUSTOMER_CONCENTRATION": (FindingCategory.BANKING_BEHAVIOUR, Severity.LOW),
    "FND_BANK_INSUFFICIENT_HISTORY": (FindingCategory.BANKING_BEHAVIOUR, Severity.HIGH),
    "FND_BANK_PERIOD_GAP": (FindingCategory.BANKING_BEHAVIOUR, Severity.MEDIUM),
    # 5.3 Policy limits
    "FND_POL_FOIR_EXCEEDED": (FindingCategory.POLICY_LIMIT, Severity.HIGH),
    "FND_POL_INCOME_NOT_COMPUTABLE": (FindingCategory.POLICY_LIMIT, Severity.CRITICAL),
    "FND_POL_DSCR_BELOW_MIN": (FindingCategory.POLICY_LIMIT, Severity.HIGH),
    "FND_POL_BUREAU_DPD": (FindingCategory.POLICY_LIMIT, Severity.HIGH),
    "FND_POL_BUREAU_ENQUIRIES": (FindingCategory.POLICY_LIMIT, Severity.MEDIUM),
    # 5.4 Cross-document
    "FND_XDOC_GST_VS_BANK": (FindingCategory.CROSS_DOCUMENT, Severity.HIGH),
    "FND_XDOC_ITR_VS_GST": (FindingCategory.CROSS_DOCUMENT, Severity.HIGH),
    "FND_XDOC_GST_FILING_GAPS": (FindingCategory.CROSS_DOCUMENT, Severity.MEDIUM),
    "FND_XDOC_GST_LATE_FILING": (FindingCategory.CROSS_DOCUMENT, Severity.LOW),
    "FND_XDOC_FINANCIALS_VS_GST": (FindingCategory.CROSS_DOCUMENT, Severity.HIGH),
    "FND_XDOC_BUREAU_LOAN_NOT_DECLARED": (FindingCategory.CROSS_DOCUMENT, Severity.HIGH),
    # 5.5 Identity
    "FND_ID_PAN_MISMATCH": (FindingCategory.IDENTITY, Severity.CRITICAL),
    "FND_ID_GSTIN_MISMATCH": (FindingCategory.IDENTITY, Severity.CRITICAL),
    "FND_ID_NAME_MISMATCH": (FindingCategory.IDENTITY, Severity.HIGH),
    "FND_ID_MULTIPLE_PANS": (FindingCategory.IDENTITY, Severity.CRITICAL),
    # 5.6 Completeness and document quality
    "FND_DOC_MISSING_REQUIRED": (FindingCategory.COMPLETENESS, Severity.HIGH),
    "FND_DOC_UNKNOWN_PAGES": (FindingCategory.COMPLETENESS, Severity.LOW),
    "FND_DOC_IMAGE_ONLY_PAGES": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    "FND_DOC_VISION_TRANSCRIBED": (FindingCategory.COMPLETENESS, Severity.LOW),
    "FND_DOC_VISION_LOW_LEGIBILITY": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    "FND_DOC_TYPE_MISMATCH": (FindingCategory.COMPLETENESS, Severity.HIGH),
    "FND_DOC_DUPLICATE_FILE": (FindingCategory.COMPLETENESS, Severity.LOW),
    "FND_DOC_FILE_INVALID": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    "FND_DOC_EXTRACTION_PARTIAL": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    "FND_DOC_EXTRACTION_FAILED": (FindingCategory.COMPLETENESS, Severity.HIGH),
    "FND_DOC_BALANCE_CHECK_FAILURES": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    "FND_DOC_HIGH_UNCLASSIFIED": (FindingCategory.COMPLETENESS, Severity.MEDIUM),
    # 5.7 System (forces tier >= 3 in M11)
    "FND_SYS_CLASSIFIER_DEGRADED": (FindingCategory.SYSTEM, Severity.HIGH),
    "FND_SYS_METRICS_FAILED": (FindingCategory.SYSTEM, Severity.HIGH),
    "FND_SYS_RECONCILIATION_FAILED": (FindingCategory.SYSTEM, Severity.HIGH),
    "FND_SYS_AI_REVIEW_FAILED": (FindingCategory.SYSTEM, Severity.HIGH),
    "FND_SYS_POLICY_UNAVAILABLE": (FindingCategory.SYSTEM, Severity.HIGH),
    # 5.8 Qualitative (M10; final severity comes from the profile's `ai_findings`)
    "FND_AI_AUDITOR_QUALIFICATION": (FindingCategory.QUALITATIVE, Severity.HIGH),
    "FND_AI_RELATED_PARTY": (FindingCategory.QUALITATIVE, Severity.MEDIUM),
    "FND_AI_CONTINGENT_LIABILITY": (FindingCategory.QUALITATIVE, Severity.MEDIUM),
    "FND_AI_GOING_CONCERN": (FindingCategory.QUALITATIVE, Severity.CRITICAL),
    "FND_AI_NARRATIVE_INCONSISTENCY": (FindingCategory.QUALITATIVE, Severity.MEDIUM),
    "FND_AI_OTHER": (FindingCategory.QUALITATIVE, Severity.LOW),
}

FINDING_CODES: frozenset[str] = frozenset(FINDING_CATALOGUE)
AI_FINDING_CODES: frozenset[str] = frozenset(c for c in FINDING_CODES if c.startswith("FND_AI_"))
