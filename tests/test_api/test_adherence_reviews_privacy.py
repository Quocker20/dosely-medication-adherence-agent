"""L2-06 (ADH-15, B08): llm_reasoning is doctor-facing and must be hidden
from the PATIENT role on the GET review endpoints; DOCTOR is unchanged."""
import uuid
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from src.core.database import AsyncSessionLocal, engine
from src.core.security import hash_password
from src.modules.adherence_review.models import AdherenceReview
from src.modules.auth.models import User
from src.modules.auth.repository import AuthRepository
from src.modules.patients.models import PatientProfile
from src.modules.patients.repository import PatientRepository
from src.modules.prescriptions.models import Prescription

DOCTOR_PHONE = "+84900910001"
PATIENT_PHONE = "+84900910010"
PIN = "123456"
REASONING = "Bỏ lỡ 5/13 liều buổi tối; tỷ lệ tuân thủ 61.5%."
_PHONES = [DOCTOR_PHONE, PATIENT_PHONE]


async def _purge() -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            ids = (await db.execute(select(User.id).where(User.phone.in_(_PHONES)))).scalars().all()
            if not ids:
                return
            await db.execute(delete(AdherenceReview).where(AdherenceReview.patient_id.in_(ids)))
            await db.execute(delete(Prescription).where(Prescription.patient_id.in_(ids)))
            await db.execute(delete(Prescription).where(Prescription.doctor_id.in_(ids)))
            await db.execute(delete(PatientProfile).where(PatientProfile.user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    await engine.dispose()
    await _purge()
    yield
    await _purge()
    await engine.dispose()


async def _seed() -> uuid.UUID:
    from src.modules.admin.repository import DoctorRepository

    async with AsyncSessionLocal() as db:
        async with db.begin():
            repo = AuthRepository(db)
            doctor = await repo.create_user(phone=DOCTOR_PHONE, hashed_password=hash_password(PIN), role="DOCTOR")
            await DoctorRepository(db).create_doctor_profile(user_id=doctor.id, name="Dr Test", license_no="LIC-9001")
            patient = await repo.create_user(phone=PATIENT_PHONE, hashed_password=hash_password(PIN), role="PATIENT")
            await PatientRepository(db).create_patient_profile(user_id=patient.id, name="Test Patient")
            db.add(Prescription(patient_id=patient.id, doctor_id=doctor.id, status="APPROVED"))
            today = date.today()
            db.add(
                AdherenceReview(
                    patient_id=patient.id,
                    review_date=today,
                    window_start=today - timedelta(days=7),
                    window_end=today - timedelta(days=1),
                    severity="MODERATE",
                    days_in_severity=1,
                    remedy_class="UNCLEAR",
                    action_taken="DOCTOR_WARNING",
                    indicators={"total": 13, "taken": 8, "skipped": 0, "missed": 5, "critical_missed": 0},
                    llm_reasoning=REASONING,
                    llm_confidence="medium",
                )
            )
            return patient.id


async def _login(client, phone: str) -> dict[str, str]:
    response = await client.post("/api/v1/auth/login", json={"phone": phone, "password": PIN})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}


class TestLlmReasoningVisibility:
    @pytest.mark.asyncio
    async def test_patient_gets_null_llm_reasoning(self, client):
        # spec: L2-06
        patient_id = await _seed()
        headers = await _login(client, PATIENT_PHONE)
        response = await client.get(f"/api/v1/patients/{patient_id}/adherence-reviews", headers=headers)
        assert response.status_code == 200
        content = response.json()["data"]["content"]
        assert len(content) == 1
        assert "llm_reasoning" in content[0]
        assert content[0]["llm_reasoning"] is None
        assert REASONING not in response.text

    @pytest.mark.asyncio
    async def test_doctor_still_gets_llm_reasoning(self, client):
        # spec: L2-06
        patient_id = await _seed()
        headers = await _login(client, DOCTOR_PHONE)
        response = await client.get(f"/api/v1/patients/{patient_id}/adherence-reviews", headers=headers)
        assert response.status_code == 200
        content = response.json()["data"]["content"]
        assert len(content) == 1
        assert content[0]["llm_reasoning"] == REASONING
