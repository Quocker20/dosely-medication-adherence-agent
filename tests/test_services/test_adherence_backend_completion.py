"""Backend completion lane L1 (ADH-07, ADH-08): service-level specs for the
summary cache TTL day boundary and cache invalidation on schedule changes."""
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from src.core.config import get_settings
from src.modules.adherence.schemas import AdherenceSummaryResponse
from src.modules.adherence.service import AdherenceLogService
from src.modules.agents.scheduling_service import SchedulingService

PATIENT_ID = uuid.uuid4()
ACTOR = {"sub": str(PATIENT_ID), "role": "PATIENT"}

# 2026-12-05 17:30 UTC == 2026-12-06 00:30 Asia/Ho_Chi_Minh: the server (UTC)
# date is Dec 5 while the patient's date is already Dec 6.
NEAR_MIDNIGHT = datetime(2026, 12, 5, 17, 30, tzinfo=UTC)
assert NEAR_MIDNIGHT.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).date() == date(2026, 12, 6)


def _freeze(module: str, instant: datetime):
    """Patch `date` and `datetime` inside `module` so today()/now() return
    `instant`, whichever of the two the implementation reaches for."""

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant.replace(tzinfo=None)

    class FakeDate(date):
        @classmethod
        def today(cls):
            return instant.astimezone(UTC).date()  # server runs in UTC

    return patch(f"{module}.datetime", FakeDatetime), patch(f"{module}.date", FakeDate)


async def _ttl_for_range_ending(to_date: date, now_utc: datetime) -> int:
    repo = AsyncMock()
    repo.get_patient_timezone_scoped.return_value = "Asia/Ho_Chi_Minh"
    repo.get_dose_status_counts.return_value = (0, 0, 0, 0)
    service = AdherenceLogService(db=MagicMock(), adherence_log_repository=repo)
    captured: dict = {}

    async def _fake_cached_model(key, ttl, model_type, loader):
        captured["ttl"] = ttl
        return await loader()

    p_dt, p_date = _freeze("src.modules.adherence.service", now_utc)
    with p_dt, p_date, patch("src.modules.adherence.service.cached_model", _fake_cached_model):
        result = await service.get_adherence_summary(
            patient_id=PATIENT_ID,
            actor_payload=ACTOR,
            from_date=date(2026, 11, 1),
            to_date=to_date,
        )
    assert isinstance(result, AdherenceSummaryResponse)
    return captured["ttl"]


@pytest.mark.asyncio
async def test_range_ending_patient_yesterday_uses_historical_ttl():  # spec: L1-03
    """Patient-local today is Dec 6, so a range ending Dec 5 is closed for
    them even though the server date is still Dec 5."""
    ttl = await _ttl_for_range_ending(date(2026, 12, 5), NEAR_MIDNIGHT)
    assert ttl == get_settings().cache_ttl_adherence_historical_seconds


@pytest.mark.asyncio
async def test_range_ending_patient_today_uses_current_ttl():  # spec: L1-03
    ttl = await _ttl_for_range_ending(date(2026, 12, 6), NEAR_MIDNIGHT)
    assert ttl == get_settings().cache_ttl_adherence_current_seconds


@pytest.mark.asyncio
async def test_midday_range_ending_today_uses_current_ttl():  # spec: L1-03
    """Control: server and patient dates agree, today is still short-TTL."""
    midday = datetime(2026, 12, 5, 5, 0, tzinfo=UTC)  # 12:00 local Dec 5
    ttl = await _ttl_for_range_ending(date(2026, 12, 5), midday)
    assert ttl == get_settings().cache_ttl_adherence_current_seconds


class _TransactionDb:
    @asynccontextmanager
    async def begin(self):
        yield

    def in_transaction(self) -> bool:
        return False

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_execute_run_invalidates_adherence_summary_cache():  # spec: L1-04
    run_repo = MagicMock()
    run_repo.claim_run = AsyncMock(
        return_value=SimpleNamespace(
            claim_token=uuid.uuid4(), patient_id=PATIENT_ID, agent_type="PLANNING_AGENT"
        )
    )
    run_repo.renew_claim = AsyncMock(return_value=True)
    run_repo.mark_completed = AsyncMock(return_value=True)
    service = SchedulingService(
        db=_TransactionDb(),
        agent_run_repository=run_repo,
        scheduled_dose_repository=MagicMock(),
        patient_repository=MagicMock(),
    )
    module = "src.modules.agents.scheduling_service"

    with (
        patch(f"{module}.planning_snapshot_graph", MagicMock(ainvoke=AsyncMock(return_value={}))),
        patch(f"{module}.planning_draft_graph", MagicMock(ainvoke=AsyncMock(return_value={}))),
        patch(
            f"{module}.planning_commit_graph",
            MagicMock(ainvoke=AsyncMock(return_value={"generated_dose_count": 3})),
        ),
        patch(f"{module}.publish_dashboard_event", AsyncMock()),
        patch(f"{module}.invalidate_prefix", AsyncMock()) as invalidate,
    ):
        await service.execute_run(uuid.uuid4())

    run_repo.mark_completed.assert_awaited_once()
    namespaces = [c.args[0] for c in invalidate.await_args_list]
    assert "dash:patients" in namespaces
    assert "adh:summary" in namespaces
