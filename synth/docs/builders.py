"""
synth/docs/builders.py
----------------------
Render non-bank Phase-1 pages (APPLICATION_FORM, OTHER cover letter) and assemble
both upload modes (combined shuffled PDF and per-document files + files.json) (M16 §5).
"""

import io
import random
from dataclasses import dataclass

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.domain.enums import DocumentType
from synth.docs.image_render import (
    STANDARD_DEGRADATION,
    DegradationProfile,
    build_image_only_pdf,
    render_pdf_to_images,
)
from synth.layouts.bank_layouts import render_bank_statement_pdf
from synth.ledger_sim import SimulatedCase, SimulatedTransaction


@dataclass(frozen=True, slots=True)
class RenderedDoc:
    doc_type: DocumentType
    filename: str
    pdf_bytes: bytes
    page_count: int
    page_txns: dict[int, list[SimulatedTransaction]]


def render_application_form_pdf(case: SimulatedCase) -> bytes:
    """Render a 1-page MSME Loan Application Summary PDF."""
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "AppTitle",
        parent=styles["Heading1"],
        fontSize=14,
        textColor=colors.HexColor("#1B365D"),
        spaceAfter=6,
    )
    d = case.declared
    rows = [
        ["Field", "Declared Value"],
        ["Application Reference", str(d["external_ref"])],
        ["Policy Profile", str(d["policy_profile_key"])],
        ["Business Name", str(d["business_name"])],
        ["Applicant / Proprietor", str(d["applicant_name"])],
        ["PAN (Synthetic)", str(d["declared_pan"])],
        ["GSTIN (Synthetic)", str(d["declared_gstin"])],
        ["Registered Address", case.identity.address],
        ["Requested Loan Amount (INR)", str(d["requested_amount"])],
        ["Requested Tenure (Months)", str(d["requested_tenure_months"])],
        ["Declared Monthly Revenue (INR)", str(d["declared_monthly_revenue"])],
        ["Declared Annual Turnover (INR)", str(d["declared_annual_turnover"])],
        ["Declared Existing EMI Total (INR)", str(d["declared_existing_emi_total"])],
        ["Loan Purpose", str(d["loan_purpose"])],
    ]

    table = Table(rows, colWidths=[65 * mm, 110 * mm])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1B365D")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#CCCCCC")),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )

    story = [
        Paragraph("MSME LOAN APPLICATION FORM — DECLARED SUMMARY", title_style),
        Paragraph("LoanLens Synthetic Underwriting Pack (Fictional Data)", styles["Normal"]),
        Spacer(1, 10),
        table,
    ]
    buf = io.BytesIO()
    SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        invariant=1,
    ).build(story)
    return buf.getvalue()


def render_cover_letter_pdf(case: SimulatedCase) -> bytes:
    """Render a 1-page irrelevant cover letter PDF (DocumentType.OTHER)."""
    styles = getSampleStyleSheet()
    story = [
        Paragraph("SUBMISSION COVER LETTER", styles["Heading2"]),
        Spacer(1, 8),
        Paragraph(f"Applicant: {case.identity.business_name}", styles["Normal"]),
        Paragraph(f"Authorized Signatory: {case.identity.applicant_name}", styles["Normal"]),
        Spacer(1, 8),
        Paragraph(
            "Please find enclosed our supporting business documents for working capital "
            "credit assessment. Kindly contact the undersigned for any additional information.",
            styles["Normal"],
        ),
        Spacer(1, 12),
        Paragraph("Regards,", styles["Normal"]),
        Paragraph(case.identity.applicant_name, styles["Normal"]),
    ]
    buf = io.BytesIO()
    SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=20 * mm,
        bottomMargin=20 * mm,
        invariant=1,
    ).build(story)
    return buf.getvalue()


def assemble_case_documents(
    case: SimulatedCase,
    rng: random.Random,
    *,
    images_ratio: float = 0.0,
    degradation: DegradationProfile = STANDARD_DEGRADATION,
) -> tuple[bytes, dict, dict[str, bytes], list[dict[str, object]]]:
    """
    Assemble:
      1. Combined PDF bytes (documents concatenated in seeded shuffled order)
      2. Ground-truth dict matching M16 §6
      3. Per-document file bytes {filename: pdf_or_image_bytes}
      4. `files.json` manifest list (including optional deliberate label mismatch)
    """
    use_images = images_ratio > 0 and rng.random() < images_ratio
    app_pdf = render_application_form_pdf(case)
    app_pages = len(PdfReader(io.BytesIO(app_pdf)).pages)
    docs: list[RenderedDoc] = [
        RenderedDoc(
            doc_type=DocumentType.APPLICATION_FORM,
            filename="application_form.pdf",
            pdf_bytes=app_pdf,
            page_count=app_pages,
            page_txns={},
        )
    ]

    if not case.missing_bank_statement:
        bank_pdf, bank_page_txns = render_bank_statement_pdf(case)
        docs.append(
            RenderedDoc(
                doc_type=DocumentType.BANK_STATEMENT,
                filename="bank_statement.pdf",
                pdf_bytes=bank_pdf,
                page_count=len(bank_page_txns),
                page_txns=bank_page_txns,
            )
        )

    # Include an irrelevant OTHER cover letter on missing-doc cases or ~50% of cases
    if case.missing_bank_statement or rng.random() < 0.5:
        cover_pdf = render_cover_letter_pdf(case)
        cover_pages = len(PdfReader(io.BytesIO(cover_pdf)).pages)
        docs.append(
            RenderedDoc(
                doc_type=DocumentType.OTHER,
                filename="cover_letter.pdf",
                pdf_bytes=cover_pdf,
                page_count=cover_pages,
                page_txns={},
            )
        )

    # Convert selected docs into image-only PDFs / standalone PNG & JPEG images when testing vision.
    doc_bytes_by_file: dict[str, bytes] = {}
    converted_docs: list[RenderedDoc] = []
    if use_images:
        for d in docs:
            fmt = "PNG" if d.doc_type == DocumentType.APPLICATION_FORM else "JPEG"
            page_images = render_pdf_to_images(
                d.pdf_bytes,
                rng,
                dpi=degradation.dpi,
                output_format=fmt,
                max_rotation_deg=degradation.max_rotation_deg,
                blur_radius=degradation.blur_radius,
            )
            if d.page_count == 1 and d.doc_type in {
                DocumentType.APPLICATION_FORM,
                DocumentType.OTHER,
            }:
                ext = "png" if fmt == "PNG" else "jpg"
                fname = d.filename.rsplit(".", 1)[0] + f".{ext}"
                doc_bytes_by_file[fname] = page_images[0]
                pdf_variant = build_image_only_pdf(page_images)
            else:
                fname = d.filename
                pdf_variant = build_image_only_pdf(page_images)
                doc_bytes_by_file[fname] = pdf_variant
            converted_docs.append(
                RenderedDoc(
                    doc_type=d.doc_type,
                    filename=fname,
                    pdf_bytes=pdf_variant,
                    page_count=d.page_count,
                    page_txns=d.page_txns,
                )
            )
    else:
        converted_docs = docs
        doc_bytes_by_file = {d.filename: d.pdf_bytes for d in docs}

    # Per-document folder files + files.json (with optional deliberate label mismatch)
    per_doc_files: dict[str, bytes] = doc_bytes_by_file
    files_manifest: list[dict[str, object]] = []
    mislabeled_case = (not case.missing_bank_statement) and (rng.random() < 0.2)
    for d in converted_docs:
        declared_type = d.doc_type.value
        label_mismatch = False
        if mislabeled_case and d.doc_type == DocumentType.BANK_STATEMENT:
            declared_type = DocumentType.GST_RETURN.value
            label_mismatch = True
        files_manifest.append(
            {
                "filename": d.filename,
                "declared_doc_type": declared_type,
                "true_doc_type": d.doc_type.value,
                "label_mismatch": label_mismatch,
            }
        )

    # Shuffle order for combined PDF (M16 §5)
    shuffled_docs = list(converted_docs)
    rng.shuffle(shuffled_docs)

    writer = PdfWriter()
    pages_gt: list[dict[str, object]] = []
    docs_gt: list[dict[str, object]] = []
    txns_gt: list[dict[str, object]] = []

    current_page = 1
    for rdoc in shuffled_docs:
        reader = PdfReader(io.BytesIO(rdoc.pdf_bytes))
        doc_start = current_page
        for page_in_file, page_obj in enumerate(reader.pages, start=1):
            writer.add_page(page_obj)
            page_entry: dict[str, object] = {
                "page_number": current_page,
                "doc_type": rdoc.doc_type.value,
                "source": "image" if use_images else "pdf_text",
            }
            if rdoc.doc_type == DocumentType.BANK_STATEMENT:
                page_entry["layout"] = case.bank.layout_id
                page_entry["held_out"] = case.bank.held_out
                for txn in rdoc.page_txns.get(page_in_file, []):
                    txns_gt.append(
                        {
                            "row_index": txn.row_index,
                            "page_number": current_page,
                            "txn_date": txn.txn_date.isoformat(),
                            "direction": txn.direction.value,
                            "amount": str(txn.amount),
                            "balance": str(txn.balance),
                            "category": txn.category.value,
                            "narration": txn.narration,
                        }
                    )
            pages_gt.append(page_entry)
            current_page += 1
        doc_end = current_page - 1

        doc_entry: dict[str, object] = {
            "doc_type": rdoc.doc_type.value,
            "page_start": doc_start,
            "page_end": doc_end,
        }
        if rdoc.doc_type == DocumentType.BANK_STATEMENT:
            doc_entry["account_last4"] = case.identity.account_last4
            doc_entry["bank_name"] = case.bank.bank_name
            doc_entry["layout"] = case.bank.layout_id
            doc_entry["held_out"] = case.bank.held_out
        docs_gt.append(doc_entry)

    # Sort transaction ground truth chronologically by row_index for stability
    txns_gt.sort(key=lambda item: int(item["row_index"]))

    writer.add_metadata({"/Producer": "LoanLens Synthetic Generator v1"})
    combined_buf = io.BytesIO()
    writer.write(combined_buf)

    incidental = list(case.expected_incidental)
    if use_images and "FND_DOC_VISION_TRANSCRIBED" not in incidental:
        incidental.append("FND_DOC_VISION_TRANSCRIBED")

    ground_truth = {
        "case_id": case.case_id,
        "seed": case.seed,
        "personas": [p.value for p in case.personas],
        "bank_name": case.bank.bank_name,
        "layout": case.bank.layout_id,
        "held_out_layout": case.bank.held_out,
        "declared": case.declared,
        "policy_profile_key": case.declared["policy_profile_key"],
        "pages": pages_gt,
        "documents": docs_gt,
        "transactions": txns_gt,
        "expected_metrics": case.expected_metrics,
        "planted_anomalies": case.planted_anomalies,
        "expected_incidental": incidental,
        "per_document_files": files_manifest,
    }

    return combined_buf.getvalue(), ground_truth, per_doc_files, files_manifest
