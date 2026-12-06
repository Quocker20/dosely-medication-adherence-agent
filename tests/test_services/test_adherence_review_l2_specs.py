"""L2 failing specs for the adherence_review audit items ADH-10..18 (TDD).

Every test here describes behaviour that does NOT exist yet; they are written
against observable behaviour (orchestrator inputs/outputs, prompts sent to the
mocked LLM, repository call arguments) rather than new function signatures, so
the implementation is free to choose its own shape.

No network: get_llm / classify_remedy are mocked, repositories are mocks. The
single DB-backed spec (L2-01) follows the pattern of
test_adherence_review_indicators.py.
"""
import asyncio
import re
import time
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from src.core.config import get_settings
from src.core.database import AsyncSessionLocal, engine
from src.core.security import hash_password
from src.modules.adherence.models import HealthSurvey, SymptomReport
from src.modules.adherence_review.enums import Severity
from src.modules.adherence_review.llm import (
    FALLBACK_REMEDY_ANALYSIS,
    RemedyAnalysis,
    RemedyClass,
    RemedyContext,
    classify_remedy,
)
from src.modules.adherence_review.models import AdherenceReview
from src.modules.adherence_review.repository import (
    AdherenceIndicatorRepository,
    PatientRosterEntry,
    TrendIndicators,
    compute_window_bounds,
)
from src.modules.adherence_review.service import compute_severity
from src.modules.agents.models import ScheduledDose
from src.modules.auth.models import User
from src.modules.auth.repository import AuthRepository
from src.modules.patients.models import PatientProfile
from src.modules.patients.repository import PatientRepository
from src.modules.prescriptions.models import Prescription, PrescriptionItem
from tests.test_services.test_adherence_review_orchestrator import (
    REVIEW_DATE,
    _make_service,
    _patched,
    _severity_row,
    _stop,
)


def _real_cfg(**overrides):
    """Real Settings (so any new config field a fix adds has its real default)."""
    return get_settings().model_copy(update=overrides)


# ---------------------------------------------------------------------------
# L2-01 (ADH-10, B07): critical-missed bump only counts recent misses
# ---------------------------------------------------------------------------

CRIT_A_PHONE = "+84900810001"
CRIT_B_PHONE = "+84900810002"
_CRIT_PHONES = (CRIT_A_PHONE, CRIT_B_PHONE)


async def _purge_crit() -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            ids = (await db.execute(select(User.id).where(User.phone.in_(_CRIT_PHONES)))).scalars().all()
            if not ids:
                return
            await db.execute(delete(AdherenceReview).where(AdherenceReview.patient_id.in_(ids)))
            await db.execute(delete(ScheduledDose).where(ScheduledDose.patient_id.in_(ids)))
            await db.execute(delete(SymptomReport).where(SymptomReport.patient_id.in_(ids)))
            await db.execute(delete(HealthSurvey).where(HealthSurvey.patient_id.in_(ids)))
            await db.execute(delete(Prescription).where(Prescription.patient_id.in_(ids)))
            await db.execute(delete(PatientProfile).where(PatientProfile.user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))


@pytest_asyncio.fixture
async def _crit_clean_slate():
    await engine.dispose()
    await _purge_crit()
    yield
    await _purge_crit()
    await engine.dispose()


async def _seed_patient_with_one_critical_miss(phone: str, window_start: datetime, miss_at: datetime) -> uuid.UUID:
    """9 TAKEN non-critical doses (90% -> band NONE) plus ONE missed critical
    dose at `miss_at`; total=10 >= min doses."""
    async with AsyncSessionLocal() as db:
        async with db.begin():
            user = await AuthRepository(db).create_user(
                phone=phone, hashed_password=hash_password("123456"), role="PATIENT"
            )
            await PatientRepository(db).create_patient_profile(user_id=user.id, name="Crit Patient")
            rx = Prescription(patient_id=user.id, doctor_id=None, status="APPROVED")
            db.add(rx)
            await db.flush()
            slots = [(window_start + timedelta(hours=1 + i), "TAKEN", False) for i in range(9)]
            slots.append((miss_at, "MISSED", True))
            for at, status, critical in slots:
                item = PrescriptionItem(
                    prescription_id=rx.id,
                    medication_id=None,
                    display_name="Warfarin" if critical else "Metformin 500mg",
                    dose_unit="VIEN",
                    start_date=at.date(),
                    is_critical=critical,
                )
                db.add(item)
                await db.flush()
                db.add(
                    ScheduledDose(
                        prescription_item_id=item.id,
                        patient_id=user.id,
                        original_scheduled_at=at,
                        current_scheduled_at=at,
                        status=status,
                        taken_at=at if status == "TAKEN" else None,
                        medication_id=None,
                        is_critical=critical,
                    )
                )
            return user.id


async def _severity_for(patient_id: uuid.UUID, cfg, window_start, window_end) -> Severity:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            rows = await AdherenceIndicatorRepository(db).get_severity_indicators(
                window_start, window_end, cfg.missed_dose_overdue_minutes
            )
    ind = next(r for r in rows if r.patient_id == patient_id)
    assert ind.total == 10 and ind.taken == 9  # seed sanity
    return compute_severity(ind, None, cfg)


class TestCriticalMissRecency:
    @pytest.mark.asyncio
    async def test_critical_miss_older_than_3_days_does_not_raise_severity(self, _crit_clean_slate):
        # spec: L2-01
        cfg = _real_cfg()
        start, end = compute_window_bounds(date.today(), 7, cfg.adherence_review_timezone)
        pid = await _seed_patient_with_one_critical_miss(CRIT_A_PHONE, start, miss_at=end - timedelta(days=5))
        assert await _severity_for(pid, cfg, start, end) == Severity.NONE

    @pytest.mark.asyncio
    async def test_critical_miss_within_last_3_days_still_raises_severity(self, _crit_clean_slate):
        # spec: L2-01
        cfg = _real_cfg()
        start, end = compute_window_bounds(date.today(), 7, cfg.adherence_review_timezone)
        pid = await _seed_patient_with_one_critical_miss(CRIT_B_PHONE, start, miss_at=end - timedelta(days=1))
        assert await _severity_for(pid, cfg, start, end) == Severity.MILD


# ---------------------------------------------------------------------------
# L2-02 (ADH-11): trend needs a minimum prior-window dose count
# ---------------------------------------------------------------------------


class TestTrendMinimumDoses:
    @pytest.mark.asyncio
    async def test_prior_window_below_min_doses_gives_no_trend(self):
        # spec: L2-02
        cfg = _real_cfg()
        assert cfg.adherence_review_min_doses == 5
        patient_id = uuid.uuid4()
        # Current 7/10 = 70% -> MILD band. Prior 3/3 = 100% (only 3 doses,
        # below min_doses=5): the naive -30 delta would bump MILD -> MODERATE.
        service, indicator_repo, review_repo, _, _ = _make_service()
        indicator_repo.get_severity_indicators.return_value = [_severity_row(patient_id, total=10, taken=7)]
        indicator_repo.get_trend_indicators.return_value = {patient_id: TrendIndicators(total=3, taken=3)}
        classify = AsyncMock(return_value=FALLBACK_REMEDY_ANALYSIS)
        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.service.classify_remedy", new=classify):
                await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        context = classify.await_args.args[1]
        assert context.trend_delta is None
        assert review_repo.insert_review.await_args.args[0]["severity"] == "MILD"


# ---------------------------------------------------------------------------
# L2-03 (ADH-12): prompt carries total / taken / rate
# ---------------------------------------------------------------------------


class TestPromptHasRateFigures:
    @pytest.mark.asyncio
    async def test_prompt_contains_total_taken_and_rate(self):
        # spec: L2-03
        cfg = _real_cfg()
        patient_id = uuid.uuid4()
        # 13 total, 8 taken, 0 skipped, 5 missed -> 61.5%. Numbers chosen so
        # they are distinct from every other count in the prompt.
        service, indicator_repo, _, _, _ = _make_service()
        indicator_repo.get_severity_indicators.return_value = [_severity_row(patient_id, total=13, taken=8)]
        analysis = RemedyAnalysis(remedy_class=RemedyClass.UNCLEAR, confidence="low")
        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.llm.get_llm") as get_llm:
                ainvoke = AsyncMock(return_value=analysis)
                get_llm.return_value.with_structured_output.return_value.ainvoke = ainvoke
                await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        messages = ainvoke.await_args.args[0]
        user_prompt = "\n".join(text for role, text in messages if role == "user")
        assert re.search(r"\b13\b", user_prompt), "total doses missing from prompt"
        assert re.search(r"\b8\b", user_prompt), "taken doses missing from prompt"
        assert re.search(r"61[.,]5|\b62\b", user_prompt), "adherence rate missing from prompt"


# ---------------------------------------------------------------------------
# L2-04 (ADH-13): reasoning_doctor gets the same prescribing-language filter
# ---------------------------------------------------------------------------


class TestReasoningDoctorFilter:
    @pytest.mark.asyncio
    async def test_dose_change_language_in_reasoning_doctor_is_scrubbed(self):
        # spec: L2-04
        # Mirrors the message_patient filter, which nulls the field.
        leaked = RemedyAnalysis(
            remedy_class=RemedyClass.SUSPECTED_SIDE_EFFECT,
            confidence="medium",
            reasoning_doctor="Bỏ lỡ 5/13 liều, nên tăng liều thuốc buổi sáng.",
            message_patient="Hãy trao đổi với bác sĩ ở lần tái khám nhé.",
        )
        context = RemedyContext(
            severity=Severity.MODERATE, skipped_count=0, missed_count=5, trend_delta=None,
            slot_breakdown=[], medication_breakdown=[], symptom_evidence=[],
        )
        with patch("src.modules.adherence_review.llm.get_llm") as get_llm:
            get_llm.return_value.with_structured_output.return_value.ainvoke = AsyncMock(return_value=leaked)
            result = await classify_remedy(uuid.uuid4(), context, _real_cfg())
        assert result.reasoning_doctor is None
        # Only the leaked field is scrubbed.
        assert result.remedy_class == RemedyClass.SUSPECTED_SIDE_EFFECT
        assert result.message_patient == "Hãy trao đổi với bác sĩ ở lần tái khám nhé."


# ---------------------------------------------------------------------------
# L2-05 (ADH-14): LLM failure -> deterministic alert message, honest action
# ---------------------------------------------------------------------------


class TestLlmFailureFallbacks:
    @pytest.mark.asyncio
    async def test_llm_failure_still_gives_the_alert_a_non_empty_message(self):
        # spec: L2-05
        cfg = _real_cfg()
        patient_id = uuid.uuid4()
        service, indicator_repo, _, alert_repo, _ = _make_service()
        # 2/10 = 20% -> SEVERE -> DOCTOR_ALERT on day 1.
        indicator_repo.get_severity_indicators.return_value = [_severity_row(patient_id, total=10, taken=2)]
        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.llm.get_llm", side_effect=RuntimeError("llm down")):
                await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        alert_repo.create_alert.assert_awaited_once()
        message = alert_repo.create_alert.await_args.kwargs["message"]
        assert isinstance(message, str) and message.strip()

    @pytest.mark.asyncio
    async def test_no_patient_notification_recorded_when_no_patient_message_was_sent(self):
        # spec: L2-05
        cfg = _real_cfg()
        patient_id = uuid.uuid4()
        service, indicator_repo, review_repo, _, notification_repo = _make_service()
        # 7/10 = 70% -> MILD day 1 -> ladder fires PATIENT_NOTIFICATION only.
        indicator_repo.get_severity_indicators.return_value = [_severity_row(patient_id, total=10, taken=7)]
        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.llm.get_llm", side_effect=RuntimeError("llm down")):
                await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        notification_repo.create_grouped_delivery.assert_not_awaited()
        fields = review_repo.insert_review.await_args.args[0]
        assert fields["action_taken"] == "NONE"


# ---------------------------------------------------------------------------
# L2-07 (ADH-16): bounded-concurrency classification
# ---------------------------------------------------------------------------


class TestBoundedConcurrency:
    @pytest.mark.asyncio
    async def test_classify_calls_run_concurrently_up_to_a_bound(self):
        # spec: L2-07
        cfg = _real_cfg()
        n, delay, bound = 12, 0.1, 5
        service, indicator_repo, _, _, _ = _make_service()
        indicator_repo.get_severity_indicators.return_value = [
            _severity_row(uuid.uuid4(), total=10, taken=2) for _ in range(n)
        ]
        in_flight = 0
        max_in_flight = 0

        async def slow_classify(patient_id, context, settings):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(delay)
            in_flight -= 1
            return FALLBACK_REMEDY_ANALYSIS

        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.service.classify_remedy", new=slow_classify):
                started = time.perf_counter()
                stats = await service.run_nightly_review(REVIEW_DATE)
                elapsed = time.perf_counter() - started
        finally:
            _stop(patchers)

        assert stats["llm_calls"] == n
        assert 2 <= max_in_flight <= bound
        # Sequential would be n*delay = 1.2s; ceil(12/5)=3 waves ~= 0.3s.
        assert elapsed < n * delay * 0.6


# ---------------------------------------------------------------------------
# L2-08 (ADH-17): symptom window in local dates
# ---------------------------------------------------------------------------


class TestSymptomWindowDates:
    @pytest.mark.asyncio
    async def test_symptom_evidence_window_is_local_review_date_minus_window_to_minus_one(self):
        # spec: L2-08
        cfg = _real_cfg()
        service, indicator_repo, _, _, _ = _make_service()
        indicator_repo.get_severity_indicators.return_value = [
            _severity_row(uuid.uuid4(), total=10, taken=2)
        ]
        patchers = _patched(cfg, classify_result=FALLBACK_REMEDY_ANALYSIS)
        try:
            await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        call = indicator_repo.get_symptom_evidence.await_args
        dates = [v for v in (*call.args, *call.kwargs.values()) if isinstance(v, date) and not isinstance(v, datetime)]
        assert dates == [
            REVIEW_DATE - timedelta(days=cfg.adherence_review_window_days),
            REVIEW_DATE - timedelta(days=1),
        ]


# ---------------------------------------------------------------------------
# L2-09 (ADH-18): only ACTIVE patients are reviewed
# ---------------------------------------------------------------------------


class TestInactivePatientsSkipped:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["INACTIVE", "SUSPENDED", "DELETED"])
    async def test_non_active_patient_is_skipped(self, status):
        # spec: L2-09
        cfg = _real_cfg()
        inactive, active = uuid.uuid4(), uuid.uuid4()
        service, indicator_repo, review_repo, _, _ = _make_service()
        indicator_repo.get_severity_indicators.return_value = [
            _severity_row(inactive, total=10, taken=2),
            _severity_row(active, total=10, taken=2),
        ]
        indicator_repo.get_patient_roster.return_value = {
            inactive: PatientRosterEntry(name="A", timezone="Asia/Ho_Chi_Minh", status=status),
            active: PatientRosterEntry(name="B", timezone="Asia/Ho_Chi_Minh", status="ACTIVE"),
        }
        classify = AsyncMock(return_value=FALLBACK_REMEDY_ANALYSIS)
        patchers = _patched(cfg)
        try:
            with patch("src.modules.adherence_review.service.classify_remedy", new=classify):
                await service.run_nightly_review(REVIEW_DATE)
        finally:
            _stop(patchers)

        reviewed = [c.args[0]["patient_id"] for c in review_repo.insert_review.await_args_list]
        assert reviewed == [active]
        assert [c.args[0] for c in classify.await_args_list] == [active]
