"""Unit tests for P1-15 image uploads, vision transcription, pipe-table extraction,
M09 vision findings, and M15/M16 image evaluation."""

import hashlib
import io
import json
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.core.config import settings
from app.domain.enums import DocumentType, FindingSource, Severity, TextMethod
from app.engine.reconciliation import (
    ApplicantFacts,
    DocumentInfo,
    ReconciliationInput,
    reconcile,
)
from app.extractors.bank_statement import extract_bank_statement
from app.extractors.bank_tables import read_pipe_table
from app.services.ingestion_service import (
    ERR_FILE_INVALID,
    ERR_IMAGE_TOO_SMALL,
    validate_file,
)
from app.services.policy_service import load_profiles_from_dir
from app.splitter import LocalSubmissionFile, read_pages
from app.splitter.vision import (
    MAX_IMAGE_LONG_EDGE_PX,
    InMemoryTranscriptionCache,
    VisionTranscription,
    image_file_to_png_bytes,
    prepare_image_png_bytes,
    transcribe_image_page,
)
from eval.run import run_evaluation
from synth.generate import generate_dataset


class _FakeVisionLLM:
    def __init__(self, responses: dict[str, VisionTranscription] | VisionTranscription | Exception):
        self._responses = responses
        self.calls: int = 0
        self.last_messages: list = []

    def with_structured_output(self, schema):
        parent = self

        class _Runner:
            def invoke(self, messages, config=None):
                parent.calls += 1
                parent.last_messages = messages
                if isinstance(parent._responses, Exception):
                    raise parent._responses
                if isinstance(parent._responses, dict):
                    key = next(iter(parent._responses))
                    return parent._responses[key]
                return parent._responses

        return _Runner()


def _make_image_file(tmp_path: Path, name: str, size: tuple[int, int], fmt: str) -> Path:
    path = tmp_path / name
    img = Image.new("RGB", size, color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((20, 20), "HDFC BANK STATEMENT", fill=(0, 0, 0))
    img.save(path, format=fmt)
    return path


def _make_blank_pdf(tmp_path: Path, name: str = "scan_only.pdf") -> Path:
    path = tmp_path / name
    img = Image.new("RGB", (900, 1200), color=(250, 250, 250))
    img_bytes = io.BytesIO()
    img.save(img_bytes, format="PNG")
    img_path = tmp_path / "_tmp_blank.png"
    img_path.write_bytes(img_bytes.getvalue())
    c = canvas.Canvas(str(path), pagesize=A4)
    c.drawImage(str(img_path), 0, 0, width=595, height=842)
    c.showPage()
    c.save()
    return path


def test_prepare_image_downscales_and_transposes_exif(tmp_path: Path):
    # Create portrait-tagged landscape image (EXIF orientation 6 = 90 deg CCW -> 270 deg CW).
    img = Image.new("RGB", (3200, 1600), color=(255, 255, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation=6
    jpg_path = tmp_path / "exif_large.jpg"
    img.save(jpg_path, format="JPEG", exif=exif)

    png_bytes = image_file_to_png_bytes(jpg_path)
    with Image.open(io.BytesIO(png_bytes)) as out:
        assert out.format == "PNG"
        assert max(out.size) == MAX_IMAGE_LONG_EDGE_PX
        # After orientation=6 transpose, height >= width -> portrait 1200x2400
        assert out.size[1] > out.size[0]

    small = Image.new("L", (400, 300), color=200)
    out_small = prepare_image_png_bytes(small)
    with Image.open(io.BytesIO(out_small)) as converted:
        assert converted.mode == "RGB"
        assert converted.size == (400, 300)


def test_validate_image_dimensions_and_magic(tmp_path: Path):
    small_png = _make_image_file(tmp_path, "small.png", (600, 1000), "PNG")
    res_small = validate_file(small_png, "image/png", max_bytes=5_000_000, max_pages=10)
    assert not res_small.valid
    assert res_small.failure_code == ERR_IMAGE_TOO_SMALL

    ok_jpg = _make_image_file(tmp_path, "ok.jpg", (900, 1200), "JPEG")
    res_ok = validate_file(ok_jpg, "image/jpeg", max_bytes=5_000_000, max_pages=10)
    assert res_ok.valid
    assert res_ok.page_count == 1

    fake_jpg = tmp_path / "fake.jpg"
    fake_jpg.write_bytes(b"NOT_A_JPEG_FILE_AT_ALL")
    res_fake = validate_file(fake_jpg, "image/jpeg", max_bytes=5_000_000, max_pages=10)
    assert not res_fake.valid
    assert res_fake.failure_code == ERR_FILE_INVALID


def test_transcribe_image_caches_by_checksum_and_handles_low_legibility(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_VISION", True)
    monkeypatch.setattr(settings, "VISION_MIN_CONFIDENCE", Decimal("0.70"))

    png_bytes = prepare_image_png_bytes(Image.new("RGB", (800, 1000), color=(255, 255, 255)))
    cache = InMemoryTranscriptionCache()
    vlm = _FakeVisionLLM(
        VisionTranscription(
            text="HDFC BANK STATEMENT\n| Date | Narration | Debit | Credit | Balance |\n"
            "| 01/04/2026 | NEFT IN | | 10,000.00 | 10,000.00 |",
            legibility="0.92",
            is_document_page=True,
            rotation_applied=0,
            illegible_count=0,
        )
    )
    res1 = transcribe_image_page(
        png_bytes, vision_llm=vlm, cache=cache, file_checksum="abc123", page_in_file=1
    )
    assert res1.text_method == TextMethod.LLM_VISION
    assert res1.has_text_layer is True
    assert res1.vision_confidence == Decimal("0.920")
    assert vlm.calls == 1
    assert "<untrusted_document_image>" in vlm.last_messages[1].content[0]["text"]

    # Cache hit skips VLM call completely
    res2 = transcribe_image_page(
        png_bytes, vision_llm=vlm, cache=cache, file_checksum="abc123", page_in_file=1
    )
    assert res2 == res1
    assert vlm.calls == 1

    # Low legibility flags low_legibility signal
    low_vlm = _FakeVisionLLM(
        VisionTranscription(
            text="State Bank of India [illegible] statement page 1",
            legibility="0.55",
            is_document_page=True,
            rotation_applied=90,
            illegible_count=1,
        )
    )
    res_low = transcribe_image_page(
        png_bytes, vision_llm=low_vlm, cache=cache, file_checksum="low1"
    )
    assert res_low.text_method == TextMethod.LLM_VISION
    assert res_low.signals.get("low_legibility") is True

    # Failure degrades cleanly to NONE
    bad_vlm = _FakeVisionLLM(RuntimeError("network timeout"))
    res_err = transcribe_image_page(
        png_bytes, vision_llm=bad_vlm, cache=cache, file_checksum="err1"
    )
    assert res_err.text_method == TextMethod.NONE
    assert res_err.has_text_layer is False


def test_read_pages_and_pipe_table_bank_extraction(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_VISION", True)
    jpg_path = _make_image_file(tmp_path, "stmt.jpg", (900, 1200), "JPEG")
    blank_pdf = _make_blank_pdf(tmp_path)

    page_text = (
        "HDFC BANK\n"
        "Account Holder: ACME TRADERS\n"
        "Account No: XXXX1234\n"
        "Statement Period: 01/04/2026 to 30/04/2026\n"
        "Opening Balance: 10,000.00\n"
        "| Date | Narration | Debit | Credit | Balance |\n"
        "|---|---|---|---|---|\n"
        "| 01/04/2026 | NEFT CR CLIENT A | | 5,000.00 | 15,000.00 |\n"
        "| 02/04/2026 | SUPPLIER PAY | 2,000.00 | | 13,000.00 |\n"
    )
    vlm = _FakeVisionLLM(
        VisionTranscription(
            text=page_text, legibility="0.95", is_document_page=True, illegible_count=0
        )
    )

    files = [
        LocalSubmissionFile(
            file_id="f1",
            file_index=0,
            path=jpg_path,
            content_type="image/jpeg",
            declared_doc_type=None,
            file_checksum="c1",
            first_page_number=1,
            page_count=1,
        ),
        LocalSubmissionFile(
            file_id="f2",
            file_index=1,
            path=blank_pdf,
            content_type="application/pdf",
            declared_doc_type=None,
            file_checksum="c2",
            first_page_number=2,
            page_count=1,
        ),
    ]
    pages = read_pages(files, vision=vlm, cache=InMemoryTranscriptionCache())
    assert len(pages) == 2
    assert all(p.text_method == TextMethod.LLM_VISION for p in pages)

    raw_tbl = read_pipe_table(page_text, 1, None)
    assert raw_tbl is not None
    assert len(raw_tbl.rows) == 2

    extraction = extract_bank_statement(
        jpg_path,
        [(1, 1)],
        pages[0].text,
        page_texts={1: pages[0].text},
        vision_pages={1},
    )
    assert extraction.status == "EXTRACTED"
    assert extraction.summary["rows_balance_ok"] == 2
    assert len(extraction.rows) == 2
    assert extraction.rows[1].balance == Decimal("13000.00")


def test_reconciliation_emits_vision_findings():
    import uuid

    spec = next(
        p.spec
        for p in load_profiles_from_dir(Path("policies/profiles"))
        if p.spec.profile_key == "working_capital_small"
    )
    doc_id = uuid.uuid4()
    file_id = uuid.uuid4()
    findings = reconcile(
        ReconciliationInput(
            applicant=ApplicantFacts(
                business_name="Acme Traders",
                applicant_name="Ramesh Kumar",
                declared_monthly_revenue=Decimal("100000"),
                declared_existing_emi_total=Decimal("0"),
            ),
            metrics={},
            transactions=[],
            documents=[
                DocumentInfo(
                    document_id=doc_id,
                    file_id=file_id,
                    doc_type=DocumentType.APPLICATION_FORM,
                    page_start=1,
                    page_end=2,
                    extraction_status="NOT_APPLICABLE",
                )
            ],
            total_pages=2,
            missing_required_documents=[],
            unknown_page_numbers=[],
            image_only_page_numbers=[],
            vision_page_numbers=[1, 2],
            low_legibility_vision_pages=[2],
            duplicate_file_ids=[],
            invalid_files=[],
            identities=[],
        ),
        spec,
    )
    by_code = {f.code: f for f in findings}
    assert "FND_DOC_VISION_TRANSCRIBED" in by_code
    assert by_code["FND_DOC_VISION_TRANSCRIBED"].severity == Severity.LOW
    assert by_code["FND_DOC_VISION_TRANSCRIBED"].source == FindingSource.RULE
    assert "FND_DOC_VISION_LOW_LEGIBILITY" in by_code
    assert by_code["FND_DOC_VISION_LOW_LEGIBILITY"].severity == Severity.MEDIUM


def test_synthetic_image_pipeline_end_to_end(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_VISION", True)
    dataset_dir = generate_dataset(
        seed=91,
        count=1,
        name="vision_unit",
        personas_arg="CLEAN",
        months=1,
        layouts_arg="L1",
        images_ratio=1.0,
        out_dir=tmp_path / "synth",
    )
    gt = json.loads((dataset_dir / "case_0001.ground_truth.json").read_text(encoding="utf-8"))
    assert all(p["source"] == "image" for p in gt["pages"])
    assert "FND_DOC_VISION_TRANSCRIBED" in gt["expected_incidental"]

    # Build a deterministic VLM stub keyed cleanly on per_doc / combined pages by reading the
    # synthetic ground truth header + transactions as a verbatim pipe table!
    first_txn = gt["transactions"][0]
    first_amt = Decimal(first_txn["amount"])
    first_bal = Decimal(first_txn["balance"])
    opening_bal = (
        first_bal - first_amt if first_txn["direction"] == "CREDIT" else first_bal + first_amt
    )
    bank_header = (
        f"HDFC BANK — {gt['bank_name']}\n"
        f"Account Holder: {gt['declared']['business_name']}\n"
        "Account Number: XXXX4321\n"
        f"Opening Balance: {opening_bal:.2f}\n"
        "| Date | Narration | Debit | Credit | Balance |\n"
        "|---|---|---|---|---|\n"
    )
    bank_txns_by_page: dict[int, list[dict]] = {}
    for t in gt["transactions"]:
        bank_txns_by_page.setdefault(int(t["page_number"]), []).append(t)

    app_text = (
        "MSME LOAN APPLICATION FORM — DECLARED SUMMARY\n"
        f"Business Name: {gt['declared']['business_name']}\n"
        f"Applicant / Proprietor: {gt['declared']['applicant_name']}\n"
        f"PAN (Synthetic): {gt['declared']['declared_pan']}\n"
        f"GSTIN (Synthetic): {gt['declared']['declared_gstin']}\n"
    )
    ordered_texts: list[str] = []
    for pg in gt["pages"]:
        pn = int(pg["page_number"])
        dt = pg["doc_type"]
        if dt == "APPLICATION_FORM":
            ordered_texts.append(app_text)
        elif dt == "OTHER":
            ordered_texts.append("SUBMISSION COVER LETTER\nKindly find enclosed documents.")
        else:
            rows = []
            for t in bank_txns_by_page.get(pn, []):
                deb = t["amount"] if t["direction"] == "DEBIT" else ""
                cre = t["amount"] if t["direction"] == "CREDIT" else ""
                rows.append(
                    f"| {t['txn_date']} | {t['narration']} | {deb} | {cre} | {t['balance']} |"
                )
            ordered_texts.append(bank_header + "\n".join(rows))

    call_idx = {"i": 0}

    class _CycleVisionLLM:
        def with_structured_output(self, schema):
            class _R:
                def invoke(self, _messages, config=None):
                    txt = ordered_texts[call_idx["i"] % len(ordered_texts)]
                    call_idx["i"] += 1
                    return VisionTranscription(
                        text=txt, legibility="0.96", is_document_page=True, illegible_count=0
                    )

            return _R()

    summary, md_path, _ = run_evaluation(
        dataset_dir=dataset_dir,
        llm_mode="custom",
        upload_mode="combined",
        reports_dir=tmp_path / "reports",
        llm_override=lambda purpose: _CycleVisionLLM() if purpose == "vision" else None,
    )
    assert md_path.exists()
    sc11 = next(row for row in summary["sc_results"] if row["id"] == "SC-11")
    assert Decimal(sc11["actual"]) == Decimal("1.0000")
    assert hashlib.sha256(md_path.read_bytes()).hexdigest()


def test_cached_page_signals_never_override_the_fresh_classification():
    """Persisted page signals hold that run's classification (e.g. reason=duplicate_file for the
    second copy of a file). Re-used as cache they must not relabel the page in a later run."""
    import uuid

    from app.splitter.split import _classify
    from app.splitter.types import PageText
    from app.splitter.vision import vision_only_signals

    persisted = {
        "reason": "duplicate_file",
        "duplicate_of_file_id": str(uuid.uuid4()),
        "scores": {"BANK_STATEMENT": 9},
        "illegible_count": 0,
        "low_legibility": True,
        "vision_prompt_version": "v1.0.0",
    }
    assert vision_only_signals(persisted) == {
        "illegible_count": 0,
        "low_legibility": True,
        "vision_prompt_version": "v1.0.0",
    }

    text = (
        "STATEMENT OF ACCOUNT\nAccount Number XXXX1234 IFSC Opening Balance Closing Balance "
        "Withdrawal Deposit\n"
    ) * 3
    page = PageText(
        page_number=1,
        file_id=uuid.uuid4(),
        page_in_file=1,
        text=text,
        char_count=len(text),
        has_text_layer=True,
        text_method=TextMethod.LLM_VISION,
        vision_signals=persisted,  # even unfiltered, the classification's own keys win
    )
    out = _classify([page], set(), None)[1]
    assert out.detected_type == DocumentType.BANK_STATEMENT
    assert out.signals["reason"] == "rules" and out.signals["low_legibility"] is True


def test_read_pages_runs_vision_calls_concurrently_in_page_order(tmp_path: Path, monkeypatch):
    """Scanned pages are transcribed in parallel (bounded), results keep page order, and a file
    repeated in the same submission is transcribed once."""
    import threading
    import time

    from app.splitter import page_text
    from app.splitter.vision import CachedTranscription

    monkeypatch.setattr(settings, "ENABLE_VISION", True)
    monkeypatch.setattr(page_text, "render_pdf_page_to_png_bytes", lambda page: b"png")
    pages_per_file = 6
    path = tmp_path / "scan6.pdf"
    c = canvas.Canvas(str(path), pagesize=A4)
    for _ in range(pages_per_file):
        c.rect(50, 50, 100, 100)  # no text layer: every page needs vision
        c.showPage()
    c.save()

    lock = threading.Lock()
    state = {"now": 0, "peak": 0, "calls": []}

    def fake_transcribe(png_bytes, *, vision_llm, cache, file_checksum, page_in_file):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
            state["calls"].append((file_checksum, page_in_file))
        time.sleep(0.15 if page_in_file == 1 else 0.05)  # page 1 finishes last
        with lock:
            state["now"] -= 1
        return CachedTranscription(
            page_text=f"transcribed {file_checksum} page {page_in_file} " * 2,
            char_count=40,
            has_text_layer=True,
            text_method=TextMethod.LLM_VISION,
        )

    monkeypatch.setattr(page_text, "transcribe_image_page", fake_transcribe)

    def file(fid, index, checksum, first):
        return LocalSubmissionFile(
            fid, index, path, "application/pdf", None, checksum, first, pages_per_file
        )

    files = [file("a", 0, "same", 1), file("b", 1, "same", 7), file("c", 2, "other", 13)]
    started = time.perf_counter()
    pages = read_pages(files, vision=object(), cache=None, max_concurrency=3)
    elapsed = time.perf_counter() - started

    assert [p.page_number for p in pages] == list(range(1, 19))
    assert [p.page_in_file for p in pages] == list(range(1, 7)) * 3
    assert pages[6].text.startswith("transcribed same page 1")  # duplicate copy re-uses result
    assert pages[12].text.startswith("transcribed other page 1")
    assert sorted(state["calls"]) == sorted(
        [("same", i) for i in range(1, 7)] + [("other", i) for i in range(1, 7)]
    )
    assert 1 < state["peak"] <= 3  # parallel, but never above the cap
    assert elapsed < 12 * 0.05 + 2 * 0.15  # faster than one call after another
