import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.common.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from src.common.pagination import page_count
from src.common.schemas import PageResponse
from src.core.cache import build_cache_key, cached_model, invalidate_prefix
from src.core.config import get_settings
from src.core.redis import publish_dashboard_event
from src.modules.adherence.models import Alert
from src.modules.adherence.repository import (
    AdherenceLogRepository,
    AlertRepository,
    HealthSurveyRepository,
)
from src.modules.adherence.schemas import (
    AdherenceLogDetailResponse,
    AdherenceSummaryResponse,
    AlertDetailResponse,
    BatchRecordDoseActionRequest,
    BatchRecordDoseActionResponse,
    HealthSurveyDetailResponse,
    HealthSurveyFullDetailResponse,
    HealthSurveyListItemResponse,
    RecordDoseActionRequest,
    ResolveAlertRequest,
    SubmitHealthSurveyRequest,
    SymptomReportDetailResponse,
    TriggerSosRequest,
)
from src.modules.admin.repository import AuditLogRepository
from src.modules.agents.repository import AgentRunRepository, ScheduledDoseRepository
from src.modules.agents.scheduling_service import SchedulingService
from src.modules.agents.schemas import ReportRoutineDeviationRequest
from src.modules.patients.repository import PatientRepository

logger = logging.getLogger(__name__)

_DEFAULT_SNOOZE_MINUTES = 15
_MAX_SNOOZE_COUNT = 3
_DEFAULT_MIN_GAP_MINUTES = 240
_SEVERE_SYMPTOM_ALERT_TYPE = "RED_ALERT"
_SEVERE_SYMPTOM_ALERT_SEVERITY = "HIGH"
_MAX_RANGE_DAYS = 366


def _validate_date_range(from_date: date, to_date: date) -> None:
    """ADH-06: reject inverted ranges and ranges over 366 days (inclusive)."""
    if to_date < from_date:
        raise ValidationException(message="'to' must not be before 'from'")
    if (to_date - from_date).days + 1 > _MAX_RANGE_DAYS:
        raise ValidationException(message=f"Date range must not exceed {_MAX_RANGE_DAYS} days")


def _page_from_survey_rows(
    rows, total_count: int, page: int, size: int
) -> PageResponse[HealthSurveyListItemResponse]:
    """Shared row->response mapping for list_surveys / list_patient_surveys —
    both repository methods return the same
    (patient_id, patient_name, survey_date, id, status, submitted_at,
    symptom_count, max_severity) row shape."""
    total_pages = page_count(total_count, size)
    last = page >= total_pages if total_pages > 0 else True
    content = [
        HealthSurveyListItemResponse(
            id=row[3],
            patient_id=row[0],
            patient_name=row[1],
            survey_date=row[2],
            status=row[4],
            submitted_at=row[5],
            symptom_count=row[6],
            max_severity=row[7],
        )
        for row in rows
    ]
    return PageResponse(
        content=content, page_no=page, page_size=size,
        total_elements=total_count, total_pages=total_pages, last=last,
    )


class AdherenceLogService:
    """Service handling dose-action logging (TAKEN/SNOOZE/SKIPPED) and
    adherence reporting. Idempotency-Key is required on record_dose_action —
    a retried/duplicate-delivered request must not double-log or re-flip
    dose state."""

    def __init__(
        self,
        db: AsyncSession,
        adherence_log_repository: AdherenceLogRepository,
    ) -> None:
        self._db = db
        self._repo = adherence_log_repository

    @staticmethod
    def _resolve_snooze_minutes(payload: dict) -> int:
        raw = payload.get("snooze_duration_minutes")
        if raw is None:
            return _DEFAULT_SNOOZE_MINUTES
        try:
            minutes = int(raw)
        except (TypeError, ValueError):
            raise ValidationException(message="snooze_duration_minutes must be an integer")
        if minutes <= 0:
            raise ValidationException(message="snooze_duration_minutes must be positive")
        return minutes

    async def record_dose_action(
        self,
        scheduled_dose_id: uuid.UUID,
        request: RecordDoseActionRequest,
        actor_payload: dict,
        idempotency_key: str | None,
    ) -> AdherenceLogDetailResponse:
        """PATIENT only, scoped to the dose's own patient.

        The idempotency-key lookup MUST happen before the CAS, not after: by
        the time a retry arrives, the first successful call has already
        flipped the dose out of PENDING, so a post-CAS "duplicate key ->
        IntegrityError" check would never be reached — the CAS itself
        returns None first (dose no longer PENDING) and a retry would
        incorrectly surface as 409 Conflict instead of replaying the
        original result. Checking first means a genuine replay short-circuits
        before touching the dose at all.

        1. CAS-update the ScheduledDose row (PENDING -> TAKEN/SKIPPED, or
           PENDING -> PENDING with a shifted time for SNOOZE) — single
           statement, no read-then-write race window.
        2. Insert the AdherenceLog row in the same transaction.
        The IntegrityError catch below remains as a race-safety net: two
        concurrent requests carrying the same brand-new key can both pass
        the pre-check before either commits — the loser's insert collides on
        the unique idempotency_key and its transaction (CAS included) rolls
        back, then it re-reads and returns the winner's row.
        """
        actor_id = uuid.UUID(actor_payload["sub"])
        if not idempotency_key or not idempotency_key.strip():
            raise ValidationException(message="Idempotency-Key header is required")

        existing_log = await self._repo.get_log_by_idempotency_key(idempotency_key)
        if existing_log is not None:
            return AdherenceLogDetailResponse.model_validate(existing_log)
        if self._db.in_transaction():
            # Autobegin trap (CLAUDE.md): the SELECT above autobegins an
            # implicit transaction; commit() closes it (nothing was written)
            # so the explicit begin() below doesn't raise "A transaction is
            # already begun on this Session".
            await self._db.commit()

        if request.action == "SNOOZE":
            snooze_minutes = self._resolve_snooze_minutes(request.payload)
            # Guardrail 1: Validate max snooze count
            existing_dose = await self._repo.get_dose_scoped(scheduled_dose_id, actor_id)
            if existing_dose is None:
                raise NotFoundException(message="Scheduled dose not found")
            if existing_dose.status != "PENDING":
                raise ConflictException(message="Scheduled dose is no longer pending")
            if existing_dose.snooze_count >= _MAX_SNOOZE_COUNT:
                raise ConflictException(
                    message=f"Đã đạt giới hạn hoãn tối đa ({_MAX_SNOOZE_COUNT} lần)"
                )
            # Guardrail 2: Validate minimum dose gap with next dose
            next_dose, min_gap = await self._repo.get_next_dose_and_min_gap(existing_dose, actor_id)
            if next_dose is not None:
                required_gap = min_gap or _DEFAULT_MIN_GAP_MINUTES
                new_scheduled_at = existing_dose.current_scheduled_at + timedelta(minutes=snooze_minutes)
                gap_minutes = (next_dose.current_scheduled_at - new_scheduled_at).total_seconds() / 60.0
                if gap_minutes < required_gap:
                    raise ConflictException(
                        message=(
                            f"Không thể hoãn: khoảng cách tới liều tiếp theo ({int(gap_minutes)} phút) "
                            f"nhỏ hơn khoảng cách tối thiểu cho phép ({required_gap} phút)"
                        )
                    )
            if self._db.in_transaction():
                await self._db.commit()
        else:
            snooze_minutes = None

        try:
            async with self._db.begin():
                dose = await self._repo.apply_dose_action_cas(
                    scheduled_dose_id, actor_id, request.action, snooze_minutes
                )
                log_payload = request.payload
                if dose is None and request.action == "TAKEN":
                    # B02/ADH-02: a MISSED dose can still be logged TAKEN inside
                    # the late window; flagged in the log payload (no schema change).
                    dose = await self._repo.apply_late_taken_cas(
                        scheduled_dose_id,
                        actor_id,
                        timedelta(hours=get_settings().late_taken_window_hours),
                    )
                    if dose is not None:
                        log_payload = {**request.payload, "taken_late": True}
                if dose is None:
                    existing_dose = await self._repo.get_dose_scoped(
                        scheduled_dose_id, actor_id
                    )
                    if existing_dose is None:
                        raise NotFoundException(message="Scheduled dose not found")
                    if (
                        existing_dose.status == "PENDING"
                        and existing_dose.current_scheduled_at > datetime.now(UTC)
                    ):
                        raise ConflictException(message="Scheduled dose is not due yet")
                    raise ConflictException(message="Scheduled dose is no longer pending")

                log = await self._repo.insert_log(
                    patient_id=actor_id,
                    action=request.action,
                    action_source=request.action_source,
                    payload=log_payload,
                    idempotency_key=idempotency_key,
                    scheduled_dose_id=dose.id,
                )
        except IntegrityError:
            existing_log = await self._repo.get_log_by_idempotency_key(idempotency_key)
            if existing_log is not None:
                # Idempotent replay: the dashboard already saw this action on
                # the first attempt, so re-publishing would double it there.
                return AdherenceLogDetailResponse.model_validate(existing_log)
            raise

        response = AdherenceLogDetailResponse.model_validate(log)
        # After the commit, never inside it — a frame announcing a row that
        # then rolled back would leave the portal showing intake that never
        # happened. publish_dashboard_event is fail-open, so a Redis outage
        # costs the portal its liveness and not the clinical write.
        await publish_dashboard_event("adherence.updated", response.model_dump(mode="json"))
        # This dose action can move a roster row's adherence_rate/last_survey
        # figures, and this patient's own adherence-summary cache — neither
        # must still show pre-action numbers for the rest of their TTL.
        await invalidate_prefix("dash:patients")
        await invalidate_prefix("adh:summary")
        return response

    async def batch_record_dose_action(
        self,
        request: BatchRecordDoseActionRequest,
        actor_payload: dict,
        idempotency_key: str | None,
    ) -> BatchRecordDoseActionResponse:
        """PATIENT only, scoped to the patient's own doses.
        Executes a synchronized dose action (TAKEN/SNOOZE/SKIPPED) across multiple doses.
        Idempotency-Key header is required."""
        actor_id = uuid.UUID(actor_payload["sub"])
        if not idempotency_key or not idempotency_key.strip():
            raise ValidationException(message="Idempotency-Key header is required")

        existing_logs = await self._repo.get_batch_logs_by_idempotency_key(idempotency_key)
        if existing_logs:
            log_responses = [AdherenceLogDetailResponse.model_validate(log) for log in existing_logs]
            dose_ids = [log.scheduled_dose_id for log in existing_logs if log.scheduled_dose_id]
            return BatchRecordDoseActionResponse(
                patient_id=actor_id,
                action=existing_logs[0].action,
                updated_dose_count=len(dose_ids),
                updated_dose_ids=dose_ids,
                logs=log_responses,
            )

        if self._db.in_transaction():
            await self._db.commit()

        if request.action == "SNOOZE":
            snooze_minutes = self._resolve_snooze_minutes(request.payload)
            target_doses = await self._repo.get_doses_scoped(request.dose_ids, actor_id)
            if not target_doses:
                raise NotFoundException(message="Scheduled doses not found")
            for d in target_doses:
                if d.status != "PENDING":
                    raise ConflictException(message="Một số liều thuốc không còn ở trạng thái chờ uống")
                if d.snooze_count >= _MAX_SNOOZE_COUNT:
                    raise ConflictException(
                        message=f"Liều thuốc đã đạt giới hạn hoãn tối đa ({_MAX_SNOOZE_COUNT} lần)"
                    )
                next_d, min_gap = await self._repo.get_next_dose_and_min_gap(d, actor_id)
                if next_d is not None:
                    required_gap = min_gap or _DEFAULT_MIN_GAP_MINUTES
                    new_at = d.current_scheduled_at + timedelta(minutes=snooze_minutes)
                    gap_mins = (next_d.current_scheduled_at - new_at).total_seconds() / 60.0
                    if gap_mins < required_gap:
                        raise ConflictException(
                            message=(
                                f"Không thể hoãn: khoảng cách tới liều tiếp theo ({int(gap_mins)} phút) "
                                f"nhỏ hơn khoảng cách tối thiểu cho phép ({required_gap} phút)"
                            )
                        )
            if self._db.in_transaction():
                await self._db.commit()
        else:
            snooze_minutes = None

        try:
            async with self._db.begin():
                updated_doses = await self._repo.batch_apply_dose_actions_cas(
                    request.dose_ids, actor_id, request.action, snooze_minutes
                )
                if not updated_doses:
                    existing_doses = await self._repo.get_doses_scoped(
                        request.dose_ids, actor_id
                    )
                    if not existing_doses:
                        raise NotFoundException(message="Scheduled doses not found")
                    raise ConflictException(message="None of the scheduled doses are pending")

                updated_dose_ids = [d.id for d in updated_doses]
                logs = await self._repo.insert_batch_logs(
                    patient_id=actor_id,
                    action=request.action,
                    action_source=request.action_source,
                    payload=request.payload,
                    idempotency_key=idempotency_key,
                    scheduled_dose_ids=updated_dose_ids,
                )
        except IntegrityError:
            existing_logs = await self._repo.get_batch_logs_by_idempotency_key(idempotency_key)
            if existing_logs:
                log_responses = [AdherenceLogDetailResponse.model_validate(log) for log in existing_logs]
                dose_ids = [log.scheduled_dose_id for log in existing_logs if log.scheduled_dose_id]
                return BatchRecordDoseActionResponse(
                    patient_id=actor_id,
                    action=existing_logs[0].action,
                    updated_dose_count=len(dose_ids),
                    updated_dose_ids=dose_ids,
                    logs=log_responses,
                )
            raise

        log_responses = [AdherenceLogDetailResponse.model_validate(log) for log in logs]
        response = BatchRecordDoseActionResponse(
            patient_id=actor_id,
            action=request.action,
            updated_dose_count=len(updated_doses),
            updated_dose_ids=[d.id for d in updated_doses],
            logs=log_responses,
        )

        for l_resp in log_responses:
            await publish_dashboard_event("adherence.updated", l_resp.model_dump(mode="json"))
        # Once per batch, not per dose — same cache namespaces as record_dose_action.
        await invalidate_prefix("dash:patients")
        await invalidate_prefix("adh:summary")

        return response

    async def get_adherence_summary(
        self,
        patient_id: uuid.UUID,
        actor_payload: dict,
        from_date: date,
        to_date: date,
    ) -> AdherenceSummaryResponse:
        """PATIENT/DOCTOR/CAREGIVER, role-agnostic access. No access -> a
        zero-filled summary (list-style filtering, matches
        SchedulingService.get_schedule), not a 404 — avoids leaking which
        patient UUIDs exist. from/to are local calendar dates in the
        patient's own timezone, converted to a single UTC range so the
        aggregate query only reads current_scheduled_at once.

        adherence_rate is taken/total over *due* doses only — a dose still
        PENDING inside its grace window is excluded from both sides (see
        AdherenceLogRepository.get_dose_status_counts). Counting the whole
        calendar range instead would drag a patient's rate down through the
        day for doses they have not yet had the chance to take, and recover
        it at midnight.

        Cached per-actor (build_cache_key), including the zero-filled
        out-of-scope result — it's a deterministic function of this caller's
        own scope, so replaying it to the same caller for the TTL window is
        safe. TTL depends on whether `to_date` has already closed: a range
        ending before today is immutable (adherence_logs is append-only), a
        range touching today can still change within the day."""
        _validate_date_range(from_date, to_date)
        settings = get_settings()
        actor_id = uuid.UUID(actor_payload["sub"])
        patient_timezone = await self._repo.get_patient_timezone_scoped(patient_id, actor_id)
        # ADH-07: "today" is the patient's local date, not the server's (UTC).
        local_today = datetime.now(ZoneInfo(patient_timezone or "UTC")).date()
        ttl = (
            settings.cache_ttl_adherence_historical_seconds
            if to_date < local_today
            else settings.cache_ttl_adherence_current_seconds
        )
        cache_key = build_cache_key(
            "adh:summary",
            actor=actor_payload,
            params={
                "patient_id": str(patient_id),
                "from": from_date.isoformat(),
                "to": to_date.isoformat(),
            },
        )

        async def _load() -> AdherenceSummaryResponse:
            if patient_timezone is None:
                return AdherenceSummaryResponse(
                    patient_id=patient_id,
                    from_date=from_date,
                    to_date=to_date,
                    adherence_rate=0.0,
                    total_doses=0,
                    taken_doses=0,
                    skipped_doses=0,
                    missed_doses=0,
                )

            tz = ZoneInfo(patient_timezone)
            range_start = datetime.combine(from_date, time.min, tzinfo=tz).astimezone(
                UTC
            )
            range_end = datetime.combine(
                to_date + timedelta(days=1), time.min, tzinfo=tz
            ).astimezone(UTC)

            total, taken, skipped, missed = await self._repo.get_dose_status_counts(
                patient_id,
                actor_id,
                range_start,
                range_end,
                settings.missed_dose_overdue_minutes,
            )
            rate = round((taken / total) * 100.0, 2) if total > 0 else 0.0

            return AdherenceSummaryResponse(
                patient_id=patient_id,
                from_date=from_date,
                to_date=to_date,
                adherence_rate=rate,
                total_doses=total,
                taken_doses=taken,
                skipped_doses=skipped,
                missed_doses=missed,
            )

        return await cached_model(cache_key, ttl, AdherenceSummaryResponse, _load)

    async def list_adherence_logs(
        self,
        patient_id: uuid.UUID,
        actor_payload: dict,
        from_date: date,
        to_date: date,
        page: int = 1,
        size: int = 10,
    ) -> PageResponse[AdherenceLogDetailResponse]:
        """PATIENT/DOCTOR/CAREGIVER, same access + date-range handling as
        get_adherence_summary. No access -> empty page."""
        _validate_date_range(from_date, to_date)
        actor_id = uuid.UUID(actor_payload["sub"])

        patient_timezone = await self._repo.get_patient_timezone_scoped(patient_id, actor_id)
        if patient_timezone is None:
            return PageResponse(
                content=[], page_no=page, page_size=size, total_elements=0,
                total_pages=0, last=True,
            )

        tz = ZoneInfo(patient_timezone)
        range_start = datetime.combine(from_date, time.min, tzinfo=tz).astimezone(UTC)
        range_end = datetime.combine(
            to_date + timedelta(days=1), time.min, tzinfo=tz
        ).astimezone(UTC)

        rows, total_count = await self._repo.list_by_patient(
            patient_id, actor_id, range_start, range_end, page=page, size=size
        )

        total_pages = page_count(total_count, size)
        last = page >= total_pages if total_pages > 0 else True
        content = [AdherenceLogDetailResponse.model_validate(r) for r in rows]

        return PageResponse(
            content=content, page_no=page, page_size=size,
            total_elements=total_count, total_pages=total_pages, last=last,
        )


class HealthSurveyService:
    """Service handling daily health survey submission. A SEVERE symptom in
    the submission auto-raises a safety Alert (triggered_by_type=
    SEVERE_SYMPTOM) in the same transaction as the survey/symptom rows —
    confirmed product behavior, not inferred from the contract doc alone."""

    def __init__(
        self,
        db: AsyncSession,
        health_survey_repository: HealthSurveyRepository,
        alert_repository: AlertRepository,
        patient_repository: PatientRepository | None = None,
    ) -> None:
        self._db = db
        self._survey_repo = health_survey_repository
        self._alert_repo = alert_repository
        self._patient_repo = patient_repository or PatientRepository(db)

    async def submit_health_survey(
        self,
        patient_id: uuid.UUID,
        request: SubmitHealthSurveyRequest,
        actor_payload: dict,
    ) -> HealthSurveyDetailResponse:
        """PATIENT only, scoped to their own patient_id."""
        actor_id = uuid.UUID(actor_payload["sub"])
        if actor_id != patient_id:
            raise ForbiddenException(message="Cannot submit a survey for another patient")

        patient_row = await self._patient_repo.get_patient_with_user(patient_id)
        if patient_row is None:
            raise NotFoundException(message="Patient not found")
        if self._db.in_transaction():
            # Autobegin trap (CLAUDE.md): the SELECT above autobegins an
            # implicit transaction; commit() closes it (nothing was written)
            # so the explicit begin() below doesn't raise "A transaction is
            # already begun on this Session".
            await self._db.commit()

        severe_codes = [s.symptom_code for s in request.symptoms if s.severity == "SEVERE"]

        severe_alert = None
        try:
            async with self._db.begin():
                survey = await self._survey_repo.create_survey(
                    patient_id, request.survey_date, request.answers_json
                )
                symptom_dicts = [s.model_dump() for s in request.symptoms]
                await self._survey_repo.bulk_create_symptom_reports(
                    patient_id, survey.id, symptom_dicts
                )
                if severe_codes:
                    severe_alert = await self._alert_repo.create_alert(
                        patient_id=patient_id,
                        triggered_by_type="SEVERE_SYMPTOM",
                        triggered_by_id=survey.id,
                        alert_type=_SEVERE_SYMPTOM_ALERT_TYPE,
                        severity=_SEVERE_SYMPTOM_ALERT_SEVERITY,
                        message=f"Severe symptom(s) reported: {', '.join(severe_codes)}",
                    )
        except IntegrityError as exc:
            # uq_health_surveys_patient_date (migration 0018): a second
            # submission for the same patient_id + survey_date is a real
            # conflict, not a retry to replay silently — the answers/symptoms
            # in the two requests can differ, so swallowing it would drop data.
            existing = await self._survey_repo.get_by_patient_date(
                patient_id, request.survey_date
            )
            if existing is not None:
                raise ConflictException(
                    message=f"Health survey for {request.survey_date} already submitted"
                ) from exc
            raise

        if request.routine_deviations:
            # Own service instance, own transactions (report_routine_deviations
            # opens its own async with self._db.begin() blocks — it cannot
            # share the survey's already-committed transaction above). Same
            # "one shared backend service for both channels" path as the
            # dedicated POST .../routine-overrides endpoint.
            scheduling_service = SchedulingService(
                self._db, AgentRunRepository(self._db), ScheduledDoseRepository(self._db), self._patient_repo
            )
            try:
                # One batched call, not one per deviation: only a single agent
                # run may be in flight per patient, so looping here made every
                # survey carrying two deviations fail on the second.
                await scheduling_service.report_routine_deviations(
                    patient_id,
                    [
                        ReportRoutineDeviationRequest(
                            override_date=request.survey_date,
                            anchor=deviation.anchor,
                            overridden_time=deviation.overridden_time,
                            source="SURVEY",
                            reason=deviation.reason,
                        )
                        for deviation in request.routine_deviations
                    ],
                    actor_payload,
                )
            except (ValidationException, ConflictException):
                # survey_date not in valid horizon (e.g. a late-submitted backdated
                # survey), contradictory anchors, or a reschedule already in flight —
                # fail-open on the overrides only. The survey itself already
                # committed successfully above and must not be rolled back for this.
                logger.warning(
                    "Routine deviations for patient %s skipped for survey_date %s",
                    patient_id,
                    request.survey_date,
                )
        if severe_alert is not None:
            patient_row = await self._patient_repo.get_patient_with_user(patient_id)
            p_name = patient_row[0].name if patient_row is not None else "Người bệnh"
            await _dispatch_caregiver_alert_notification(
                db=self._db,
                patient_id=patient_id,
                alert_id=severe_alert.id,
                template_code="CG_ALERT_RED",
                title=f"Cảnh báo: {p_name}",
                body=f"Bác {p_name} vừa có triệu chứng nghiêm trọng ({', '.join(severe_codes)}). Bác sĩ đã được thông báo.",
            )

        return HealthSurveyDetailResponse.model_validate(survey)

    async def list_surveys(
        self,
        actor_payload: dict,
        from_date: date,
        to_date: date,
        patient_id: uuid.UUID | None = None,
        severity: str | None = None,
        page: int = 1,
        size: int = 10,
    ) -> PageResponse[HealthSurveyListItemResponse]:
        """GET /health-surveys — DOCTOR/ADMIN platform-wide. DOCTOR is scoped
        to patients they've written at least one prescription for (mirrors
        DashboardService._scope_doctor_id); ADMIN is unscoped."""
        doctor_id = (
            None if actor_payload.get("role") == "ADMIN" else uuid.UUID(actor_payload["sub"])
        )
        rows, total_count = await self._survey_repo.list_surveys_platform(
            from_date=from_date,
            to_date=to_date,
            doctor_id=doctor_id,
            patient_id=patient_id,
            severity=severity,
            page=page,
            size=size,
        )
        return _page_from_survey_rows(rows, total_count, page, size)

    async def list_patient_surveys(
        self,
        patient_id: uuid.UUID,
        actor_payload: dict,
        from_date: date,
        to_date: date,
        page: int = 1,
        size: int = 10,
    ) -> PageResponse[HealthSurveyListItemResponse]:
        """GET /patients/{patient_id}/health-surveys — PATIENT/DOCTOR/CAREGIVER,
        same access derivation as adherence data. Out-of-scope returns an
        empty page, not 404 (avoids leaking which patient UUIDs exist)."""
        actor_id = uuid.UUID(actor_payload["sub"])
        rows, total_count = await self._survey_repo.list_surveys_for_patient(
            patient_id=patient_id,
            actor_id=actor_id,
            from_date=from_date,
            to_date=to_date,
            page=page,
            size=size,
        )
        return _page_from_survey_rows(rows, total_count, page, size)

    async def get_survey_detail(
        self, survey_id: uuid.UUID, actor_payload: dict
    ) -> HealthSurveyFullDetailResponse:
        """GET /health-surveys/{survey_id} — PATIENT/DOCTOR/CAREGIVER, same
        access derivation as the list endpoints. Not found and out-of-scope
        both surface as 404 so the endpoint can't be used to probe UUIDs."""
        actor_id = uuid.UUID(actor_payload["sub"])
        survey = await self._survey_repo.get_survey_detail_scoped(survey_id, actor_id)
        if survey is None:
            raise NotFoundException(message="Health survey not found")

        patient_row = await self._patient_repo.get_patient_with_user(survey.patient_id)
        patient_name = patient_row[0].name if patient_row is not None else ""

        return HealthSurveyFullDetailResponse(
            id=survey.id,
            patient_id=survey.patient_id,
            patient_name=patient_name,
            survey_date=survey.survey_date,
            status=survey.status,
            submitted_at=survey.submitted_at,
            answers_json=survey.answers_json,
            symptoms=[
                SymptomReportDetailResponse.model_validate(s) for s in survey.symptom_reports
            ],
        )


# SEC-09: soft per-patient SOS limit (see AlertService.trigger_sos).
SOS_SOFT_LIMIT_PER_MINUTE = 5
SOS_SOFT_LIMIT_WINDOW_SECONDS = 60


class AlertService:
    """Service handling SOS triggers and doctor-side alert acknowledge/resolve/list."""

    def __init__(
        self,
        db: AsyncSession,
        alert_repository: AlertRepository,
        audit_repository: AuditLogRepository,
        patient_repository: PatientRepository | None = None,
    ) -> None:
        self._db = db
        self._alert_repo = alert_repository
        self._audit_repo = audit_repository
        self._patient_repo = patient_repository or PatientRepository(db)

    async def trigger_sos(
        self,
        patient_id: uuid.UUID,
        request: TriggerSosRequest,
        actor_payload: dict,
        idempotency_key: str | None,
    ) -> AlertDetailResponse:
        """PATIENT only, scoped to their own patient_id. Idempotency-Key is
        required — a retried/duplicate-delivered SOS tap must not page a
        doctor twice."""
        actor_id = uuid.UUID(actor_payload["sub"])
        if actor_id != patient_id:
            raise ForbiddenException(message="Cannot trigger SOS for another patient")
        if not idempotency_key or not idempotency_key.strip():
            raise ValidationException(message="Idempotency-Key header is required")

        patient_row = await self._patient_repo.get_patient_with_user(patient_id)
        if patient_row is None:
            raise NotFoundException(message="Patient not found")
        if self._db.in_transaction():
            await self._db.commit()

        # Idempotent replay first: a retried tap must return its own alert even
        # when the patient is currently over the soft limit.
        replay = await self._alert_repo.get_by_idempotency_key(idempotency_key)
        if replay is not None:
            if self._db.in_transaction():
                await self._db.commit()
            return await self._with_patient_name(replay)

        # SEC-09 soft limit: past SOS_SOFT_LIMIT_PER_MINUTE alerts in the last
        # minute, hand back the most recent live alert instead of creating
        # another. Deliberately NOT an error and NOT rate_limit_by_user (which
        # raises 429): a genuine SOS must never be refused, and the doctor is
        # already looking at an open alert for this patient. Applies to
        # agent-raised alerts too (same endpoint).
        recent = await self._alert_repo.list_recent_for_patient(
            patient_id,
            since=datetime.now(UTC) - timedelta(seconds=SOS_SOFT_LIMIT_WINDOW_SECONDS),
            limit=SOS_SOFT_LIMIT_PER_MINUTE,
        )
        if self._db.in_transaction():
            await self._db.commit()
        if len(recent) >= SOS_SOFT_LIMIT_PER_MINUTE:
            live = [a for a in recent if a.status in ("OPEN", "ACKNOWLEDGED")]
            logger.warning(
                "SOS soft limit hit for patient %s; returning existing alert", patient_id
            )
            return await self._with_patient_name((live or recent)[0])

        try:
            async with self._db.begin():
                alert = await self._alert_repo.create_alert(
                    patient_id=patient_id,
                    triggered_by_type=request.triggered_by_type,
                    alert_type="RED_ALERT",
                    severity=request.severity,
                    message=request.message,
                    metadata=request.metadata,
                    idempotency_key=idempotency_key,
                )
        except IntegrityError:
            existing = await self._alert_repo.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                # Idempotent replay: the alert already reached the dashboard on
                # the first attempt, so re-publishing would double it there.
                return await self._with_patient_name(existing)
            raise

        response = await self._with_patient_name(alert)
        # After the commit, never inside it. A frame announcing a row that then
        # rolled back would leave the portal showing an alert nobody can open,
        # and publish failures must not turn a persisted safety alert into a
        # 500 the caller would retry (publish_dashboard_event is fail-open).
        await publish_dashboard_event("alert.opened", response.model_dump(mode="json"))
        # A new alert changes open_alerts_count on the roster/detail cache.
        await invalidate_prefix("dash:patients")

        # Notify active caregivers of safety alert
        p_name = response.patient_name or "Người bệnh"
        await _dispatch_caregiver_alert_notification(
            db=self._db,
            patient_id=patient_id,
            alert_id=alert.id,
            template_code="CG_ALERT_RED",
            title=f"Cảnh báo: {p_name}",
            body=f"Bác {p_name} vừa có cảnh báo cần chú ý ({request.message}). Bác sĩ đã được thông báo.",
        )
        return response

    async def acknowledge_alert(
        self,
        alert_id: uuid.UUID,
        actor_payload: dict,
        ip_address: str | None = None,
    ) -> AlertDetailResponse:
        """DOCTOR only. OPEN -> ACKNOWLEDGED, assigns the acknowledging doctor."""
        doctor_id = uuid.UUID(actor_payload["sub"])

        async with self._db.begin():
            alert = await self._alert_repo.acknowledge_if_open(alert_id, doctor_id)
            if alert is None:
                await self._raise_not_found_or_conflict(alert_id)
            await self._audit_repo.create_audit_log(
                action="ACKNOWLEDGE_ALERT",
                entity_type="ALERT",
                actor_user_id=doctor_id,
                entity_id=alert_id,
                new_values={"status": "ACKNOWLEDGED"},
                ip_address=ip_address,
            )

        response = await self._with_patient_name(alert)
        await publish_dashboard_event("alert.updated", response.model_dump(mode="json"))
        # ACKNOWLEDGED still counts toward open_alerts_count (see schema
        # notes), but the alert list itself changed under recent_alerts.
        await invalidate_prefix("dash:patients")
        return response

    async def resolve_alert(
        self,
        alert_id: uuid.UUID,
        request: ResolveAlertRequest,
        actor_payload: dict,
        ip_address: str | None = None,
    ) -> AlertDetailResponse:
        """DOCTOR only. OPEN/ACKNOWLEDGED -> RESOLVED. resolution_note has no
        dedicated column on alerts — persisted via AuditLog.new_values, same
        pattern as PrescriptionService.cancel_prescription's cancel_reason."""
        doctor_id = uuid.UUID(actor_payload["sub"])

        async with self._db.begin():
            alert = await self._alert_repo.resolve_if_active(alert_id, doctor_id)
            if alert is None:
                await self._raise_not_found_or_conflict(alert_id, already="resolved")
            await self._audit_repo.create_audit_log(
                action="RESOLVE_ALERT",
                entity_type="ALERT",
                actor_user_id=doctor_id,
                entity_id=alert_id,
                new_values={
                    "status": "RESOLVED",
                    "resolution_note": request.resolution_note,
                },
                ip_address=ip_address,
            )

        response = await self._with_patient_name(alert)
        await publish_dashboard_event("alert.updated", response.model_dump(mode="json"))
        # RESOLVED drops out of open_alerts_count — must not linger cached.
        await invalidate_prefix("dash:patients")

        p_name = response.patient_name or "Người bệnh"
        await _dispatch_caregiver_alert_notification(
            db=self._db,
            patient_id=alert.patient_id,
            alert_id=alert.id,
            template_code="CG_ALERT_RESOLVED",
            title=f"Cảnh báo đã xử lý: {p_name}",
            body=f"Cảnh báo của bác {p_name} đã được bác sĩ xử lý.",
        )
        return response

    async def _with_patient_name(self, alert: Alert) -> AlertDetailResponse:
        """Single-alert path (trigger/acknowledge/resolve) — one extra query,
        never a loop. Mirrors the get_patient_with_user + fallback-"" idiom
        HealthSurveyService uses above; list_alerts uses the batched sibling
        instead since it handles a whole page at once."""
        response = AlertDetailResponse.model_validate(alert)
        patient_row = await self._patient_repo.get_patient_with_user(alert.patient_id)
        response.patient_name = patient_row[0].name if patient_row is not None else None
        return response

    async def _raise_not_found_or_conflict(
        self, alert_id: uuid.UUID, already: str | None = None
    ) -> None:
        """Disambiguate why a conditional state-transition UPDATE matched no
        row: either the alert doesn't exist (404) or it exists but is
        already past the state this action requires (409)."""
        existing = await self._alert_repo.get_by_id(alert_id)
        if existing is None:
            raise NotFoundException(message="Alert not found")
        raise ConflictException(
            message=f"Alert is already {already or existing.status.lower()}"
        )

    async def list_alerts(
        self,
        status: str | None = None,
        patient_id: uuid.UUID | None = None,
        page: int = 1,
        size: int = 10,
    ) -> PageResponse[AlertDetailResponse]:
        """DOCTOR/ADMIN only, platform-wide (no per-patient ownership scoping
        in the contract for this endpoint)."""
        rows, total_count = await self._alert_repo.list_alerts(
            status=status, patient_id=patient_id, page=page, size=size
        )

        total_pages = page_count(total_count, size)
        last = page >= total_pages if total_pages > 0 else True
        # Batched, not one lookup per row — a page of alerts can span up to
        # `size` distinct patients and this endpoint is platform-wide.
        names = await self._patient_repo.get_names_by_ids([a.patient_id for a in rows])
        content = []
        for a in rows:
            item = AlertDetailResponse.model_validate(a)
            item.patient_name = names.get(a.patient_id)
            content.append(item)

        return PageResponse(
            content=content, page_no=page, page_size=size,
            total_elements=total_count, total_pages=total_pages, last=last,
        )


async def _dispatch_caregiver_alert_notification(
    db: AsyncSession,
    patient_id: uuid.UUID,
    alert_id: uuid.UUID,
    template_code: str,
    title: str,
    body: str,
) -> None:
    try:
        from src.modules.adherence.repository import NotificationRepository
        from src.modules.agents.tasks import send_notification_task
        from src.modules.caregivers.repository import CaregiverRepository

        cg_repo = CaregiverRepository(db)
        links = await cg_repo.list_deliverable_for_patient(patient_id)
        if not links:
            return

        if db.in_transaction():
            await db.commit()

        delivery_ids = []
        async with db.begin():
            notif_repo = NotificationRepository(db)
            for link in links:
                deliv = await notif_repo.create_caregiver_delivery(
                    caregiver_link_id=link.id,
                    template_code=template_code,
                    title=title,
                    body=body,
                    metadata={"alert_id": str(alert_id)},
                    idempotency_key=f"cg_{template_code.lower()}:{alert_id}:{link.id}",
                )
                delivery_ids.append(deliv.id)

        for d_id in delivery_ids:
            send_notification_task.delay(str(d_id))
    except Exception as exc:
        logger.warning("Failed to dispatch caregiver alert notification (%s): %s", template_code, exc)

