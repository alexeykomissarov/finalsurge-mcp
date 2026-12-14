import pytest

from finalsurge_mcp import server


async def test_tool_annotations_and_write_registration():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    if server.WRITES_ENABLED:
        create = tools.pop("create_workout")
        update = tools.pop("update_workout")
        delete = tools.pop("delete_workout")
        assert create.annotations.readOnlyHint is False
        assert create.annotations.destructiveHint is False
        assert create.annotations.idempotentHint is False
        assert update.annotations.readOnlyHint is False
        assert update.annotations.destructiveHint is True
        assert update.inputSchema["required"] == ["workout_key", "changes"]
        assert delete.annotations.readOnlyHint is False
        assert delete.annotations.destructiveHint is True
        assert delete.annotations.idempotentHint is True
        assert delete.inputSchema["required"] == ["workout_key"]
    else:
        assert {"create_workout", "update_workout", "delete_workout"}.isdisjoint(tools)
    assert len(tools) >= 10
    for t in tools.values():
        assert t.annotations.readOnlyHint is True, t.name
        assert t.annotations.destructiveHint is False, t.name


def test_date_range():
    assert server.date_range("2026-01-01", "2026-01-31") == ("2026-01-01", "2026-01-31")
    for a, b in [("2026-02-01", "2026-01-01"), ("2025-01-01", "2026-06-01"), ("01.01.2026", "2026-01-02")]:
        with pytest.raises(ValueError):
            server.date_range(a, b)


def test_compact_and_truncate():
    assert server.compact({"a": None, "b": "", "c": [], "d": {"e": None}, "f": 0, "g": [None, 1]}) == {"f": 0, "g": [1]}
    out = server.dump({"x": "y" * (server.MAX_OUTPUT_CHARS + 10)})
    assert "обрезано" in out and len(out) < server.MAX_OUTPUT_CHARS + 100
