"""Regression tests for independent regional data feeds and CSV failover."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.madrid_air_quality.api import (
    MadridAirQualityApi,
    MadridAirQualityApiError,
)
from custom_components.madrid_air_quality.const import (
    AIR_CSV_URL,
    AIR_URL,
    CONF_KNOWN_METRICS,
    CONF_STATIONS,
    SOURCE_AIR,
    SOURCE_WEATHER,
    WEATHER_URL,
)
from custom_components.madrid_air_quality.coordinator import MadridAirQualityCoordinator
from custom_components.madrid_air_quality.models import Metric
from custom_components.madrid_air_quality.parser import (
    parse_catalog,
    parse_measurements,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 9, 21, 12, 30, tzinfo=ZoneInfo("Europe/Madrid"))
STATION = "28092005"


@pytest.fixture(autouse=True)
def mock_ha_frame_context(monkeypatch):
    """The Home Assistant frame context is unavailable in standalone unit tests."""
    monkeypatch.setattr(
        "homeassistant.helpers.frame.report_usage",
        lambda *args, **kwargs: None,
    )


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def csv_payload() -> dict:
    text = (
        "provincia;municipio;estacion;magnitud;punto_muestreo;ano;mes;dia;h10;v10\n"
        "28;092;05;8;28092005_8_8;2026;09;21;12.5;T\n"
    )
    return {"data": list(csv.DictReader(io.StringIO(text), delimiter=";"))}


def coordinator(api: MadridAirQualityApi) -> MadridAirQualityCoordinator:
    hass = MagicMock()
    entry = SimpleNamespace(
        data={CONF_STATIONS: [STATION], CONF_KNOWN_METRICS: {}}
    )
    result = MadridAirQualityCoordinator(hass, entry, api)
    result.catalog = parse_catalog(load("catalog.json"))
    return result


def online_metric() -> dict[str, Metric]:
    return {
        "83": Metric(
            "83", "Temperatura", "TMP", "°C", 7.5, True, NOW, "T", "AZUL"
        )
    }


@pytest.mark.asyncio
async def test_official_air_json_500_falls_back_to_csv():
    api = MadridAirQualityApi(MagicMock())
    api._get_json = AsyncMock(side_effect=MadridAirQualityApiError("HTTP 500"))
    api._get_csv = AsyncMock(return_value=csv_payload())

    payload = await api.regional_air()

    assert api._get_json.await_args.args == (AIR_URL,)
    assert api._get_csv.await_args.args == (AIR_CSV_URL,)
    readings, _ = parse_measurements([payload], {STATION}, NOW, SOURCE_AIR)
    assert readings[STATION]["8"].value == 12.5
    assert readings[STATION]["8"].raw_validation == "T"
    assert readings[STATION]["8"].data_source == SOURCE_AIR


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_json", [None, {}, {"data": []}, {"data": ["bad"]}])
async def test_unusable_json_uses_csv(broken_json):
    api = MadridAirQualityApi(MagicMock())
    api._get_json = AsyncMock(return_value=broken_json)
    api._get_csv = AsyncMock(return_value=csv_payload())

    assert await api.regional_air() == csv_payload()
    api._get_csv.assert_awaited_once_with(AIR_CSV_URL)


@pytest.mark.asyncio
async def test_two_regional_air_resources_failing_preserves_independent_weather():
    api = MadridAirQualityApi(MagicMock())
    api._get_json = AsyncMock(side_effect=MadridAirQualityApiError("JSON 500"))

    async def get_csv(url):
        if url == AIR_CSV_URL:
            raise MadridAirQualityApiError("CSV 500")
        assert url == WEATHER_URL
        return load("weather.json")

    api._get_csv = AsyncMock(side_effect=get_csv)
    payloads = await api.measurements()
    assert isinstance(payloads[0], MadridAirQualityApiError)
    assert "JSON 500" in str(payloads[0])
    assert "CSV 500" in str(payloads[0])
    assert payloads[1] == load("weather.json")


@pytest.mark.asyncio
async def test_regional_weather_failure_keeps_air_data(monkeypatch):
    api = MadridAirQualityApi(MagicMock())
    api.measurements = AsyncMock(
        return_value=[load("air.json"), MadridAirQualityApiError("meteo 503")]
    )
    api.online_weather = AsyncMock(side_effect=MadridAirQualityApiError("online 500"))
    monkeypatch.setattr(
        "custom_components.madrid_air_quality.coordinator.dt_util.now", lambda: NOW
    )

    snapshot = await coordinator(api)._async_update_data()

    assert snapshot.metrics[STATION]["8"].value == 12.5
    assert snapshot.metrics[STATION]["8"].data_source == SOURCE_AIR
    assert any("meteo 503" in error for error in snapshot.errors)
    assert any("online 500" in error for error in snapshot.errors)


@pytest.mark.asyncio
async def test_regional_air_failure_keeps_weather_and_online_metrics(monkeypatch):
    api = MadridAirQualityApi(MagicMock())
    api.measurements = AsyncMock(
        return_value=[MadridAirQualityApiError("air JSON and CSV 500"), load("weather.json")]
    )
    api.online_weather = AsyncMock(return_value=online_metric())
    monkeypatch.setattr(
        "custom_components.madrid_air_quality.coordinator.dt_util.now", lambda: NOW
    )

    snapshot = await coordinator(api)._async_update_data()

    assert snapshot.metrics[STATION]["83"].value == 7.5
    assert snapshot.metrics[STATION]["83"].data_source == "AZUL"
    assert snapshot.metrics[STATION]["97"].data_source == SOURCE_WEATHER
    assert len(snapshot.errors) == 1
    assert "air JSON and CSV 500" in snapshot.errors[0]


@pytest.mark.asyncio
async def test_all_official_feeds_unavailable_reports_failure(monkeypatch):
    api = MadridAirQualityApi(MagicMock())
    api.measurements = AsyncMock(
        return_value=[MadridAirQualityApiError("air unavailable"), MadridAirQualityApiError("CSV meteo unavailable")]
    )
    api.online_weather = AsyncMock(side_effect=MadridAirQualityApiError("online unavailable"))
    monkeypatch.setattr(
        "custom_components.madrid_air_quality.coordinator.dt_util.now", lambda: NOW
    )

    with pytest.raises(UpdateFailed, match="air unavailable"):
        await coordinator(api)._async_update_data()
