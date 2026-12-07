"""Phase-1 end-to-end integration tests (P1-14):
1. Offline checks confirming legacy routes are retired (404) and Celery eager dispatch works.
2. Full PostgreSQL + HTTP + eager Celery E2E covering:
   - Combined unlabelled PDF pack -> ingestion -> analysis -> review -> APPROVED -> audit verify
   - Labelled multi-file pack with JPEG image -> vision -> review -> REJECTED -> audit verify
"""

# ruff: noqa: F811

import asyncio
import io
import os
import random
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from langgraph.checkpoint.memory import MemorySaver  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.task_names import ANALYSIS_TASK, INGESTION_TASK, RESUME_ANALYSIS_TASK  # noqa: E402
from app.domain.enums import ReviewerRole  # noqa: E402
from app.main import app  # noqa: E402
from app.repositories.reviewers_repo import Reviewer  # noqa: E402
from app.services.document_pipeline import SplitterPipeline  # noqa: E402
from app.services.policy_service import load_profiles_from_dir, sync_profiles  # noqa: E402
from app.services.reviewer_service import generate_api_key  # noqa: E402
from app.splitter.vision import VisionTranscription  # noqa: E402
from app.tasks import ingestion as ingestion_task_mod  # noqa: E402
from app.tasks import workflow as workflow_task_mod  # noqa: E402
from app.worker import celery_app  # noqa: E402
from synth.docs.image_render import render_pdf_to_images  # noqa: E402
from synth.generate import generate_dataset  # noqa: E402
from tests.integration.test_submissions_postgres import FakeS3  # noqa: E402
from tests.unit.test_classifier import StubLLM  # noqa: E402

TEST_DB_URL = os.getenv("TEST_DATABASE_URL")
PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"


def _classifier_stub():
    return StubLLM(
        lambda item: (
            ("OPERATING_REVENUE" if item["direction"] == "CREDIT" else "SUPPLIER_PAYMENT"),
            "0.92",
        )
    )


class _VisionStub:
    def __init__(self, text_body: str):
        self._text = text_body

    def with_structured_output(self, schema):
        text_body = self._text

        class _R:
            def invoke(self, _messages, config=None):
                return VisionTranscription(
                    text=text_body,
                    legibility="0.95",
                    is_document_page=True,
                    rotation_applied=0,
                    illegible_count=0,
                )

        return _R()


# ---------------------------------------------------------------------------
# Always-on offline E2E regression tests (no Postgres required)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_routes_retired_and_v2_routes_registered():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.get("/health")).status_code == 200
        # Legacy prototype routes retired in P1-14
        assert (await ac.post("/api/v1/documents/presigned-url", json={})).status_code == 404
        assert (await ac.post("/api/v1/workflows/start", json={})).status_code == 404
        assert (await ac.post("/api/v1/workflows/t1/resume", json={})).status_code == 404
        assert (await ac.get("/api/v1/audit/ledger/B-1")).status_code == 404
        # v2 endpoints are active (unauthenticated -> 401)
        assert (await ac.get("/api/v1/applications")).status_code == 401
        assert (await ac.get("/api/v1/policies")).status_code == 401
        assert (await ac.get("/api/v1/audit/verify")).status_code == 401


def test_eager_celery_tasks_registered_and_dispatchable(monkeypatch):
    assert INGESTION_TASK in celery_app.tasks
    assert ANALYSIS_TASK in celery_app.tasks
    assert RESUME_ANALYSIS_TASK in celery_app.tasks

    seen: list[tuple[str, str]] = []

    async def fake_ingest(sub_id):
        seen.append(("ingest", str(sub_id)))
        return "processed"

    async def fake_start(factory, sub_id):
        seen.append(("start", str(sub_id)))
        return SimpleNamespace(run_id=uuid.uuid4(), reason="started")

    async def fake_exec_analysis(run_id, *, fresh=True):
        seen.append(("analyze", str(run_id)))
        return {"analysis_run_id": str(run_id), "outcome": "awaiting_decision"}

    async def fake_exec_resume(run_id, decision):
        seen.append(("resume", f"{run_id}:{decision['decision']}"))
        return {"analysis_run_id": str(run_id), "outcome": "COMPLETED"}

    monkeypatch.setattr(ingestion_task_mod, "ingest_submission", fake_ingest)
    monkeypatch.setattr("app.services.analysis_service.start_analysis_run", fake_start)
    monkeypatch.setattr(workflow_task_mod, "execute_analysis", fake_exec_analysis)
    monkeypatch.setattr(workflow_task_mod, "execute_resume", fake_exec_resume)
    monkeypatch.setattr(celery_app.conf, "task_always_eager", True)
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", True)

    sub_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    res_ing = celery_app.tasks[INGESTION_TASK].apply(args=[sub_id], throw=True).result
    res_an = celery_app.tasks[ANALYSIS_TASK].apply(args=[sub_id], throw=True).result
    res_rs = (
        celery_app.tasks[RESUME_ANALYSIS_TASK]
        .apply(
            args=[run_id, {"decision": "APPROVED", "reviewer_id": str(uuid.uuid4())}],
            throw=True,
        )
        .result
    )

    assert res_ing == "processed"
    assert res_an["outcome"] == "awaiting_decision"
    assert res_rs["outcome"] == "COMPLETED"
    assert [step for step, _ in seen] == ["ingest", "start", "analyze", "resume"]


# ---------------------------------------------------------------------------
# Full Real-Postgres + HTTP + Eager Celery Phase-1 E2E (skipped without TEST_DATABASE_URL)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def e2e_env(monkeypatch, tmp_path):
    if not TEST_DB_URL:
        pytest.skip("TEST_DATABASE_URL is not set")

    sync_url = TEST_DB_URL.replace("postgresql+psycopg://", "postgresql://")
    db_name = sync_url.rsplit("/", 1)[-1].split("?", 1)[0]
    if "test" not in db_name.lower():
        pytest.fail(f"Refusing to reset non-test database '{db_name}'.")

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", sync_url)

    async_url = (
        TEST_DB_URL
        if TEST_DB_URL.startswith("postgresql+psycopg://")
        else TEST_DB_URL.replace("postgresql://", "postgresql+psycopg://")
    )
    setup_engine = create_async_engine(async_url, poolclass=NullPool)
    try:
        async with setup_engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
    finally:
        await setup_engine.dispose()

    command.upgrade(cfg, "head")

    engine = create_async_engine(async_url, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    fake_s3 = FakeS3()
    monkeypatch.setattr("app.core.storage.s3_client", fake_s3)
    monkeypatch.setattr(settings, "ENABLE_VISION", True)
    monkeypatch.setattr(settings, "WEBHOOK_URL", None)

    # Seed active profiles + INTAKE and UNDERWRITER reviewers with real API keys
    intake_plain, intake_prefix, intake_hash = generate_api_key()
    uw_plain, uw_prefix, uw_hash = generate_api_key()
    async with factory() as db:
        await sync_profiles(db, load_profiles_from_dir(PROFILES_DIR))
        now = datetime.now(UTC)
        db.add(
            Reviewer(
                id=uuid.uuid4(),
                display_name="E2E Intake",
                email="intake@e2e.test",
                role=str(ReviewerRole.INTAKE),
                api_key_prefix=intake_prefix,
                api_key_hash=intake_hash,
                is_active=True,
                created_at=now,
            )
        )
        db.add(
            Reviewer(
                id=uuid.uuid4(),
                display_name="E2E Underwriter",
                email="uw@e2e.test",
                role=str(ReviewerRole.UNDERWRITER),
                api_key_prefix=uw_prefix,
                api_key_hash=uw_hash,
                is_active=True,
                created_at=now,
            )
        )
        await db.commit()

    # Override FastAPI DB dependency cleanly using NullPool factory so eager Celery threads work
    async def _override_db():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db

    # Wire eager Celery (redirect send_task -> tasks[name].apply) + NullPool + MemorySaver
    from concurrent.futures import ThreadPoolExecutor

    def _eager_run_async(coro):
        def _runner():
            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            return asyncio.run(coro)

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_runner).result()

    vision_stub = _VisionStub("")
    monkeypatch.setattr(celery_app.conf, "task_always_eager", True)
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", True)
    monkeypatch.setattr(ingestion_task_mod, "run_async", _eager_run_async)
    monkeypatch.setattr(workflow_task_mod, "run_async", _eager_run_async)
    monkeypatch.setattr(
        celery_app,
        "send_task",
        lambda name, args=None, kwargs=None, **_kw: celery_app.tasks[name].apply(
            args=args or (), kwargs=kwargs or {}, throw=True
        ),
    )

    orig_ingest = ingestion_task_mod.ingest_submission
    orig_exec_analysis = workflow_task_mod.execute_analysis
    orig_exec_resume = workflow_task_mod.execute_resume
    shared_cp = MemorySaver()

    from app.services.analysis_graph import GraphDeps, build_graph

    graph = build_graph(
        GraphDeps(
            session_factory=factory,
            llm_factory=lambda purpose: _classifier_stub() if purpose == "classifier" else None,
        ),
        checkpointer=shared_cp,
    )

    async def _eager_ingest(sub_id):
        return await orig_ingest(
            sub_id,
            session_factory=factory,
            temp_root=Path(tmp_path),
            pipeline=SplitterPipeline(
                llm_factory=lambda: None,
                vision_llm_factory=lambda: vision_stub,
            ),
        )

    async def _eager_exec_analysis(run_id, *, fresh=True):
        return await orig_exec_analysis(run_id, fresh=fresh, graph=graph)

    async def _eager_exec_resume(run_id, decision):
        return await orig_exec_resume(run_id, decision, graph=graph, session_factory=factory)

    from app.services import analysis_service as analysis_svc_mod

    orig_start = analysis_svc_mod.start_analysis_run

    monkeypatch.setattr("app.core.database.AsyncSessionLocal", factory)
    monkeypatch.setattr(ingestion_task_mod, "ingest_submission", _eager_ingest)
    monkeypatch.setattr(workflow_task_mod, "execute_analysis", _eager_exec_analysis)
    monkeypatch.setattr(workflow_task_mod, "execute_resume", _eager_exec_resume)
    monkeypatch.setattr(
        analysis_svc_mod,
        "start_analysis_run",
        lambda _factory, sub_id: orig_start(factory, sub_id),
    )

    try:
        yield {
            "fake_s3": fake_s3,
            "intake_key": intake_plain,
            "uw_key": uw_plain,
            "vision_stub": vision_stub,
        }
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_phase1_e2e_combined_pdf_and_labelled_image_via_http(e2e_env, tmp_path):
    import json

    dataset = generate_dataset(
        seed=303,
        count=1,
        name="p1_14_e2e",
        personas_arg="CLEAN",
        months=3,
        layouts_arg="L1",
        out_dir=tmp_path / "synth",
    )
    gt = json.loads((dataset / "case_0001.ground_truth.json").read_text(encoding="utf-8"))
    decl = dict(gt["declared"])
    combined_pdf = (dataset / "case_0001.pdf").read_bytes()
    files_dir = dataset / "case_0001_files"
    bank_pdf = (files_dir / "bank_statement.pdf").read_bytes()
    form_pdf = (files_dir / "application_form.pdf").read_bytes()

    # Render application_form.pdf to a valid JPEG scan (>= 800px short side)
    jpg_bytes = render_pdf_to_images(form_pdf, random.Random(1), dpi=150, output_format="JPEG")[0]
    with Image.open(io.BytesIO(jpg_bytes)) as img:
        assert min(img.size) >= 800

    e2e_env["vision_stub"]._text = (
        "MSME LOAN APPLICATION FORM — DECLARED SUMMARY\n"
        f"Business Name: {decl['business_name']}\n"
        f"Applicant / Proprietor: {decl['applicant_name']}\n"
        f"PAN (Synthetic): {decl['declared_pan']}\n"
        f"GSTIN (Synthetic): {decl['declared_gstin']}\n"
        f"Requested Loan Amount (INR): {decl['requested_amount']}\n"
    )

    intake_headers = {"X-API-Key": e2e_env["intake_key"]}
    uw_headers = {"X-API-Key": e2e_env["uw_key"]}
    fake_s3: FakeS3 = e2e_env["fake_s3"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # ---- Flow A: Combined unlabelled PDF -> APPROVED ----
        r_app1 = await client.post("/api/v1/applications", json=decl, headers=intake_headers)
        assert r_app1.status_code == 201
        app1_id = r_app1.json()["id"]

        r_sub1 = await client.post(
            f"/api/v1/applications/{app1_id}/submissions", headers=intake_headers
        )
        assert r_sub1.status_code == 201
        sub1_id = r_sub1.json()["id"]

        r_pre1 = await client.post(
            f"/api/v1/applications/{app1_id}/submissions/{sub1_id}/files/presigned-url",
            json={"original_filename": "combined_pack.pdf", "content_type": "application/pdf"},
            headers=intake_headers,
        )
        assert r_pre1.status_code == 201
        fake_s3.objects[r_pre1.json()["upload"]["fields"]["key"]] = combined_pdf

        r_comp1 = await client.post(
            f"/api/v1/applications/{app1_id}/submissions/{sub1_id}/complete",
            headers=intake_headers,
        )
        assert r_comp1.status_code == 202

        r_rev1 = await client.get(f"/api/v1/applications/{app1_id}/review", headers=uw_headers)
        assert r_rev1.status_code == 200
        rev1 = r_rev1.json()
        assert rev1["application"]["status"] == "IN_REVIEW"
        assert rev1["analysis_run"]["status"] == "AWAITING_DECISION"
        assert "Credit Review Memo" in rev1["memo_draft_markdown"]
        assert "verified_monthly_revenue" in rev1["key_metrics"]

        r_memo1 = await client.get(f"/api/v1/applications/{app1_id}/memo", headers=uw_headers)
        assert r_memo1.status_code == 200
        assert r_memo1.json()["version"] == 1

        r_dec1 = await client.post(
            f"/api/v1/applications/{app1_id}/decision",
            json={
                "decision": "APPROVED",
                "comments": "Verified clean statement.",
                "analysis_run_id": rev1["analysis_run"]["id"],
            },
            headers=uw_headers,
        )
        assert r_dec1.status_code == 202

        r_memo1_final = await client.get(f"/api/v1/applications/{app1_id}/memo", headers=uw_headers)
        assert r_memo1_final.status_code == 200
        assert r_memo1_final.json()["version"] == 2

        r_after1 = await client.get(f"/api/v1/applications/{app1_id}", headers=uw_headers)
        assert r_after1.json()["status"] == "REFERRED_FOR_SANCTION"

        r_ver1 = await client.get(
            f"/api/v1/applications/{app1_id}/audit/verify", headers=uw_headers
        )
        assert r_ver1.status_code == 200
        assert r_ver1.json()["chain_intact"] is True

        # ---- Flow B: Labelled files incl. JPEG image -> REJECTED ----
        decl2 = {**decl, "external_ref": f"{decl['external_ref']}-IMG"}
        r_app2 = await client.post("/api/v1/applications", json=decl2, headers=intake_headers)
        assert r_app2.status_code == 201
        app2_id = r_app2.json()["id"]

        r_sub2 = await client.post(
            f"/api/v1/applications/{app2_id}/submissions", headers=intake_headers
        )
        assert r_sub2.status_code == 201
        sub2_id = r_sub2.json()["id"]

        r_pre_img = await client.post(
            f"/api/v1/applications/{app2_id}/submissions/{sub2_id}/files/presigned-url",
            json={
                "original_filename": "application_form.jpg",
                "content_type": "image/jpeg",
                "declared_doc_type": "APPLICATION_FORM",
            },
            headers=intake_headers,
        )
        assert r_pre_img.status_code == 201
        fake_s3.objects[r_pre_img.json()["upload"]["fields"]["key"]] = jpg_bytes

        r_pre_bank = await client.post(
            f"/api/v1/applications/{app2_id}/submissions/{sub2_id}/files/presigned-url",
            json={
                "original_filename": "bank_statement.pdf",
                "content_type": "application/pdf",
                "declared_doc_type": "BANK_STATEMENT",
            },
            headers=intake_headers,
        )
        assert r_pre_bank.status_code == 201
        fake_s3.objects[r_pre_bank.json()["upload"]["fields"]["key"]] = bank_pdf

        r_comp2 = await client.post(
            f"/api/v1/applications/{app2_id}/submissions/{sub2_id}/complete",
            headers=intake_headers,
        )
        assert r_comp2.status_code == 202

        r_rev2 = await client.get(f"/api/v1/applications/{app2_id}/review", headers=uw_headers)
        assert r_rev2.status_code == 200
        rev2 = r_rev2.json()
        assert rev2["application"]["status"] == "IN_REVIEW"
        assert any(f["code"] == "FND_DOC_VISION_TRANSCRIBED" for f in rev2["findings"])
        page1_ev = await client.get(f"/api/v1/applications/{app2_id}/pages/1", headers=uw_headers)
        assert page1_ev.status_code == 200
        assert page1_ev.json()["text_method"] == "LLM_VISION"

        r_dec2 = await client.post(
            f"/api/v1/applications/{app2_id}/decision",
            json={
                "decision": "REJECTED",
                "comments": "Declining image-pack smoke case.",
                "analysis_run_id": rev2["analysis_run"]["id"],
            },
            headers=uw_headers,
        )
        assert r_dec2.status_code == 202

        r_after2 = await client.get(f"/api/v1/applications/{app2_id}", headers=uw_headers)
        assert r_after2.json()["status"] == "REJECTED"

        r_ver2 = await client.get(
            f"/api/v1/applications/{app2_id}/audit/verify", headers=uw_headers
        )
        assert r_ver2.status_code == 200
        assert r_ver2.json()["chain_intact"] is True
