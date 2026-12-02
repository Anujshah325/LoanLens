"""
synth/layouts/bank_layouts.py
-----------------------------
Six invented Indian MSME bank statement PDF layouts (M16 §5):
  - L1-L4: development layouts
  - L5-L6: held-out layouts (never used in unit-test fixtures)
"""

import io
from dataclasses import dataclass
from decimal import Decimal

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.domain.enums import TxnDirection
from synth.ledger_sim import SimulatedCase, SimulatedTransaction


@dataclass(frozen=True, slots=True)
class BankLayoutSpec:
    layout_id: str
    held_out: bool
    date_fmt: str
    newest_first: bool
    amount_mode: str  # "debit_credit" | "amount_drcr"
    include_value_date: bool
    balance_suffix: bool
    currency_prefix: str
    ruled: bool
    header_color: colors.Color
    headers: tuple[str, ...]
    col_widths_mm: tuple[float, ...]
    rows_per_page: int = 16


LAYOUT_SPECS: dict[str, BankLayoutSpec] = {
    "L1": BankLayoutSpec(
        layout_id="L1",
        held_out=False,
        date_fmt="%d/%m/%Y",
        newest_first=False,
        amount_mode="debit_credit",
        include_value_date=False,
        balance_suffix=False,
        currency_prefix="",
        ruled=True,
        header_color=colors.HexColor("#1F3A5F"),
        headers=("Date", "Narration", "Ref No.", "Debit", "Credit", "Balance"),
        col_widths_mm=(22, 66, 26, 23, 23, 26),
    ),
    "L2": BankLayoutSpec(
        layout_id="L2",
        held_out=False,
        date_fmt="%d-%m-%Y",
        newest_first=False,
        amount_mode="debit_credit",
        include_value_date=True,
        balance_suffix=True,
        currency_prefix="",
        ruled=False,
        header_color=colors.HexColor("#2B4C3F"),
        headers=("Txn Date", "Value Date", "Particulars", "Withdrawal", "Deposit", "Balance"),
        col_widths_mm=(22, 22, 62, 26, 26, 28),
    ),
    "L3": BankLayoutSpec(
        layout_id="L3",
        held_out=False,
        date_fmt="%d-%b-%Y",
        newest_first=True,
        amount_mode="amount_drcr",
        include_value_date=False,
        balance_suffix=False,
        currency_prefix="Rs. ",
        ruled=True,
        header_color=colors.HexColor("#4A2C40"),
        headers=("Date", "Description", "Chq/Ref", "Amount", "Dr/Cr", "Closing Balance"),
        col_widths_mm=(23, 66, 27, 26, 14, 30),
    ),
    "L4": BankLayoutSpec(
        layout_id="L4",
        held_out=False,
        date_fmt="%d %b %y",
        newest_first=False,
        amount_mode="debit_credit",
        include_value_date=True,
        balance_suffix=False,
        currency_prefix="INR ",
        ruled=True,
        header_color=colors.HexColor("#333F48"),
        headers=(
            "Value Dt",
            "Post Dt",
            "Narration",
            "Debit Amt",
            "Credit Amt",
            "Running Balance",
        ),
        col_widths_mm=(20, 20, 62, 28, 28, 28),
    ),
    "L5": BankLayoutSpec(
        layout_id="L5",
        held_out=True,
        date_fmt="%Y-%m-%d",
        newest_first=True,
        amount_mode="amount_drcr",
        include_value_date=False,
        balance_suffix=True,
        currency_prefix="",
        ruled=False,
        header_color=colors.HexColor("#2E3B55"),
        headers=("Posting Date", "Particulars", "Reference", "Dr/Cr", "Amount (INR)", "Balance"),
        col_widths_mm=(23, 64, 27, 14, 28, 30),
    ),
    "L6": BankLayoutSpec(
        layout_id="L6",
        held_out=True,
        date_fmt="%d.%m.%Y",
        newest_first=False,
        amount_mode="debit_credit",
        include_value_date=True,
        balance_suffix=False,
        currency_prefix="Rs.",
        ruled=True,
        header_color=colors.HexColor("#3A2D4F"),
        headers=(
            "Date",
            "Value Date",
            "Details",
            "Ref",
            "Withdrawal (Rs.)",
            "Deposit (Rs.)",
            "Balance (Rs.)",
        ),
        col_widths_mm=(21, 21, 52, 24, 22, 22, 24),
    ),
}


def format_indian_number(amount: Decimal) -> str:
    """Format a Decimal with Indian comma grouping (e.g. 12,34,567.89)."""
    neg = amount < Decimal("0")
    abs_amt = abs(amount)
    whole, frac = f"{abs_amt:.2f}".split(".")
    if len(whole) <= 3:
        grouped = whole
    else:
        last3 = whole[-3:]
        rest = whole[:-3]
        parts: list[str] = []
        while len(rest) > 2:
            parts.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            parts.append(rest)
        grouped = ",".join(reversed(parts)) + "," + last3
    return f"-{grouped}.{frac}" if neg else f"{grouped}.{frac}"


def _fmt_money(amount: Decimal, spec: BankLayoutSpec) -> str:
    return f"{spec.currency_prefix}{format_indian_number(amount)}"


def _fmt_balance(balance: Decimal, spec: BankLayoutSpec) -> str:
    if spec.balance_suffix:
        suffix = "Dr" if balance < Decimal("0") else "Cr"
        return f"{spec.currency_prefix}{format_indian_number(abs(balance))} {suffix}"
    return _fmt_money(balance, spec)


def _build_row(
    txn: SimulatedTransaction,
    spec: BankLayoutSpec,
    cell_style: ParagraphStyle,
) -> list[object]:
    txn_dt = txn.txn_date.strftime(spec.date_fmt)
    val_dt = txn.value_date.strftime(spec.date_fmt)
    narr = Paragraph(txn.narration, cell_style)
    bal_str = _fmt_balance(txn.balance, spec)

    if spec.amount_mode == "debit_credit":
        debit_str = _fmt_money(txn.amount, spec) if txn.direction == TxnDirection.DEBIT else ""
        credit_str = _fmt_money(txn.amount, spec) if txn.direction == TxnDirection.CREDIT else ""
        if spec.layout_id == "L4":
            return [val_dt, txn_dt, narr, debit_str, credit_str, bal_str]
        if spec.layout_id == "L6":
            return [txn_dt, val_dt, narr, txn.reference, debit_str, credit_str, bal_str]
        if spec.include_value_date:
            return [txn_dt, val_dt, narr, debit_str, credit_str, bal_str]
        return [txn_dt, narr, txn.reference, debit_str, credit_str, bal_str]

    # amount_drcr
    drcr = "Dr" if txn.direction == TxnDirection.DEBIT else "Cr"
    amt_str = _fmt_money(txn.amount, spec)
    if spec.layout_id == "L5":
        return [txn_dt, narr, txn.reference, drcr, amt_str, bal_str]
    return [txn_dt, narr, txn.reference, amt_str, drcr, bal_str]


def render_bank_statement_pdf(
    case: SimulatedCase,
) -> tuple[bytes, dict[int, list[SimulatedTransaction]]]:
    """
    Render a multi-page deterministic bank statement PDF for `case`.
    Returns (pdf_bytes, {page_in_file_1based: [SimulatedTransaction, ...]}).
    """
    spec = LAYOUT_SPECS[case.bank.layout_id]
    ordered_txns = (
        list(reversed(case.transactions)) if spec.newest_first else list(case.transactions)
    )

    chunks = [
        ordered_txns[i : i + spec.rows_per_page]
        for i in range(0, len(ordered_txns), spec.rows_per_page)
    ]
    if not chunks:
        chunks = [[]]

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "BankTitle",
        parent=styles["Heading2"],
        fontSize=13,
        textColor=spec.header_color,
        spaceAfter=3,
    )
    meta_style = ParagraphStyle(
        "BankMeta",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#222222"),
    )
    cell_style = ParagraphStyle(
        "TxnCell",
        parent=styles["Normal"],
        fontSize=7.2,
        leading=8.8,
    )
    footer_style = ParagraphStyle(
        "BankFooter",
        parent=styles["Normal"],
        fontSize=7.5,
        textColor=colors.HexColor("#555555"),
    )

    col_widths = [w * mm for w in spec.col_widths_mm]
    total_pages = len(chunks)
    page_txns: dict[int, list[SimulatedTransaction]] = {}
    story: list[object] = []

    for page_idx, chunk in enumerate(chunks, start=1):
        page_txns[page_idx] = chunk
        story.append(Paragraph(f"{case.bank.bank_name} — STATEMENT OF ACCOUNT", title_style))
        header_info = (
            f"<b>Account Holder:</b> {case.account_holder_name} &nbsp;|&nbsp; "
            f"<b>A/C No:</b> {case.identity.account_number} &nbsp;|&nbsp; "
            f"<b>IFSC:</b> {case.bank.ifsc_code}<br/>"
            f"<b>Branch:</b> {case.bank.branch_name} &nbsp;|&nbsp; "
            f"<b>Statement Period:</b> {case.period_start.strftime(spec.date_fmt)} to "
            f"{case.period_end.strftime(spec.date_fmt)}<br/>"
            f"<b>Opening Balance:</b> {_fmt_balance(case.opening_balance, spec)} &nbsp;|&nbsp; "
            f"<b>Closing Balance:</b> {_fmt_balance(case.closing_balance, spec)}"
        )
        story.append(Paragraph(header_info, meta_style))
        story.append(Spacer(1, 5))

        rows: list[list[object]] = [list(spec.headers)]
        for txn in chunk:
            rows.append(_build_row(txn, spec, cell_style))

        style_cmds: list[tuple] = [
            ("BACKGROUND", (0, 0), (-1, 0), spec.header_color),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7.2),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
        ]
        # Right-align numeric columns (last 3 columns for debit_credit, or last 1/3 for amount_drcr)
        if spec.amount_mode == "debit_credit":
            style_cmds.append(("ALIGN", (-3, 1), (-1, -1), "RIGHT"))
        else:
            style_cmds.append(("ALIGN", (-1, 1), (-1, -1), "RIGHT"))
            amt_col = -3 if spec.layout_id == "L3" else -2
            style_cmds.append(("ALIGN", (amt_col, 1), (amt_col, -1), "RIGHT"))

        if spec.ruled:
            style_cmds.append(("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CCCCCC")))
        else:
            style_cmds.append(("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#DDDDDD")))
            style_cmds.append(
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F9FB")])
            )

        table = Table(rows, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle(style_cmds))
        story.append(table)
        story.append(Spacer(1, 6))
        story.append(
            Paragraph(
                f"Page {page_idx} of {total_pages} | Layout {spec.layout_id} | "
                f"Synthetic Statement — For Testing Only",
                footer_style,
            )
        )
        if page_idx < total_pages:
            story.append(PageBreak())

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        invariant=1,
    )
    doc.build(story)
    pdf_bytes = buf.getvalue()

    actual_pages = len(PdfReader(io.BytesIO(pdf_bytes)).pages)
    if actual_pages != total_pages:
        raise RuntimeError(
            f"Layout {spec.layout_id} overflowed: expected {total_pages} pages, got {actual_pages}."
        )

    return pdf_bytes, page_txns
