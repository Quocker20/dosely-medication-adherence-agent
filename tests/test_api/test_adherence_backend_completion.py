"""Backend completion lane L1 (docs/decision.md B02, ADH-02/06/27): API-level
specs for late intake of a MISSED dose, date-range validation and summary edge
cases. Written before the implementation; see the `# spec:` markers."""
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from src.core.database import AsyncSessionLocal, engine
from src.modules.agents.models import ScheduledDose
from tests.test_api.test_alerts import (
    PATIENT_PHONE,
    _create_doctor,
    _create_dose,
    _create_patient,
    _idem,
    _login,
    _purge,
)

VN = ZoneInfo("Asia/Ho_Chi_Minh")


@pytest_asyncio.fixture(autouse=True)
async def _clean_slate():
    await engine.dispose()
    await _purge()
    yield
    await _purge()
    await engine.dispose()


async def _set_status(dose_id: uuid.UUID, status: str) -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            values = {"status": status}
            if status == "TAKEN":
                values["taken_at"] = datetime.now(UTC)  # ck_scheduled_doses_taken_at
            await db.execute(update(ScheduledDose).where(ScheduledDose.id == dose_id).values(**values))


async def _dose_status(dose_id: uuid.UUID) -> str:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(ScheduledDose.status).where(ScheduledDose.id == dose_id))
        ).scalar_one()


async def _missed_dose(hours_ago: float) -> tuple[uuid.UUID, uuid.UUID]:
    """A dose that the missed-dose scan already flipped to MISSED."""
    doctor_id = await _create_doctor()
    patient_id = await _create_patient()
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    dose_id = await _create_dose(patient_id, doctor_id, when=when)
    await _set_status(dose_id, "MISSED")
    return patient_id, dose_id


def _today_vn() -> date:
    return datetime.now(UTC).astimezone(VN).date()


# ---------------------------------------------------------------------------
# L1-01 (ADH-02, B02): late TAKEN on a MISSED dose
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missed_dose_can_be_taken_late_within_window(client):  # spec: L1-01
    patient_id, dose_id = await _missed_dose(hours_ago=2)
    headers = await _login(client, PATIENT_PHONE)

    response = await client.post(
        f"/api/v1/scheduled-doses/{dose_id}/actions",
        json={"action": "TAKEN"},
        headers={**headers, **_idem("late-1")},
    )

    assert response.status_code == 201, response.text
    assert response.json()["data"]["payload"]["taken_late"] is True
    assert await _dose_status(dose_id) == "TAKEN"

    today = _today_vn()
    summary = await client.get(
        f"/api/v1/patients/{patient_id}/adherence",
        params={
            "from": (today - timedelta(days=1)).isoformat(),
            "to": (today + timedelta(days=1)).isoformat(),
        },
        headers=headers,
    )
    data = summary.json()["data"]
    assert data["taken_doses"] == 1
    assert data["missed_doses"] == 0
    assert data["adherence_rate"] == 100.0


@pytest.mark.asyncio
async def test_missed_dose_taken_outside_late_window_is_conflict(client):  # spec: L1-01
    _, dose_id = await _missed_dose(hours_ago=7)
    headers = await _login(client, PATIENT_PHONE)

    response = await client.post(
        f"/api/v1/scheduled-doses/{dose_id}/actions",
        json={"action": "TAKEN"},
        headers={**headers, **_idem("late-2")},
    )

    assert response.status_code == 409
    assert await _dose_status(dose_id) == "MISSED"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["SKIPPED", "SNOOZE"])
async def test_skip_or_snooze_on_missed_dose_stays_conflict(client, action):  # spec: L1-01
    _, dose_id = await _missed_dose(hours_ago=2)
    headers = await _login(client, PATIENT_PHONE)

    response = await client.post(
        f"/api/v1/scheduled-doses/{dose_id}/actions",
        json={"action": action},
        headers={**headers, **_idem(f"late-3-{action}")},
    )

    assert response.status_code == 409
    assert await _dose_status(dose_id) == "MISSED"


@pytest.mark.asyncio
async def test_late_taken_replay_with_same_key_is_idempotent(client):  # spec: L1-01
    _, dose_id = await _missed_dose(hours_ago=2)
    headers = {**(await _login(client, PATIENT_PHONE)), **_idem("late-4")}

    first = await client.post(
        f"/api/v1/scheduled-doses/{dose_id}/actions", json={"action": "TAKEN"}, headers=headers
    )
    second = await client.post(
        f"/api/v1/scheduled-doses/{dose_id}/actions", json={"action": "TAKEN"}, headers=headers
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.json()["data"]["id"] == first.json()["data"]["id"]
    assert second.json()["data"]["payload"]["taken_late"] is True


# ---------------------------------------------------------------------------
# L1-02 (ADH-06): range validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["adherence", "adherence/logs"])
async def test_inverted_range_is_rejected(client, path):  # spec: L1-02
    patient_id = await _create_patient()
    headers = await _login(client, PATIENT_PHONE)
    today = _today_vn()

    response = await client.get(
        f"/api/v1/patients/{patient_id}/{path}",
        params={"from": today.isoformat(), "to": (today - timedelta(days=1)).isoformat()},
        headers=headers,
    )

    assert response.status_code in (400, 422)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["adherence", "adherence/logs"])
async def test_range_over_366_days_is_rejected(client, path):  # spec: L1-02
    patient_id = await _create_patient()
    headers = await _login(client, PATIENT_PHONE)
    today = _today_vn()

    response = await client.get(
        f"/api/v1/patients/{patient_id}/{path}",
        params={"from": (today - timedelta(days=366)).isoformat(), "to": today.isoformat()},
        headers=headers,
    )

    assert response.status_code in (400, 422)


@pytest.mark.asyncio
async def test_range_of_366_days_inclusive_is_accepted(client):  # spec: L1-02
    patient_id = await _create_patient()
    headers = await _login(client, PATIENT_PHONE)
    today = _today_vn()

    response = await client.get(
        f"/api/v1/patients/{patient_id}/adherence",
        params={"from": (today - timedelta(days=365)).isoformat(), "to": today.isoformat()},
        headers=headers,
    )

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# L1-05 (ADH-27, B04): summary edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_with_no_doses_is_zero_rate_zero_counts(client):  # spec: L1-05
    patient_id = await _create_patient()
    headers = await _login(client, PATIENT_PHONE)
    today = _today_vn()

    response = await client.get(
        f"/api/v1/patients/{patient_id}/adherence",
        params={"from": (today - timedelta(days=3)).isoformat(), "to": today.isoformat()},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["adherence_rate"] == 0.0
    assert [data[k] for k in ("total_doses", "taken_doses", "skipped_doses", "missed_doses")] == [0] * 4


@pytest.mark.asyncio
async def test_summary_day_boundary_uses_patient_timezone(client):  # spec: L1-05
    """23:30 and 00:30 local (UTC+7) fall on different UTC dates relative to
    their local day; each must be counted on its own local day."""
    doctor_id = await _create_doctor()
    patient_id = await _create_patient()
    day = _today_vn() - timedelta(days=10)
    late_evening = datetime.combine(day, time(23, 30), tzinfo=VN)
    after_midnight = datetime.combine(day + timedelta(days=1), time(0, 30), tzinfo=VN)
    for at in (late_evening, after_midnight):
        dose_id = await _create_dose(patient_id, doctor_id, when=at.astimezone(UTC))
        await _set_status(dose_id, "TAKEN")
    headers = await _login(client, PATIENT_PHONE)

    async def _taken(frm: date, to: date) -> int:
        r = await client.get(
            f"/api/v1/patients/{patient_id}/adherence",
            params={"from": frm.isoformat(), "to": to.isoformat()},
            headers=headers,
        )
        assert r.status_code == 200
        return r.json()["data"]["taken_doses"]

    next_day = day + timedelta(days=1)
    assert await _taken(day, day) == 1
    assert await _taken(next_day, next_day) == 1
    assert await _taken(day, next_day) == 2
