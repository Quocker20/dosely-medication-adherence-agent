import uuid
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class AdherenceReviewDetailResponse(BaseModel):
    """One nightly graded-adherence review row.

    Exposed to the same PATIENT/DOCTOR/CAREGIVER audience as
    HealthSurveyFullDetailResponse. llm_reasoning is doctor-facing content:
    the query service returns it as null to the PATIENT role (ADH-15, B08);
    the field stays in the schema so the contract is unchanged. Internal-only linkage (alert_id,
    notification_delivery_id, model_version, prompt_version) is not exposed;
    those are audit fields, not part of the patient/doctor-facing contract.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    patient_id: uuid.UUID
    review_date: date
    window_start: date
    window_end: date
    severity: str
    days_in_severity: int
    remedy_class: str | None = None
    action_taken: str
    # Frozen severity-side numbers this review's severity was computed from
    # (see AdherenceIndicatorRepository / AdherenceReviewService) -- contains
    # no PII, same population of fields as SeverityIndicators.
    indicators: dict[str, Any]
    llm_reasoning: str | None = None
    llm_confidence: str | None = None
    created_at: datetime
