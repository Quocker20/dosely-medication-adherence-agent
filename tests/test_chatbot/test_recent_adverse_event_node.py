from unittest.mock import AsyncMock, patch

import pytest

from src.chatbot.nodes.recent_adverse_event_node import recent_adverse_event_node


@pytest.mark.asyncio
async def test_recent_adverse_event_reads_database_by_memory_pointer():
    with patch(
        "src.chatbot.nodes.recent_adverse_event_node.get",
        AsyncMock(
            return_value={
                "symptoms": [{"name": "buồn nôn"}],
                "risk_level": "LOW",
            }
        ),
    ) as get:
        result = await recent_adverse_event_node(
            {
                "patient_id": "00000000-0000-0000-0000-000000000001",
                "memory_context": {"last_adverse_event_id": "00000000-0000-0000-0000-000000000002"},
            }
        )
    get.assert_awaited_once()
    assert "buồn nôn" in result["messages"][0].content


@pytest.mark.asyncio
async def test_recent_adverse_event_without_pointer_reads_list_not_guess():
    # L4-11: without a pointer the node reads the newest event from the list endpoint
    # (old behaviour: reply "no record" without asking the backend); an empty list
    # still gives the "no record" reply.
    with patch("src.chatbot.nodes.recent_adverse_event_node.get", AsyncMock(return_value=[])):
        result = await recent_adverse_event_node(
            {"patient_id": "00000000-0000-0000-0000-000000000001", "memory_context": {}}
        )
    assert "chưa có ghi nhận" in result["messages"][0].content
