"""L3-01 (SEC-03, B11): ADMIN-only unlock of a locked-out login."""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete

from src.core.database import AsyncSessionLocal, engine
from src.core.security import hash_password
from src.modules.admin.models import AuditLog
from src.modules.auth.models import User
from src.modules.auth.repository import AuthRepository
from tests.test_api.test_login_lockout import PIN, _post, lockout_redis  # noqa: F401

ADMIN_PHONE = "+84900600901"
PATIENT_PHONE = "+84900600902"
DOCTOR_PHONE = "+84900600903"


@pytest_asyncio.fixture(autouse=True)
async def _dispose_engine_pool():
    yield
    await engine.dispose()


async def _make_user(phone: str, role: str) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            user = await AuthRepository(db).create_user(
                phone=phone, hashed_password=hash_password(PIN), role=role
            )
        return user.id


async def _cleanup(ids: list[uuid.UUID]) -> None:
    async with AsyncSessionLocal() as db:
        async with db.begin():
            await db.execute(delete(AuditLog).where(AuditLog.actor_user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))


async def _headers(client, limiter, phone: str) -> dict:
    limiter.advance(61)
    resp = await _post(client, phone, PIN)
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


def _url(user_id) -> str:
    return f"/api/v1/admin/users/{user_id}/unlock-login"


@pytest.mark.asyncio
async def test_admin_unlock_login_clears_lockout(client, lockout_redis):  # spec: L3-01
    _, limiter = lockout_redis
    admin_id = await _make_user(ADMIN_PHONE, "ADMIN")
    target_id = await _make_user(PATIENT_PHONE, "PATIENT")
    try:
        admin_h = await _headers(client, limiter, ADMIN_PHONE)
        for _ in range(5):
            limiter.advance(61)
            await _post(client, PATIENT_PHONE, "000000")
        limiter.advance(61)
        assert (await _post(client, PATIENT_PHONE, PIN)).status_code == 429

        resp = await client.post(_url(target_id), headers=admin_h)
        assert resp.status_code == 200

        limiter.advance(61)
        assert (await _post(client, PATIENT_PHONE, PIN)).status_code == 200
    finally:
        await _cleanup([admin_id, target_id])


@pytest.mark.asyncio
async def test_unlock_login_forbidden_for_doctor_and_patient(client, lockout_redis):  # spec: L3-01
    _, limiter = lockout_redis
    doctor_id = await _make_user(DOCTOR_PHONE, "DOCTOR")
    patient_id = await _make_user(PATIENT_PHONE, "PATIENT")
    try:
        for phone in (DOCTOR_PHONE, PATIENT_PHONE):
            headers = await _headers(client, limiter, phone)
            resp = await client.post(_url(patient_id), headers=headers)
            assert resp.status_code == 403
    finally:
        await _cleanup([doctor_id, patient_id])


@pytest.mark.asyncio
async def test_unlock_login_unknown_user_404(client, lockout_redis):  # spec: L3-01
    _, limiter = lockout_redis
    admin_id = await _make_user(ADMIN_PHONE, "ADMIN")
    try:
        admin_h = await _headers(client, limiter, ADMIN_PHONE)
        resp = await client.post(_url(uuid.uuid4()), headers=admin_h)
        assert resp.status_code == 404
    finally:
        await _cleanup([admin_id])
