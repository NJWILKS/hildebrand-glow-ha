"""Backfill must not import a trailing day whose PT30M data is still arriving."""
from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.hildebrand_glow import coordinator as coordinator_module
from custom_components.hildebrand_glow.api import UK_TZ, DailyReading
from custom_components.hildebrand_glow.const import CLASSIFIER_ELECTRICITY_CONSUMPTION
from custom_components.hildebrand_glow.coordinator import GlowmarktDataUpdateCoordinator


class FakeStore:
    def __init__(self) -> None:
        self.state: dict = {}

    async def async_load(self) -> dict:
        return dict(self.state)

    async def async_save(self, data: dict) -> None:
        self.state = dict(data)


def _reading(day: str, half_hours: int = 48) -> DailyReading:
    start = datetime.fromisoformat(day).replace(tzinfo=UK_TZ)
    intervals = [(start + timedelta(minutes=30 * i), 0.5) for i in range(half_hours)]
    return DailyReading(day=day, value=0.5 * half_hours, intervals=intervals)


async def _backfill(hass, monkeypatch, readings) -> tuple[list[str], dict]:
    api = type(
        "FakeApi",
        (),
        {
            "get_available_readings": AsyncMock(
                return_value={CLASSIFIER_ELECTRICITY_CONSUMPTION: readings}
            )
        },
    )()
    coordinator = GlowmarktDataUpdateCoordinator(
        hass, api, {}, virtual_entity_id="site-123"
    )
    coordinator._resources = {
        CLASSIFIER_ELECTRICITY_CONSUMPTION: {"resource_id": "electricity"}
    }
    coordinator._store = FakeStore()
    coordinator._entity_id_for = lambda _classifier: "sensor.electricity"
    coordinator._clear_statistics = AsyncMock()
    coordinator.async_request_refresh = AsyncMock()

    imported: list[str] = []

    def capture(_hass, _site, _commodity, readings, *, baseline=0.0):
        imported.extend(reading.day for reading in readings)
        return [], baseline + sum(reading.value for reading in readings)

    monkeypatch.setattr(coordinator_module, "add_consumption_statistics", capture)
    monkeypatch.setattr(
        coordinator_module,
        "async_migrate_energy_consumption_statistics",
        AsyncMock(return_value=True),
    )
    await coordinator._async_backfill_history()
    return imported, coordinator._store.state[CLASSIFIER_ELECTRICITY_CONSUMPTION]


@pytest.mark.asyncio
async def test_lagging_trailing_day_is_deferred_not_imported_partially(
    hass, freezer, monkeypatch
) -> None:
    # DCC is ~2 days behind: on the 18th, the 16th has only 2 of 48 half-hours.
    freezer.move_to("2026-12-18 02:00:00+00:00")

    imported, state = await _backfill(
        hass,
        monkeypatch,
        [_reading("2026-12-14"), _reading("2026-12-15"), _reading("2026-12-16", 2)],
    )

    assert imported == ["2026-12-14", "2026-12-15"]
    assert state["completed_day"] == "2026-12-15"


@pytest.mark.asyncio
async def test_partial_day_followed_by_complete_days_is_still_imported(
    hass, freezer, monkeypatch
) -> None:
    freezer.move_to("2026-12-18 02:00:00+00:00")

    imported, state = await _backfill(
        hass,
        monkeypatch,
        [_reading("2026-12-14", 47), _reading("2026-12-15"), _reading("2026-12-16", 2)],
    )

    assert imported == ["2026-12-14", "2026-12-15"]
    assert state["completed_day"] == "2026-12-15"
