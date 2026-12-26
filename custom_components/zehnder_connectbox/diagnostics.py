"""Diagnostics without names, addresses or identities."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.core import HomeAssistant

from .api.client import ConnectBoxClient
from .api.models import GatewaySnapshot, RunMode, TemperatureMode, Unit
from .api.profiles import (
    CO2_SENSOR_STATUS,
    EXHAUST_FAN_SPEED,
    EXTRACT_AIR_SENSOR_STATUS,
    HUMIDITY_SENSOR_STATUS,
    INCOMING_AIR_SENSOR_STATUS,
    KNOWN_SENSOR_TYPES,
    SUPPLY_FAN_SPEED,
    automatic_sensors,
    bath_function,
    co2,
    error_codes,
    extract_air_temperature,
    format_version,
    has_filter_warning,
    has_sensor_board,
    humidity,
    incoming_air_temperature,
    is_supported,
    level_one_runtime,
    product_name,
    sensor_available,
    summer_ventilation_role,
    supply_only_operation,
    supports_sensor_mode,
)
from .api.telemetry import UnitState
from .coordinator import ConnectBoxConfigEntry, ConnectBoxCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConnectBoxConfigEntry
) -> dict[str, Any]:
    """Return operational facts only; never local identities or names."""
    coordinator: ConnectBoxCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None:
        # Not set up, for example because the ConnectBox does not answer.
        return {
            "available": False,
            "state": entry.state.value,
            "options": dict(entry.options),
        }
    snapshot = coordinator.data
    return {
        "available": coordinator.last_update_success,
        "config_entry_version": entry.version,
        "options": dict(entry.options),
        "connection": _connection(coordinator.client),
        "radio": _radio(coordinator.client),
        "gateway": _gateway(coordinator.client, snapshot),
        "attached_devices": [
            _unit(coordinator.client, snapshot, unit) for unit in snapshot.units
        ],
    }


def _connection(client: ConnectBoxClient) -> dict[str, Any]:
    """Return how the connection was used and how fast it was."""
    statistics = client.connection.statistics
    return {
        "connected": statistics.connected,
        "connected_for_minutes": (
            round((time.time() - statistics.connected_at) / 60)
            if statistics.connected_at is not None
            else None
        ),
        "refused": statistics.refused,
        "lost": statistics.lost,
        "requests": statistics.requests,
        "answer_times_ms": {
            name: {
                "count": count,
                "mean": round(total / count * 1000),
                "maximum": round(maximum * 1000),
            }
            for name, (count, total, maximum) in sorted(statistics.durations.items())
        },
        "notifications": dict(sorted(statistics.notifications.items())),
    }


def _radio(client: ConnectBoxClient) -> dict[str, Any]:
    """Return the radio traffic this integration caused."""
    telemetry = client.telemetry
    statistics = telemetry.statistics
    return {
        "live_interval_seconds": telemetry.live_interval,
        "requests": statistics.requests,
        "requests_last_hour": statistics.last_hour(time.monotonic()),
        "refused": statistics.refusals,
        "without_answer": statistics.lost,
        "last_round_seconds": (
            round(statistics.last_round_seconds, 2)
            if statistics.last_round_seconds is not None
            else None
        ),
    }


def _run_mode(value: int) -> str:
    try:
        return RunMode(value).name.lower()
    except ValueError:
        return "unknown"


def _situation(value: int) -> str:
    try:
        return TemperatureMode(value).name.lower()
    except ValueError:
        return str(value)


def _gateway(client: ConnectBoxClient, snapshot: GatewaySnapshot) -> dict[str, Any]:
    version, run_state = snapshot.version, snapshot.run_state
    settings = snapshot.summer_ventilation_settings
    schedules, site = snapshot.schedules, snapshot.site
    progress = snapshot.update_progress
    return {
        "system_version": version.system_version,
        "comfonet_version": version.comfonet_version,
        "property_list_version": version.property_list_version,
        "zone_state_list_version": version.zone_state_list_version,
        "connectbox_version": version.connectbox_version,
        "run_mode": _run_mode(run_state.run_mode),
        "temperature_mode": run_state.temperature_mode,
        "standby": run_state.standby,
        "situation_source": run_state.situation_source,
        "absence_planned": run_state.absence_planned,
        "absence_start": run_state.standby_start,
        "absence_end": run_state.standby_end,
        "remote_access": snapshot.remote_access,
        "site": (
            {
                "language": site.language,
                "location": site.location,
                "timezone": site.timezone,
                "network_mode": site.network_mode,
            }
            if site is not None
            else None
        ),
        "paired_app_count": _length(snapshot.paired_apps),
        "update_progress": (
            {
                "remaining_minutes": progress.remaining_minutes,
                "updating_device_id": progress.updating_device_id,
                "progress": progress.progress,
                "up_to_date_devices": len(progress.up_to_date_device_ids),
                "queued_devices": len(progress.queued_device_ids),
            }
            if progress is not None
            else None
        ),
        "refused_data": client.refused_data,
        "history_entries": _length(snapshot.action_log),
        "summer_ventilation_active": run_state.summer_ventilation,
        "summer_ventilation_enabled": settings.enabled if settings else None,
        "summer_ventilation_duration_hours": (
            settings.duration_hours if settings else None
        ),
        "week_plan": run_state.week_plan,
        "week_plan_count": _length(schedules.week_plans) if schedules else None,
        "day_plan_count": _length(schedules.day_plans) if schedules else None,
        "room_count": len(snapshot.rooms),
        "attached_device_count": sum(1 for _unit in snapshot.units),
    }


def _length(items: tuple[object, ...] | None) -> int | None:
    return len(items) if items is not None else None


def _unit(
    client: ConnectBoxClient, snapshot: GatewaySnapshot, unit: Unit
) -> dict[str, Any]:
    room, device = unit.room, unit.device
    mode = snapshot.run_state.temperature_mode
    state = client.telemetry.units.get(device.key)
    return {
        "model": product_name(device),
        "product_type": device.product_type,
        "product_variant": device.product_variant,
        "supported": is_supported(device),
        "hardware_version": device.hardware_version,
        "software_version": format_version(device.software_version),
        "signal_strength": device.signal_strength,
        "complete": device.complete,
        "values": _values(state) if state is not None else None,
        "summer_ventilation_available": device.summer_ventilation_available,
        "filter_warning": has_filter_warning(device),
        "filter_warning_reported": device.filter_warning,
        "error_codes": error_codes(device),
        "ventilation_level": room.level_for_mode(mode),
        "current_level": room.current_level(mode),
        "temporary_change_active": room.temporary_until is not None,
        "boost_active": room.boost_active(time.time()),
        "boost_duration": room.boost_duration,
        "ventilation_values": {
            _situation(value.temperature_mode): value.level
            for value in room.ventilation
        },
        "sensor_board_reported": has_sensor_board(device),
        "sensor_mode_supported": supports_sensor_mode(room, device),
        "humidity": humidity(device),
        "co2": co2(device),
        # Readings of sensor types that are not mapped yet.
        "other_sensor_readings": {
            str(sensor_type): value
            for sensor_type, value in device.sensor_readings
            if sensor_type not in KNOWN_SENSOR_TYPES
        },
        "extract_air_temperature": extract_air_temperature(device),
        "incoming_air_temperature": incoming_air_temperature(device),
        "extract_air_sensor_available": sensor_available(
            device, EXTRACT_AIR_SENSOR_STATUS
        ),
        "incoming_air_sensor_available": sensor_available(
            device, INCOMING_AIR_SENSOR_STATUS
        ),
        "humidity_sensor_available": sensor_available(device, HUMIDITY_SENSOR_STATUS),
        "co2_sensor_available": sensor_available(device, CO2_SENSOR_STATUS),
        "exhaust_fan_speed": EXHAUST_FAN_SPEED.value(device),
        "supply_fan_speed": SUPPLY_FAN_SPEED.value(device),
        "supply_only_operation": supply_only_operation(device),
        "level_one_runtime": level_one_runtime(device),
        "summer_ventilation_role": summer_ventilation_role(device),
        "bath_function": bath_function(device),
        "automatic_sensors": automatic_sensors(device),
    }


def _values(state: UnitState) -> dict[str, Any]:
    """Return which values the unit sends and how current they are."""
    now = time.monotonic()

    def minutes_since(moment: float | None) -> int | None:
        return round((now - moment) / 60) if moment is not None else None

    return {
        "responding": state.responding,
        "silent_rounds": state.silent_rounds,
        "values": {
            value.spec.name: {
                "reported": value.current is not None,
                "confirmed_minutes_ago": minutes_since(value.confirmed_at),
                "waiting_minutes": minutes_since(value.waiting_since),
                "failures": value.failures,
                "last_result": value.result,
            }
            for value in state.values.values()
        },
    }
