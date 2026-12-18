"""A day's cost is only settled once its PT30M consumption has fully arrived (#26)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import custom_components.hildebrand_glow.cost_ingestion as ingestion
from custom_components.hildebrand_glow.api import UK_TZ, DailyReading
from custom_components.hildebrand_glow.const import (
    CLASSIFIER_ELECTRICITY_CONSUMPTION,
    CLASSIFIER_ELECTRICITY_COST,
)
from custom_components.hildebrand_glow.costing import CostBreakdown

TODAY = datetime.now(UK_TZ).date()
DAY1, DAY2 = TODAY - timedelta(days=3), TODAY - timedelta(days=2)
TARIFF = {
    "commodities": {
        "electricity": [
            {
                "effectiveDate": "2026-01-01 00:00:00",
                "plan": [{"planDetail": [{"rate": 25.0}, {"standing": 50.0}]}],
            }
        ]
    }
}


def _breakdown(day: date) -> CostBreakdown:
    return CostBreakdown(
        day=day.isoformat(),
        total_pence=90.0,
        usage_pence=40.0,
        standing_charge_pence=50.0,
        standing_charge_status="applied",
        complete_day=True,
        usage_intervals=(),
    )


def _reading(day: date, half_hours: int | None = None) -> DailyReading:
    start = datetime.combine(day, time.min, tzinfo=UK_TZ)
    count = ingestion._expected_intervals(day) if half_hours is None else half_hours
    intervals = [(start + timedelta(minutes=30 * i), 0.5) for i in range(count)]
    return DailyReading(day=day.isoformat(), value=0.5 * count, intervals=intervals)


def test_expected_intervals_follow_uk_clock_changes() -> None:
    assert ingestion._expected_intervals(date(2026, 12, 10)) == 48
    assert ingestion._expected_intervals(date(2026, 3, 29)) == 46
    assert ingestion._expected_intervals(date(2026, 10, 25)) == 50


@pytest.mark.parametrize(
    ("readings", "settled"),
    [
        ([_reading(DAY1), _reading(DAY2)], 2),
        ([_reading(DAY1), _reading(DAY2, half_hours=20)], 1),
        ([_reading(DAY2)], 0),
    ],
    ids=["all complete", "second day partial", "first day missing"],
)
def test_settled_run_stops_at_first_incomplete_day(readings, settled) -> None:
    history = [_breakdown(DAY1), _breakdown(DAY2)]
    assert len(ingestion._consumption_complete_prefix(history, readings, TODAY)) == settled


def test_permanently_incomplete_day_settles_after_the_wait() -> None:
    old = TODAY - timedelta(days=ingestion.CONSUMPTION_SETTLE_MAX_WAIT_DAYS + 1)
    result = ingestion._consumption_complete_prefix(
        [_breakdown(old)], [_reading(old, half_hours=10)], TODAY
    )
    assert len(result) == 1


async def _reconcile(hass, history, consumption):
    """Run one incremental reconcile after DAY1 - 1; return its state and writes."""
    state = {
        "_ingestion_version": ingestion.COST_INGESTION_SCHEMA_VERSION,
        "commodities": {
            "electricity": {
                "last_completed_day": (DAY1 - timedelta(days=1)).isoformat(),
                "completed_total_sum_gbp": 10.0,
                "usage_sum_gbp": 6.0,
                "standing_sum_gbp": 4.0,
            }
        },
    }
    store = SimpleNamespace(async_save=AsyncMock())
    writes: list[dict] = []
    coordinator = SimpleNamespace(
        resources={
            CLASSIFIER_ELECTRICITY_COST: {"resource_id": "cost"},
            CLASSIFIER_ELECTRICITY_CONSUMPTION: {"resource_id": "consumption"},
        },
        api_client=object(),
        tariff_config={"electricity_rate": 0.25, "electricity_standing_charge": 0.50},
    )
    with (
        patch.object(ingestion, "_load_store", AsyncMock(return_value=(store, state))),
        patch.object(ingestion, "get_cost_history", AsyncMock(return_value=history)),
        patch.object(
            ingestion, "_consumption_history", AsyncMock(return_value=consumption)
        ),
        patch.object(
            ingestion,
            "async_add_external_statistics",
            side_effect=lambda _hass, _meta, stats: writes.extend(stats),
        ),
        patch.object(ingestion, "_save_tariff_analysis", AsyncMock()),
    ):
        await ingestion._reconcile_locked(hass, coordinator, "site", TARIFF)
    return state["commodities"]["electricity"], writes


@pytest.mark.asyncio
async def test_reconcile_does_not_lock_in_a_day_whose_consumption_is_late(hass) -> None:
    electricity, writes = await _reconcile(
        hass,
        [_breakdown(DAY1), _breakdown(DAY2)],
        [_reading(DAY1), _reading(DAY2, half_hours=8)],
    )

    assert electricity["last_completed_day"] == DAY1.isoformat()
    assert {row["start"].astimezone(UK_TZ).date() for row in writes} == {DAY1}
    # 48 half-hours x 0.5 kWh x 25p + 50p standing charge = £6.50.
    assert electricity["completed_total_sum_gbp"] == pytest.approx(16.5)


@pytest.mark.asyncio
async def test_reconcile_settles_nothing_while_the_first_day_is_late(hass) -> None:
    electricity, writes = await _reconcile(hass, [_breakdown(DAY1)], [])

    assert writes == []
    assert electricity["last_completed_day"] == (DAY1 - timedelta(days=1)).isoformat()
