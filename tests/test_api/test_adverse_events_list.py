"""GET /patients/{id}/adverse-events: newest-first list for the patient themself (L4-11)."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from src.core.database import AsyncSessionLocal, engine
from src.core.security import hash_password
from src.modules.adherence.models import SuspectedAdverseEvent
from src.modules.auth.models import User
from src.modules.auth.repository import AuthRepository
from src.modules.patients.models import PatientProfile
from src.modules.patients.repository import PatientRepository

PIN = "123456"
PHONE_A = "+84900910010"
PHONE_B = "+84900910011"
_PHONES = [PHONE_A, PHONE_B]


async def _purge() -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            ids = (await db.execute(select(User.id).where(User.phone.in_(_PHONES)))).scalars().all()
            if ids:
                await db.execute(delete(SuspectedAdverseEvent).where(SuspectedAdverseEvent.patient_id.in_(ids)))
                await db.execute(delete(PatientProfile).where(PatientProfile.user_id.in_(ids)))
                await db.execute(delete(User).where(User.id.in_(ids)))


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    await engine.dispose()
    await _purge()
    yield
    await _purge()
    await engine.dispose()


async def _patient(phone: str) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            user = await AuthRepository(db).create_user(
                phone=phone, hashed_password=hash_password(PIN), role="PATIENT"
            )
            await PatientRepository(db).create_patient_profile(user_id=user.id, name="BN")
        return user.id


async def _event(patient_id: uuid.UUID, symptom: str, minutes_ago: int) -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            db.add(SuspectedAdverseEvent(
                patient_id=patient_id, raw_text=symptom, symptoms=[{"name": symptom}],
                related_medications=[], risk_level="LOW",
                reported_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
            ))


async def _login(client, phone: str) -> dict[str, str]:
    response = await client.post("/api/v1/auth/login", json={"phone": phone, "password": PIN})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['data']['access_token']}"}


@pytest.mark.asyncio
async def test_owner_gets_newest_first_with_limit(client):
    pid = await _patient(PHONE_A)
    await _event(pid, "cũ", 60)
    await _event(pid, "mới", 5)
    headers = await _login(client, PHONE_A)

    default = await client.get(f"/api/v1/patients/{pid}/adverse-events", headers=headers)
    assert default.status_code == 200
    assert [e["symptoms"][0]["name"] for e in default.json()["data"]] == ["mới"]

    both = await client.get(f"/api/v1/patients/{pid}/adverse-events?limit=5", headers=headers)
    assert [e["symptoms"][0]["name"] for e in both.json()["data"]] == ["mới", "cũ"]

    too_many = await client.get(f"/api/v1/patients/{pid}/adverse-events?limit=21", headers=headers)
    assert too_many.status_code == 422


@pytest.mark.asyncio
async def test_other_patient_is_forbidden(client):
    pid = await _patient(PHONE_A)
    await _patient(PHONE_B)
    await _event(pid, "chóng mặt", 5)
    headers = await _login(client, PHONE_B)
    response = await client.get(f"/api/v1/patients/{pid}/adverse-events", headers=headers)
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_no_events_gives_empty_list(client):
    pid = await _patient(PHONE_A)
    headers = await _login(client, PHONE_A)
    response = await client.get(f"/api/v1/patients/{pid}/adverse-events", headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == []
