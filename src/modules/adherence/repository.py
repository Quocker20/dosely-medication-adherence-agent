import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Exists, and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from src.modules.adherence.models import (
    AdherenceLog,
    Alert,
    HealthSurvey,
    NotificationDelivery,
    NotificationDoseItem,
    SuspectedAdverseEvent,
    SymptomReport,
)
from src.modules.agents.models import ScheduledDose
from src.modules.auth.models import UserDevice
from src.modules.patients.models import PatientProfile
from src.modules.prescriptions.models import Prescription, PrescriptionItem

logger = logging.getLogger(__name__)

# Client clocks can drift by a few seconds to a couple minutes from the
# server's; the patient app also unlocks its own UI 15 minutes ahead of the
# scheduled time so the action is tappable the moment the reminder fires.
# 20 minutes here gives that a margin instead of rejecting a same-instant
# early action with a false "not due yet" 409.
_EARLY_ACTION_GRACE_MINUTES = 20


def _access_filter(actor_id: uuid.UUID, patient_id_col: ColumnElement):
    """Role-agnostic access predicate, duplicated per structure.md's
    vertical-slice isolation rather than imported — mirrors
    PrescriptionRepository._access_filter / ScheduledDoseRepository._access_filter:
    self-owned or doctor-prescribed are independent facts checked together."""

    def _has_prescribed_filter() -> Exists:
        return (
            select(Prescription.id)
            .where(
                Prescription.doctor_id == actor_id,
                Prescription.patient_id == patient_id_col,
            )
            .exists()
        )

    return or_(
        patient_id_col == actor_id,
        _has_prescribed_filter(),
    )


class AdherenceLogRepository:
    """Repository handling dose-action logging (AdherenceLog) and the
    ScheduledDose status transitions those actions drive."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get_patient_timezone_scoped(
        self, patient_id: uuid.UUID, actor_id: uuid.UUID
    ) -> str | None:
        """Fetch a patient's timezone, access-scoped the same way as the
        adherence queries themselves — never leak timezone to a caller who
        couldn't read adherence data anyway. None means not found OR no
        access (indistinguishable, blocks UUID probing). Mirrors
        ScheduledDoseRepository.get_patient_timezone_scoped."""
        stmt = select(PatientProfile.timezone).where(
            PatientProfile.user_id == patient_id,
            _access_filter(actor_id, PatientProfile.user_id),
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def apply_dose_action_cas(
        self,
        dose_id: uuid.UUID,
        patient_id: uuid.UUID,
        action: str,
        snooze_minutes: int | None = None,
    ) -> ScheduledDose | None:
        """Atomic compare-and-swap: only updates a row still PENDING, due
        within _EARLY_ACTION_GRACE_MINUTES, and owned by this patient — no
        read-then-write race window (mirrors
        PrescriptionRepository.approve_if_draft). Returns None if the dose
        doesn't exist, isn't this patient's, is not due yet, or is no longer
        PENDING; caller (service) disambiguates via get_dose_scoped.

        TAKEN/SKIPPED move the dose to a terminal state. SNOOZE stays PENDING
        and only shifts current_scheduled_at / bumps snooze_count — computed
        as a column-relative expression (current_scheduled_at + interval,
        snooze_count + 1) so no prior SELECT of the current value is needed.
        """
        if action == "TAKEN":
            values: dict[str, Any] = {"status": "TAKEN", "taken_at": func.now()}
        elif action == "SKIPPED":
            values = {"status": "SKIPPED"}
        elif action == "SNOOZE":
            values = {
                "current_scheduled_at": ScheduledDose.current_scheduled_at
                + timedelta(minutes=snooze_minutes or 0),
                "snooze_count": ScheduledDose.snooze_count + 1,
            }
        else:
            raise ValueError(f"Unsupported dose action: {action}")

        stmt = (
            update(ScheduledDose)
            .where(
                ScheduledDose.id == dose_id,
                ScheduledDose.patient_id == patient_id,
                ScheduledDose.status == "PENDING",
                # This is a clinical-boundary check, so it must stay in the
                # atomic UPDATE rather than relying on either client clocks
                # or a read-then-write service-layer comparison.
                ScheduledDose.current_scheduled_at
                <= func.now() + timedelta(minutes=_EARLY_ACTION_GRACE_MINUTES),
            )
            .values(**values)
            .returning(ScheduledDose)
        )
        result = await self._db.execute(stmt)
        dose = result.scalar_one_or_none()
        if action == "SNOOZE" and dose is not None and dose.notification_group_id is not None:
            # Both statements run inside AdherenceService's transaction. Other
            # transactions therefore observe either the intact old group or
            # the snoozed dose with the whole group dissolved, never a mixed
            # state that could deliver the snoozed dose early.
            await self._db.execute(
                update(ScheduledDose)
                .where(ScheduledDose.notification_group_id == dose.notification_group_id)
                .values(notification_group_id=None)
            )
        return dose

    async def apply_late_taken_cas(
        self, dose_id: uuid.UUID, patient_id: uuid.UUID, window: timedelta
    ) -> ScheduledDose | None:
        """B02/ADH-02: CAS a MISSED dose to TAKEN if its scheduled time is
        within `window` before now. None when not MISSED / out of window."""
        stmt = (
            update(ScheduledDose)
            .where(
                ScheduledDose.id == dose_id,
                ScheduledDose.patient_id == patient_id,
                ScheduledDose.status == "MISSED",
                ScheduledDose.current_scheduled_at >= func.now() - window,
            )
            .values(status="TAKEN", taken_at=func.now())
            .returning(ScheduledDose)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_dose_scoped(
        self, dose_id: uuid.UUID, patient_id: uuid.UUID
    ) -> ScheduledDose | None:
        """Fetch a dose scoped to its owning patient — used only to
        disambiguate why apply_dose_action_cas matched no row (not
        found/not owned vs. already actioned)."""
        stmt = select(ScheduledDose).where(
            ScheduledDose.id == dose_id, ScheduledDose.patient_id == patient_id
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_doses_scoped(
        self, dose_ids: list[uuid.UUID], patient_id: uuid.UUID
    ) -> list[ScheduledDose]:
        """Fetch multiple doses scoped to their owning patient."""
        if not dose_ids:
            return []
        stmt = select(ScheduledDose).where(
            ScheduledDose.id.in_(dose_ids), ScheduledDose.patient_id == patient_id
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def get_next_dose_and_min_gap(
        self, dose: ScheduledDose, patient_id: uuid.UUID
    ) -> tuple[ScheduledDose | None, int | None]:
        """Fetch the next pending dose for the same prescription item and the item's minimum_interval_minutes."""
        stmt = (
            select(ScheduledDose, PrescriptionItem.minimum_interval_minutes)
            .join(PrescriptionItem, ScheduledDose.prescription_item_id == PrescriptionItem.id)
            .where(
                ScheduledDose.prescription_item_id == dose.prescription_item_id,
                ScheduledDose.patient_id == patient_id,
                ScheduledDose.status == "PENDING",
                ScheduledDose.id != dose.id,
                ScheduledDose.current_scheduled_at > dose.current_scheduled_at,
            )
            .order_by(ScheduledDose.current_scheduled_at.asc())
            .limit(1)
        )
        result = await self._db.execute(stmt)
        row = result.first()
        if row:
            return row[0], row[1]
        return None, None

    async def batch_apply_dose_actions_cas(
        self,
        dose_ids: list[uuid.UUID],
        patient_id: uuid.UUID,
        action: str,
        snooze_minutes: int | None = None,
    ) -> list[ScheduledDose]:
        """Atomic batch CAS update for multiple doses: updates all rows matching
        dose_ids that are still PENDING and owned by this patient.
        Returns the list of updated ScheduledDose rows."""
        if not dose_ids:
            return []

        if action == "TAKEN":
            values: dict[str, Any] = {"status": "TAKEN", "taken_at": func.now()}
        elif action == "SKIPPED":
            values = {"status": "SKIPPED"}
        elif action == "SNOOZE":
            values = {
                "current_scheduled_at": ScheduledDose.current_scheduled_at
                + timedelta(minutes=snooze_minutes or 0),
                "snooze_count": ScheduledDose.snooze_count + 1,
            }
        else:
            raise ValueError(f"Unsupported dose action: {action}")

        stmt = (
            update(ScheduledDose)
            .where(
                ScheduledDose.id.in_(dose_ids),
                ScheduledDose.patient_id == patient_id,
                ScheduledDose.status == "PENDING",
            )
            .values(**values)
            .returning(ScheduledDose)
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def insert_log(
        self,
        patient_id: uuid.UUID,
        action: str,
        action_source: str,
        payload: dict[str, Any],
        idempotency_key: str,
        scheduled_dose_id: uuid.UUID | None = None,
    ) -> AdherenceLog:
        """Append-only insert. A duplicate idempotency_key raises
        IntegrityError (uq on the column) — caller catches it and treats the
        request as an idempotent replay."""
        log = AdherenceLog(
            scheduled_dose_id=scheduled_dose_id,
            patient_id=patient_id,
            action=action,
            action_source=action_source,
            payload=payload,
            idempotency_key=idempotency_key,
        )
        self._db.add(log)
        await self._db.flush()
        return log

    async def insert_batch_logs(
        self,
        patient_id: uuid.UUID,
        action: str,
        action_source: str,
        payload: dict[str, Any],
        idempotency_key: str,
        scheduled_dose_ids: list[uuid.UUID],
    ) -> list[AdherenceLog]:
        """Insert adherence logs for multiple doses under a single batch request.
        Suffixes the idempotency_key per dose (e.g. key:dose_id) to respect
        unique constraint while guaranteeing idempotency."""
        logs: list[AdherenceLog] = []
        for dose_id in scheduled_dose_ids:
            key = f"{idempotency_key}:{dose_id}"
            log = AdherenceLog(
                scheduled_dose_id=dose_id,
                patient_id=patient_id,
                action=action,
                action_source=action_source,
                payload=payload,
                idempotency_key=key,
            )
            self._db.add(log)
            logs.append(log)
        await self._db.flush()
        return logs

    async def get_log_by_idempotency_key(self, idempotency_key: str) -> AdherenceLog | None:
        stmt = select(AdherenceLog).where(AdherenceLog.idempotency_key == idempotency_key)
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_batch_logs_by_idempotency_key(
        self, idempotency_key: str
    ) -> list[AdherenceLog]:
        """Fetch all adherence logs matching idempotency_key prefix."""
        escaped_key = (
            idempotency_key.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        prefix = f"{escaped_key}:%"
        stmt = (
            select(AdherenceLog)
            .where(
                or_(
                    AdherenceLog.idempotency_key == idempotency_key,
                    AdherenceLog.idempotency_key.like(prefix, escape="\\"),
                )
            )
            .order_by(AdherenceLog.created_at.asc())
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def get_dose_status_counts(
        self,
        patient_id: uuid.UUID,
        actor_id: uuid.UUID,
        range_start: datetime,
        range_end: datetime,
        overdue_minutes: int,
    ) -> tuple[int, int, int, int]:
        """Single aggregate query (one round trip, FILTER-based conditional
        counts) returning (total, taken, skipped, missed) doses scheduled in
        [range_start, range_end) — avoids running four separate COUNT
        queries. Rides idx_scheduled_doses_patient_time (patient_id,
        current_scheduled_at).

        Only *due* doses count. A dose still PENDING within `overdue_minutes`
        of its scheduled time has had no chance to be actioned yet, so
        including it would deflate the rate for a patient who has done
        nothing wrong — the denominator must be doses that resolved or should
        have, not every dose on the calendar. `overdue_minutes` is the
        caller's settings.missed_dose_overdue_minutes, the same threshold
        MissedDoseScanService uses to flip PENDING -> MISSED, so the two
        agree on what "overdue" means.

        An overdue-but-still-PENDING dose is counted as missed rather than
        left in a fourth bucket: the scan is up to
        missed_dose_scan_interval_minutes behind, and without this the four
        returned figures would not sum to `total` and the client's summary
        card would show unexplained arithmetic. It also makes the result
        immune to racing the scan — under either snapshot the row lands in
        `missed`.

        The cutoff is evaluated SQL-side: Postgres now() is transaction start
        time, so the WHERE clause and every FILTER below see one instant with
        no skew between numerator and denominator.
        """
        overdue_cutoff = func.now() - timedelta(minutes=overdue_minutes)
        is_due = or_(
            ScheduledDose.status != "PENDING",
            ScheduledDose.current_scheduled_at <= overdue_cutoff,
        )
        stmt = select(
            func.count(ScheduledDose.id),
            func.count(ScheduledDose.id).filter(ScheduledDose.status == "TAKEN"),
            func.count(ScheduledDose.id).filter(ScheduledDose.status == "SKIPPED"),
            # No cutoff repeated here: the WHERE below already dropped every
            # not-yet-due row, so any PENDING one reaching this FILTER is
            # overdue by definition.
            func.count(ScheduledDose.id).filter(
                or_(
                    ScheduledDose.status == "MISSED",
                    ScheduledDose.status == "PENDING",
                )
            ),
        ).where(
            ScheduledDose.patient_id == patient_id,
            ScheduledDose.current_scheduled_at >= range_start,
            ScheduledDose.current_scheduled_at < range_end,
            is_due,
            _access_filter(actor_id, ScheduledDose.patient_id),
        )
        result = await self._db.execute(stmt)
        row = result.one()
        return row[0], row[1], row[2], row[3]

    async def list_by_patient(
        self,
        patient_id: uuid.UUID,
        actor_id: uuid.UUID,
        range_start: datetime,
        range_end: datetime,
        page: int = 1,
        size: int = 10,
    ) -> tuple[list[AdherenceLog], int]:
        """Fetch paginated adherence logs for a patient, newest first.

        Count is a separate query rather than count().over() — the window
        function forces the planner to materialize the full filtered result
        before LIMIT can apply, which is a full scan on every page request.
        Rides idx_adherence_logs_patient_performed (patient_id, performed_at DESC).
        """
        filters = [
            AdherenceLog.patient_id == patient_id,
            AdherenceLog.performed_at >= range_start,
            AdherenceLog.performed_at < range_end,
            _access_filter(actor_id, AdherenceLog.patient_id),
        ]

        count_stmt = select(func.count(AdherenceLog.id)).where(*filters)
        total_count = (await self._db.execute(count_stmt)).scalar_one()

        if total_count == 0:
            return [], 0

        offset = (page - 1) * size
        stmt = (
            select(AdherenceLog)
            .where(*filters)
            .order_by(AdherenceLog.performed_at.desc())
            .offset(offset)
            .limit(size)
        )
        result = await self._db.execute(stmt)
        items = list(result.scalars().all())
        return items, total_count


class HealthSurveyRepository:
    """Repository handling HealthSurvey and SymptomReport database operations."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def create_survey(
        self,
        patient_id: uuid.UUID,
        survey_date,
        answers_json: dict[str, Any],
    ) -> HealthSurvey:
        """Persist a submitted health survey header.

        submitted_at is set Python-side (not func.now()) — a value assigned
        via a raw SQL expression on an add()+flush() insert is written to the
        row correctly but never read back onto the in-memory ORM attribute
        (unlike a Core update().returning(), which does), so a later
        model_validate() access raises MissingGreenlet trying to lazily
        reload it outside the async context.
        """
        survey = HealthSurvey(
            patient_id=patient_id,
            survey_date=survey_date,
            status="SUBMITTED",
            answers_json=answers_json,
            submitted_at=datetime.now(UTC),
        )
        self._db.add(survey)
        await self._db.flush()
        return survey

    async def bulk_create_symptom_reports(
        self,
        patient_id: uuid.UUID,
        survey_id: uuid.UUID,
        symptoms: list[dict[str, Any]],
    ) -> list[SymptomReport]:
        """Insert multiple symptom entries in one flush (single round trip,
        not a per-symptom loop) — mirrors PrescriptionRepository.bulk_create_items."""
        if not symptoms:
            return []
        rows = [
            SymptomReport(
                patient_id=patient_id,
                survey_id=survey_id,
                symptom_code=s["symptom_code"],
                severity=s["severity"],
                description=s.get("description"),
                source="HEALTH_SURVEY",
            )
            for s in symptoms
        ]
        self._db.add_all(rows)
        await self._db.flush()
        return rows

    async def get_by_patient_date(
        self, patient_id: uuid.UUID, survey_date
    ) -> HealthSurvey | None:
        """Look up the existing row after a uq_health_surveys_patient_date
        IntegrityError, so the service can turn a double-submit into a 409
        naming the conflicting survey rather than a bare 500."""
        stmt = select(HealthSurvey).where(
            HealthSurvey.patient_id == patient_id,
            HealthSurvey.survey_date == survey_date,
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    def _symptom_count_subquery(survey_id_col: ColumnElement):
        return (
            select(func.count(SymptomReport.id))
            .where(SymptomReport.survey_id == survey_id_col)
            .correlate_except(SymptomReport)
            .scalar_subquery()
        )

    @staticmethod
    def _max_severity_subquery(survey_id_col: ColumnElement):
        """Highest-severity symptom on the survey (SEVERE > MODERATE > MILD),
        as a correlated scalar subquery rather than a join+group so it can't
        multiply survey rows."""
        severity_rank = case(
            (SymptomReport.severity == "SEVERE", 3),
            (SymptomReport.severity == "MODERATE", 2),
            (SymptomReport.severity == "MILD", 1),
            else_=0,
        )
        return (
            select(SymptomReport.severity)
            .where(SymptomReport.survey_id == survey_id_col)
            .order_by(severity_rank.desc())
            .limit(1)
            .correlate_except(SymptomReport)
            .scalar_subquery()
        )

    async def list_surveys_platform(
        self,
        from_date,
        to_date,
        doctor_id: uuid.UUID | None = None,
        patient_id: uuid.UUID | None = None,
        severity: str | None = None,
        page: int = 1,
        size: int = 10,
    ) -> tuple[list[tuple[Any, ...]], int]:
        """DOCTOR/ADMIN platform-wide survey list. doctor_id=None means
        unscoped (ADMIN); otherwise restricted to patients this doctor has
        written at least one prescription for, mirroring
        DashboardRepository.list_dashboard_patients.

        Returns (patient_id, patient_name, survey_date, id, status,
        submitted_at, symptom_count, max_severity) rows — same shape
        list_surveys_for_patient returns, so the service maps both with one
        function. Rides idx_health_surveys_date_id for the range+order and
        idx_symptom_reports_severity_survey when severity is filtered.
        """
        filters = [
            HealthSurvey.survey_date >= from_date,
            HealthSurvey.survey_date <= to_date,
        ]
        if doctor_id is not None:
            filters.append(
                select(Prescription.id)
                .where(
                    Prescription.doctor_id == doctor_id,
                    Prescription.patient_id == HealthSurvey.patient_id,
                )
                .exists()
            )
        if patient_id is not None:
            filters.append(HealthSurvey.patient_id == patient_id)
        if severity is not None:
            filters.append(
                select(SymptomReport.id)
                .where(
                    SymptomReport.survey_id == HealthSurvey.id,
                    SymptomReport.severity == severity,
                )
                .exists()
            )

        count_stmt = select(func.count(HealthSurvey.id)).where(*filters)
        total_count = (await self._db.execute(count_stmt)).scalar_one()

        if total_count == 0:
            return [], 0

        symptom_count = self._symptom_count_subquery(HealthSurvey.id)
        max_severity = self._max_severity_subquery(HealthSurvey.id)

        offset = (page - 1) * size
        stmt = (
            select(
                HealthSurvey.patient_id,
                PatientProfile.name,
                HealthSurvey.survey_date,
                HealthSurvey.id,
                HealthSurvey.status,
                HealthSurvey.submitted_at,
                symptom_count,
                max_severity,
            )
            .join(PatientProfile, HealthSurvey.patient_id == PatientProfile.user_id)
            .where(*filters)
            .order_by(HealthSurvey.survey_date.desc(), HealthSurvey.id.desc())
            .offset(offset)
            .limit(size)
        )
        result = await self._db.execute(stmt)
        return list(result.all()), total_count

    async def list_surveys_for_patient(
        self,
        patient_id: uuid.UUID,
        actor_id: uuid.UUID,
        from_date,
        to_date,
        page: int = 1,
        size: int = 10,
    ) -> tuple[list[tuple[Any, ...]], int]:
        """PATIENT/DOCTOR/CAREGIVER per-patient survey list, access-scoped
        the same way as adherence data (self / doctor-prescribed /
        active-caregiver). Out-of-scope returns an empty page, mirroring
        AdherenceLogRepository.list_by_patient. Rides
        idx_health_surveys_patient_date."""
        filters = [
            HealthSurvey.patient_id == patient_id,
            HealthSurvey.survey_date >= from_date,
            HealthSurvey.survey_date <= to_date,
            _access_filter(actor_id, HealthSurvey.patient_id),
        ]

        count_stmt = select(func.count(HealthSurvey.id)).where(*filters)
        total_count = (await self._db.execute(count_stmt)).scalar_one()

        if total_count == 0:
            return [], 0

        symptom_count = self._symptom_count_subquery(HealthSurvey.id)
        max_severity = self._max_severity_subquery(HealthSurvey.id)

        offset = (page - 1) * size
        stmt = (
            select(
                HealthSurvey.patient_id,
                PatientProfile.name,
                HealthSurvey.survey_date,
                HealthSurvey.id,
                HealthSurvey.status,
                HealthSurvey.submitted_at,
                symptom_count,
                max_severity,
            )
            .join(PatientProfile, HealthSurvey.patient_id == PatientProfile.user_id)
            .where(*filters)
            .order_by(HealthSurvey.survey_date.desc(), HealthSurvey.id.desc())
            .offset(offset)
            .limit(size)
        )
        result = await self._db.execute(stmt)
        return list(result.all()), total_count

    async def get_survey_detail_scoped(
        self, survey_id: uuid.UUID, actor_id: uuid.UUID
    ) -> HealthSurvey | None:
        """Fetch one survey with its symptom_reports eager-loaded (avoids
        the lazy="raise" trap), scoped the same way as the list endpoints.
        None means not found OR no access — caller turns both into 404."""
        stmt = (
            select(HealthSurvey)
            .options(selectinload(HealthSurvey.symptom_reports))
            .where(
                HealthSurvey.id == survey_id,
                _access_filter(actor_id, HealthSurvey.patient_id),
            )
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()


class AlertRepository:
    """Repository handling Alert (safety escalation) database operations."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def create_alert(
        self,
        patient_id: uuid.UUID,
        triggered_by_type: str,
        alert_type: str,
        severity: str,
        triggered_by_id: uuid.UUID | None = None,
        message: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Alert:
        """Insert a new OPEN alert. A duplicate idempotency_key raises
        IntegrityError (uq_alerts_idempotency_key) — caller catches it and
        treats the request as an idempotent replay."""
        alert = Alert(
            patient_id=patient_id,
            triggered_by_type=triggered_by_type,
            triggered_by_id=triggered_by_id,
            alert_type=alert_type,
            severity=severity,
            status="OPEN",
            message=message,
            alert_metadata=metadata or {},
            idempotency_key=idempotency_key,
        )
        self._db.add(alert)
        await self._db.flush()
        return alert

    async def list_recent_for_patient(
        self, patient_id: uuid.UUID, since: datetime, limit: int
    ) -> list[Alert]:
        """Newest-first alerts raised for a patient since `since` (SOS soft
        limit, SEC-09)."""
        stmt = (
            select(Alert)
            .where(Alert.patient_id == patient_id, Alert.created_at >= since)
            .order_by(Alert.created_at.desc())
            .limit(limit)
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def get_by_idempotency_key(self, idempotency_key: str) -> Alert | None:
        stmt = select(Alert).where(Alert.idempotency_key == idempotency_key)
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_id(self, alert_id: uuid.UUID) -> Alert | None:
        """Fetch an alert by ID, unscoped — GET /alerts is DOCTOR/ADMIN-only
        platform-wide (no per-patient ownership restriction in the contract),
        so acknowledge/resolve need no access predicate beyond RBAC."""
        stmt = select(Alert).where(Alert.id == alert_id)
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def acknowledge_if_open(
        self, alert_id: uuid.UUID, doctor_id: uuid.UUID
    ) -> Alert | None:
        """Atomic OPEN -> ACKNOWLEDGED compare-and-swap, assigns the
        acknowledging doctor. Returns None if not found or no longer OPEN
        (already acknowledged/resolved by someone else) — caller
        disambiguates via get_by_id."""
        stmt = (
            update(Alert)
            .where(Alert.id == alert_id, Alert.status == "OPEN")
            .values(status="ACKNOWLEDGED", assigned_doctor_id=doctor_id)
            .returning(Alert)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def resolve_if_active(
        self, alert_id: uuid.UUID, doctor_id: uuid.UUID
    ) -> Alert | None:
        """Atomic OPEN/ACKNOWLEDGED -> RESOLVED compare-and-swap. Resolving
        directly from OPEN (skipping acknowledge) is allowed — the contract
        does not mandate the intermediate step. assigned_doctor_id keeps
        whoever already acknowledged it (COALESCE) rather than being
        overwritten by whoever resolves it."""
        stmt = (
            update(Alert)
            .where(Alert.id == alert_id, Alert.status.in_(("OPEN", "ACKNOWLEDGED")))
            .values(
                status="RESOLVED",
                assigned_doctor_id=func.coalesce(Alert.assigned_doctor_id, doctor_id),
            )
            .returning(Alert)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_alerts(
        self,
        status: str | None = None,
        patient_id: uuid.UUID | None = None,
        page: int = 1,
        size: int = 10,
    ) -> tuple[list[Alert], int]:
        """Fetch paginated alerts, newest first, for the DOCTOR/ADMIN
        dashboard. Rides idx_alerts_status_created / idx_alerts_patient_created
        depending on which filter is supplied.

        Count is a separate query rather than count().over() — the window
        function forces the planner to materialize the full filtered result
        before LIMIT can apply, which is a full scan on every page request.
        """
        filters = []
        if status:
            filters.append(Alert.status == status)
        if patient_id is not None:
            filters.append(Alert.patient_id == patient_id)

        count_stmt = select(func.count(Alert.id))
        if filters:
            count_stmt = count_stmt.where(*filters)
        total_count = (await self._db.execute(count_stmt)).scalar_one()

        if total_count == 0:
            return [], 0

        base_stmt = select(Alert)
        if filters:
            base_stmt = base_stmt.where(*filters)

        offset = (page - 1) * size
        stmt = base_stmt.order_by(Alert.created_at.desc()).offset(offset).limit(size)
        result = await self._db.execute(stmt)
        items = list(result.scalars().all())
        return items, total_count


class NotificationRepository:
    """Repository handling notification deliveries and dose junction items."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def create_grouped_delivery(
        self,
        recipient_user_id: uuid.UUID,
        channel: str,
        template_code: str,
        scheduled_at: datetime,
        title: str,
        body: str,
        scheduled_dose_ids: list[uuid.UUID],
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[NotificationDelivery, bool]:
        """Create a consolidated notification delivery linked to multiple scheduled doses.

        INSERT ... ON CONFLICT (idempotency_key) DO NOTHING (audit O-03): when two
        scans overlap, the loser must not raise IntegrityError -- Postgres would
        abort the whole transaction and roll back every other group in the batch.
        Returns (delivery, created); created is False when another scan already
        inserted the row, in which case the existing delivery is returned and no
        dose items are added.
        """
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = (
            pg_insert(NotificationDelivery)
            .values(
                id=uuid.uuid4(),
                recipient_user_id=recipient_user_id,
                channel=channel,
                template_code=template_code,
                title=title,
                body=body,
                delivery_metadata=metadata or {},
                scheduled_at=scheduled_at,
                idempotency_key=idempotency_key,
                status="QUEUED",
            )
            .on_conflict_do_nothing(index_elements=[NotificationDelivery.idempotency_key])
            .returning(NotificationDelivery.id)
        )
        inserted_id = (await self._db.execute(stmt)).scalar_one_or_none()
        if inserted_id is None:
            existing = await self.get_delivery_by_idempotency_key(idempotency_key) if idempotency_key else None
            if existing is None:  # pragma: no cover - row vanished between conflict and read
                raise RuntimeError("notification delivery conflict without a visible existing row")
            return existing, False

        for dose_id in scheduled_dose_ids:
            self._db.add(NotificationDoseItem(notification_delivery_id=inserted_id, scheduled_dose_id=dose_id))
        await self._db.flush()
        delivery = await self.get_delivery_by_id(inserted_id)
        if delivery is None:  # pragma: no cover - just inserted in this transaction
            raise RuntimeError("inserted notification delivery not found")
        return delivery, True

    async def get_delivery_by_id(
        self, delivery_id: uuid.UUID
    ) -> NotificationDelivery | None:
        stmt = select(NotificationDelivery).where(NotificationDelivery.id == delivery_id)
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_delivery_by_idempotency_key(
        self, idempotency_key: str
    ) -> NotificationDelivery | None:
        stmt = select(NotificationDelivery).where(
            NotificationDelivery.idempotency_key == idempotency_key
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_deliveries_by_idempotency_keys(
        self, idempotency_keys: list[str]
    ) -> dict[str, NotificationDelivery]:
        """Batched form of get_delivery_by_idempotency_key: one IN query (audit P-02)."""
        if not idempotency_keys:
            return {}
        stmt = select(NotificationDelivery).where(NotificationDelivery.idempotency_key.in_(idempotency_keys))
        result = await self._db.execute(stmt)
        return {d.idempotency_key: d for d in result.scalars().all() if d.idempotency_key}

    @staticmethod
    def _delivery_activity_at() -> Any:
        """Latest of created_at / claimed_at / requeued_at: when this delivery last
        showed signs of life. The two stamps live in the metadata JSONB so no
        migration is needed (notification_deliveries has no updated_at)."""
        from sqlalchemy import TIMESTAMP, cast

        meta = NotificationDelivery.delivery_metadata
        created = NotificationDelivery.created_at
        return func.greatest(
            created,
            func.coalesce(cast(meta["claimed_at"].astext, TIMESTAMP(timezone=True)), created),
            func.coalesce(cast(meta["requeued_at"].astext, TIMESTAMP(timezone=True)), created),
        )

    @staticmethod
    def _requeue_count() -> Any:
        """Requeues so far (metadata JSONB, 0 when absent)."""
        from sqlalchemy import Integer, cast

        return func.coalesce(cast(NotificationDelivery.delivery_metadata["requeue_count"].astext, Integer), 0)

    async def list_stale_delivery_ids(
        self,
        now: datetime,
        *,
        queued_after: timedelta,
        stale_after: timedelta,
        lookback: timedelta,
    ) -> list[tuple[uuid.UUID, int]]:
        """Deliveries due for another Celery enqueue (audit O-01) as (id, requeue_count).

        QUEUED idle for queued_after * 2**requeue_count (the post-commit enqueue
        was lost; capped exponential backoff so a stuck queue is not flooded), or
        SENDING/RETRYING idle for stale_after (the worker died mid-send).
        Sending is guarded by an atomic claim, so a spurious re-enqueue is harmless.
        The caller decides, from requeue_count, whether the retry budget is spent.
        """
        from sqlalchemy import TIMESTAMP, literal

        activity = self._delivery_activity_at()
        count = self._requeue_count()
        idle_seconds = func.extract("epoch", literal(now, TIMESTAMP(timezone=True)) - activity)
        stmt = (
            select(NotificationDelivery.id, count)
            .where(
                NotificationDelivery.created_at >= now - lookback,
                or_(
                    and_(
                        NotificationDelivery.status == "QUEUED",
                        idle_seconds >= queued_after.total_seconds() * func.power(2, count),
                    ),
                    and_(
                        NotificationDelivery.status.in_(("SENDING", "RETRYING")),
                        idle_seconds >= stale_after.total_seconds(),
                    ),
                ),
            )
            .order_by(NotificationDelivery.created_at)
        )
        return [(row[0], int(row[1])) for row in (await self._db.execute(stmt)).all()]

    async def mark_requeued(self, delivery_ids: list[uuid.UUID], now: datetime) -> None:
        """Stamp requeued_at and bump requeue_count so the next scan backs off."""
        if not delivery_ids:
            return
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB

        stmt = (
            update(NotificationDelivery)
            .where(NotificationDelivery.id.in_(delivery_ids))
            .values(
                delivery_metadata=func.coalesce(NotificationDelivery.delivery_metadata, cast({}, JSONB)).op("||")(
                    func.jsonb_build_object("requeued_at", now.isoformat(), "requeue_count", self._requeue_count() + 1)
                )
            )
        )
        await self._db.execute(stmt)

    async def mark_requeue_exhausted(self, delivery_ids: list[uuid.UUID], now: datetime, reason: str) -> None:
        """FAIL deliveries whose requeue budget is spent (only if still unsent)."""
        if not delivery_ids:
            return
        from sqlalchemy import cast
        from sqlalchemy.dialects.postgresql import JSONB

        stmt = (
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id.in_(delivery_ids),
                NotificationDelivery.status.in_(("QUEUED", "SENDING", "RETRYING")),
            )
            .values(
                status="FAILED",
                delivery_metadata=func.coalesce(NotificationDelivery.delivery_metadata, cast({}, JSONB)).op("||")(
                    func.jsonb_build_object("failure_reason", reason, "failed_at", now.isoformat())
                ),
            )
        )
        await self._db.execute(stmt)

    async def claim_delivery(
        self, delivery_id: uuid.UUID, now: datetime, *, stale_sending_before: datetime
    ) -> NotificationDelivery | None:
        """Atomically move a delivery to SENDING; only the caller that gets a row may send (audit O-02).

        Claimable: QUEUED, RETRYING, or SENDING whose claim is older than
        stale_sending_before (the previous worker died or hit its time limit).
        notification_deliveries has no updated_at, so the claim time is stamped
        in the metadata JSONB. attempt_no counts claims.
        """
        from sqlalchemy import TIMESTAMP, cast
        from sqlalchemy.dialects.postgresql import JSONB

        meta = NotificationDelivery.delivery_metadata
        claimed_at = func.coalesce(
            cast(meta["claimed_at"].astext, TIMESTAMP(timezone=True)), NotificationDelivery.created_at
        )
        stmt = (
            update(NotificationDelivery)
            .where(
                NotificationDelivery.id == delivery_id,
                or_(
                    NotificationDelivery.status.in_(("QUEUED", "RETRYING")),
                    and_(NotificationDelivery.status == "SENDING", claimed_at <= stale_sending_before),
                ),
            )
            .values(
                status="SENDING",
                attempt_no=NotificationDelivery.attempt_no + 1,
                delivery_metadata=func.coalesce(meta, cast({}, JSONB)).op("||")(
                    cast({"claimed_at": now.isoformat()}, JSONB)
                ),
            )
            .returning(NotificationDelivery)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        return (await self._db.execute(stmt)).scalar_one_or_none()

    async def get_active_fcm_tokens(self, user_id: uuid.UUID) -> list[str]:
        stmt = select(UserDevice.fcm_token).where(
            UserDevice.user_id == user_id,
            UserDevice.is_active.is_(True),
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def count_reminder_doses(self, delivery_id: uuid.UUID, scheduled_at: datetime) -> tuple[int, int]:
        """Return (linked, still_due) for one grouped dose reminder.

        Read at send time, because a reminder can go stale between the scan
        that queued it and the worker that delivers it:
          * rescheduled  -> delete_future_pending removes the dose and the
            junction row cascades away, so it stops being linked at all;
          * snoozed      -> the row survives but current_scheduled_at moved;
          * taken/missed -> the row survives but is no longer PENDING.
        All three are caught by comparing against the time the delivery was
        queued for.
        """
        stmt = (
            select(
                func.count(),
                func.count().filter(
                    ScheduledDose.status == "PENDING",
                    ScheduledDose.current_scheduled_at == scheduled_at,
                ),
            )
            .select_from(NotificationDoseItem)
            .join(ScheduledDose, ScheduledDose.id == NotificationDoseItem.scheduled_dose_id)
            .where(NotificationDoseItem.notification_delivery_id == delivery_id)
        )
        row = (await self._db.execute(stmt)).one()
        return int(row[0]), int(row[1])

    async def update_delivery_status(self, delivery_id: uuid.UUID, status: str) -> None:
        stmt = (
            update(NotificationDelivery)
            .where(NotificationDelivery.id == delivery_id)
            .values(
                status=status,
                sent_at=func.now() if status in ("SENT", "DELIVERED") else None,
            )
        )
        await self._db.execute(stmt)

    async def create_caregiver_delivery(
        self,
        caregiver_link_id: uuid.UUID,
        template_code: str,
        title: str,
        body: str,
        scheduled_at: datetime | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> NotificationDelivery:
        """Create a notification delivery targeted at a caregiver via Telegram."""
        now = datetime.now(UTC)
        delivery = NotificationDelivery(
            recipient_user_id=None,
            caregiver_link_id=caregiver_link_id,
            channel="TELEGRAM",
            template_code=template_code,
            title=title,
            body=body,
            delivery_metadata=metadata or {},
            scheduled_at=scheduled_at or now,
            idempotency_key=idempotency_key,
            status="QUEUED",
        )
        self._db.add(delivery)
        await self._db.flush()
        return delivery

    async def update_delivery_result(
        self,
        delivery_id: uuid.UUID,
        status: str,
        provider_message_id: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """Update status, provider_message_id, error in metadata, and sent_at."""
        values: dict[str, Any] = {"status": status}
        if status in ("SENT", "DELIVERED"):
            values["sent_at"] = func.now()
        if provider_message_id is not None:
            values["provider_message_id"] = provider_message_id
        if error_message is not None:
            from sqlalchemy import cast
            from sqlalchemy.dialects.postgresql import JSONB
            values["delivery_metadata"] = func.coalesce(
                NotificationDelivery.delivery_metadata, cast({}, JSONB)
            ).op("||")(cast({"error": error_message}, JSONB))

        stmt = (
            update(NotificationDelivery)
            .where(NotificationDelivery.id == delivery_id)
            .values(**values)
        )
        await self._db.execute(stmt)

    async def deactivate_fcm_tokens(self, tokens: list[str]) -> None:
        """Deactivate expired or unregistered FCM tokens to prevent accumulation."""
        if not tokens:
            return
        stmt = (
            update(UserDevice)
            .where(UserDevice.fcm_token.in_(tokens))
            .values(is_active=False, updated_at=datetime.now(UTC))
        )
        await self._db.execute(stmt)



class SuspectedAdverseEventRepository:
    """Repository for SuspectedAdverseEvent rows (daily-summary bookkeeping)."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def list_pending_daily_summary(self, since: datetime) -> list[SuspectedAdverseEvent]:
        """LOW/MODERATE events still NEW and not yet rolled into a daily
        summary, reported at or after `since`, ordered by patient then time."""
        stmt = (
            select(SuspectedAdverseEvent)
            .where(
                SuspectedAdverseEvent.daily_notified_at.is_(None),
                SuspectedAdverseEvent.review_status == "NEW",
                SuspectedAdverseEvent.risk_level.in_(["LOW", "MODERATE"]),
                SuspectedAdverseEvent.reported_at >= since,
            )
            .order_by(SuspectedAdverseEvent.patient_id, SuspectedAdverseEvent.reported_at)
        )
        return list((await self._db.execute(stmt)).scalars().all())

    async def mark_summarized(self, event_ids: list[uuid.UUID], notified_at: datetime, alert_id: uuid.UUID) -> None:
        await self._db.execute(
            update(SuspectedAdverseEvent)
            .where(SuspectedAdverseEvent.id.in_(event_ids))
            .values(daily_notified_at=notified_at, alert_id=alert_id)
        )
