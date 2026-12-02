"""Tests for coordinator runtime behavior and legacy scanner fallbacks."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_MODEL, CONF_PASSWORD, CONF_USERNAME
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zte_tracker.const import (
    ADAPTIVE_FAST,
    ADAPTIVE_RELAXED,
    CONF_MESH_TOPOLOGY,
    CONF_QUERY_ROUTER_DETAILS,
    CONF_QUERY_WAN_STATUS,
    CONF_SCAN_INTERVAL,
    CONF_SESSION_REUSE,
    DOMAIN,
    EVENT_LOS_DROPPED,
    EVENT_LOS_RECOVERED,
    EVENT_LOS_STATE_CHANGED,
)
from custom_components.zte_tracker.coordinator import (
    FAST_UPDATE_INTERVAL,
    SESSION_MAX_AGE,
    ZteDataCoordinator,
)
from custom_components.zte_tracker.legacy_device_tracker import (
    get_scanner,
    zteDeviceScanner,
)


def _entry(**overrides) -> MockConfigEntry:
    data = {
        CONF_HOST: "192.168.1.1",
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "secret",
        CONF_MODEL: "F6640",
        **overrides.pop("data", {}),
    }
    options = {
        CONF_QUERY_WAN_STATUS: True,
        CONF_QUERY_ROUTER_DETAILS: True,
        CONF_SESSION_REUSE: False,
        CONF_MESH_TOPOLOGY: False,
        **overrides.pop("options", {}),
    }
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id="entry-1",
        data=data,
        options=options,
        **overrides,
    )


def _hass(mock_hass):
    mock_hass.async_add_executor_job = AsyncMock(
        side_effect=lambda func, *args: func(*args)
    )
    mock_hass.bus = SimpleNamespace(async_fire=Mock())
    tasks = []

    def _schedule(coro, _name):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    mock_hass.async_create_background_task = Mock(side_effect=_schedule)
    mock_hass._scheduled_tasks = tasks
    return mock_hass


def _client(**kwargs):
    client = SimpleNamespace(
        host="192.168.1.1",
        model="F6640",
        username="admin",
        statusmsg="OK",
        login=Mock(return_value=True),
        logout=Mock(return_value=None),
        reboot=Mock(return_value=True),
        get_devices_response=Mock(return_value=[]),
        get_wan_status=Mock(return_value={}),
        get_pon_optical_info=Mock(return_value={}),
        get_router_details=Mock(return_value={}),
        _try_topology=Mock(return_value=None),
        login_data=None,
        session=None,
        query_wan_status=True,
        query_router_details=True,
        mesh_topology=False,
    )
    for key, value in kwargs.items():
        setattr(client, key, value)
    return client


def _make_coordinator(mock_hass, entry, client):
    hass = _hass(mock_hass)
    with patch(
        "custom_components.zte_tracker.coordinator.zteClient", return_value=client
    ):
        coordinator = ZteDataCoordinator(hass, entry)
    coordinator.device_management.registered_trackers = Mock(return_value={})
    return coordinator


@pytest.mark.asyncio
async def test_pause_and_resume_scanning_manage_session_state(mock_hass) -> None:
    """Pausing should log out in the background and resume should reset login state."""
    client = _client()
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator._last_login_at = datetime.now()
    client.login_data = {"ok": 1}

    coordinator.pause_scanning()
    assert coordinator.paused is True
    await asyncio.gather(*mock_hass._scheduled_tasks)
    client.logout.assert_called_once()
    assert coordinator._last_login_at is None

    coordinator.resume_scanning()
    assert coordinator.paused is False
    assert coordinator.client.login_data is None


@pytest.mark.asyncio
async def test_async_reboot_router_clears_session_age_on_success_and_failure(
    mock_hass,
) -> None:
    """Reboot requests should always invalidate cached session state."""
    client = _client(reboot=Mock(return_value=True))
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator._last_login_at = datetime.now()
    coordinator.data = {
        "devices": {"AA": {"name": "Phone", "active": True}},
        "router_info": {"status": "connected", "router_connected": True},
    }

    assert await coordinator.async_reboot_router() is True
    assert coordinator._last_login_at is None
    assert coordinator.rebooting is False
    assert coordinator.available is True
    assert coordinator.data["router_info"]["status"] == "connected"

    coordinator._last_login_at = datetime.now()
    client.reboot.side_effect = RuntimeError("boom")
    assert await coordinator.async_reboot_router() is False
    assert coordinator._last_login_at is None
    assert coordinator.rebooting is True
    assert coordinator.available is False
    assert coordinator.data["router_info"]["status"] == "unavailable"
    assert coordinator.data["router_info"]["router_connected"] is False


@pytest.mark.asyncio
async def test_async_update_data_reports_rebooting_until_router_recovers(mock_hass) -> None:
    """Failed polls during reboot should not fall back to an unknown status."""
    client = _client(login=Mock(return_value=False))
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator._rebooting = True

    result = await coordinator._async_update_data()

    assert result["router_info"]["status"] == "rebooting"
    assert result["router_info"]["router_connected"] is False
    assert result["router_info"]["internet_connected"] is None
    assert result["router_info"]["fiber_connected"] is None


@pytest.mark.asyncio
async def test_async_reboot_router_clears_stale_optical_fields(mock_hass) -> None:
    """Rebooting should make LOS unavailable instead of exposing stale optical values."""
    client = _client(reboot=Mock(side_effect=RuntimeError("boom")))
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator.data = {
        "devices": {},
        "router_info": {
            "status": "connected",
            "router_connected": True,
            "PON_loss_of_signal": False,
            "PON_onu_state": "O5",
            "WAN_connected": True,
        },
    }

    assert await coordinator.async_reboot_router() is False

    assert "PON_loss_of_signal" not in coordinator.data["router_info"]
    assert "PON_onu_state" not in coordinator.data["router_info"]
    assert "WAN_connected" not in coordinator.data["router_info"]


def test_enrich_topology_prefers_legacy_when_mesh_is_smaller(mock_hass) -> None:
    """Partial mesh data should not replace the fuller legacy scan."""
    coordinator = _make_coordinator(mock_hass, _entry(), _client())
    legacy_devices = [{"MACAddress": "AA", "Port": "SSID1"}]
    topo_devices = []

    assert coordinator._enrich_topology(topo_devices, legacy_devices) == legacy_devices


def test_enrich_topology_merges_ports_and_ssids(mock_hass) -> None:
    """Mesh results should inherit missing legacy metadata by MAC and access type."""
    coordinator = _make_coordinator(mock_hass, _entry(), _client())
    legacy_devices = [
        {
            "MACAddress": "AA",
            "Port": "SSID1",
            "ConnectTime": "2026-01-01T10:00:00",
            "LinkTime": "44",
        }
    ]
    topo_devices = [
        {"MACAddress": "AA", "_AccessType": "1", "Port": ""},
        {"MACAddress": "BB", "_AccessType": "1", "Port": ""},
    ]

    merged = coordinator._enrich_topology(topo_devices, legacy_devices)

    assert merged[0]["Port"] == "SSID1"
    assert merged[0]["ConnectTime"] == "2026-01-01T10:00:00"
    assert merged[0]["LinkTime"] == "44"
    assert merged[1]["Port"] == "SSID1"


@pytest.mark.asyncio
async def test_async_update_data_returns_cached_paused_state(mock_hass) -> None:
    """Paused scans should expose cached devices without touching the router."""
    client = _client()
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator._paused = True
    coordinator._device_cache = {"AA": {"name": "Phone", "active": False}}

    result = await coordinator._async_update_data()

    assert result == {
        "devices": {"AA": {"name": "Phone", "active": False}},
        "router_info": {
            "host": "192.168.1.1",
            "model": "F6640",
            "status": "paused",
        },
    }
    client.login.assert_not_called()


@pytest.mark.asyncio
async def test_async_update_data_legacy_path_uses_cache_on_failure(mock_hass) -> None:
    """Recent cached devices should survive a login failure."""
    client = _client(login=Mock(return_value=False))
    coordinator = _make_coordinator(mock_hass, _entry(), client)
    coordinator._device_cache = {"AA": {"name": "Phone", "active": False}}
    coordinator._last_successful_update = datetime.now()

    result = await coordinator._async_update_data()

    assert coordinator.available is False
    assert result["devices"] == {"AA": {"name": "Phone", "active": False}}
    assert result["router_info"]["status"] == "unavailable"
    client.logout.assert_called_once()


@pytest.mark.asyncio
async def test_async_update_data_legacy_path_enriches_topology(mock_hass) -> None:
    """The legacy fetch path should merge router, WAN, and mesh data."""
    client = _client(
        get_devices_response=Mock(
            return_value=[
                {
                    "HostName": "Phone",
                    "IPAddress": "10.0.0.2",
                    "MACAddress": "AA:BB",
                    "Active": True,
                    "NetworkType": "WLAN",
                    "Port": "SSID1",
                }
            ]
        ),
        get_wan_status=Mock(return_value={"WAN_connected": True}),
        get_router_details=Mock(return_value={"ModelName": "F6600P"}),
        _try_topology=Mock(
            return_value=[
                {
                    "HostName": "Phone",
                    "IPAddress": "10.0.0.2",
                    "MACAddress": "AA:BB",
                    "Active": True,
                    "NetworkType": "WLAN",
                    "Port": "",
                    "_AccessType": "1",
                }
            ]
        ),
    )
    coordinator = _make_coordinator(
        mock_hass, _entry(options={CONF_MESH_TOPOLOGY: True}), client
    )

    result = await coordinator._async_update_data()

    assert coordinator.available is True
    assert result["devices"]["AA:BB"]["port"] == "SSID1"
    assert result["router_info"]["status"] == "connected"
    assert result["router_info"]["WAN_connected"] is True
    assert result["router_info"]["ModelName"] == "F6600P"
    assert client.logout.called


@pytest.mark.asyncio
async def test_async_update_data_fetches_optics_even_when_wan_query_is_empty(
    mock_hass,
) -> None:
    """Optical sensors should not depend on WAN status returning PON fields."""
    client = _client(
        get_devices_response=Mock(return_value=[]),
        get_wan_status=Mock(return_value={}),
        get_pon_optical_info=Mock(
            return_value={
                "PON_onu_state": "O5",
                "PON_rx_power_dbm": -25.376,
                "PON_tx_power_dbm": 2.7482,
                "PON_supply_voltage_mv": 3244.0,
                "PON_bias_current_ma": 13.75,
                "PON_temperature_c": 49.714,
            }
        ),
        get_router_details=Mock(return_value={}),
    )
    coordinator = _make_coordinator(mock_hass, _entry(), client)

    result = await coordinator._async_update_data()

    assert result["router_info"]["PON_onu_state"] == "O5"
    assert result["router_info"]["PON_rx_power_dbm"] == -25.376
    assert result["router_info"]["PON_tx_power_dbm"] == 2.7482


@pytest.mark.asyncio
async def test_async_update_data_marks_fiber_connected_from_o5_when_los_missing(
    mock_hass,
) -> None:
    """GPON-style PON data should still show fiber up without a LOS node."""
    client = _client(
        get_devices_response=Mock(return_value=[]),
        get_wan_status=Mock(return_value={"PON_onu_state": "O5"}),
        get_router_details=Mock(return_value={}),
    )
    coordinator = _make_coordinator(mock_hass, _entry(), client)

    result = await coordinator._async_update_data()

    assert result["router_info"]["fiber_connected"] is True


@pytest.mark.asyncio
async def test_async_update_data_exposes_f670l_internet_state_from_wan_status(
    mock_hass,
) -> None:
    """F670L should suppress Internet even if WAN status reports a boolean."""
    client = _client(
        model="F670L",
        get_devices_response=Mock(return_value=[]),
        get_wan_status=Mock(return_value={"WAN_connected": True}),
        get_router_details=Mock(return_value={}),
    )
    coordinator = _make_coordinator(mock_hass, _entry(), client)

    result = await coordinator._async_update_data()

    assert result["router_info"]["internet_connected"] is None


@pytest.mark.asyncio
async def test_async_update_data_keeps_f670l_optical_state(mock_hass) -> None:
    """F670L should still expose PON-derived fiber state while hiding Internet."""
    client = _client(
        model="F670L",
        get_devices_response=Mock(return_value=[]),
        get_wan_status=Mock(return_value={"PON_onu_state": "O5"}),
        get_router_details=Mock(return_value={}),
    )
    coordinator = _make_coordinator(mock_hass, _entry(), client)

    result = await coordinator._async_update_data()

    assert result["router_info"]["fiber_connected"] is True
    assert result["router_info"]["internet_connected"] is None


@pytest.mark.asyncio
async def test_async_update_data_reuse_path_reauthenticates_stale_session(
    mock_hass,
) -> None:
    """Old cached sessions should be refreshed before polling."""
    client = _client(
        login=Mock(return_value=True),
        get_devices_response=Mock(
            return_value=[
                {
                    "HostName": "Phone",
                    "IPAddress": "10.0.0.2",
                    "MACAddress": "AA:BB",
                    "Active": True,
                    "NetworkType": "WLAN",
                }
            ]
        ),
    )
    client.login_data = {"ok": 1}
    client.session = object()
    coordinator = _make_coordinator(
        mock_hass, _entry(options={CONF_SESSION_REUSE: True}), client
    )
    coordinator._last_login_at = datetime.now() - SESSION_MAX_AGE - timedelta(seconds=1)

    result = await coordinator._async_update_data()

    assert result["router_info"]["status"] == "connected"
    assert client.logout.called
    client.login.assert_called_once()


@pytest.mark.asyncio
async def test_async_update_data_reuse_path_retries_empty_reused_sessions(
    mock_hass,
) -> None:
    """An empty reused-session response should trigger a one-time reauth."""
    client = _client(
        login=Mock(return_value=True),
        get_devices_response=Mock(
            side_effect=[
                [],
                [
                    {
                        "HostName": "Phone",
                        "IPAddress": "10.0.0.2",
                        "MACAddress": "AA:BB",
                        "Active": True,
                        "NetworkType": "WLAN",
                    }
                ],
            ]
        ),
    )
    client.login_data = {"ok": 1}
    client.session = object()
    coordinator = _make_coordinator(
        mock_hass, _entry(options={CONF_SESSION_REUSE: True}), client
    )
    coordinator._last_login_at = datetime.now()

    result = await coordinator._async_update_data()

    assert result["devices"]["AA:BB"]["name"] == "Phone"
    assert client.login.call_count == 1
    assert client.logout.called


@pytest.mark.asyncio
async def test_async_update_data_reuse_path_returns_unavailable_after_retry_failure(
    mock_hass,
) -> None:
    """Two failed reuse attempts should clear the session and mark unavailable."""
    client = _client(
        login=Mock(return_value=False),
        get_devices_response=Mock(return_value=[]),
    )
    client.login_data = {"ok": 1}
    client.session = object()
    coordinator = _make_coordinator(
        mock_hass, _entry(options={CONF_SESSION_REUSE: True}), client
    )
    coordinator._last_login_at = datetime.now()

    result = await coordinator._async_update_data()

    assert result["router_info"]["status"] == "unavailable"
    assert coordinator.available is False
    assert client.logout.call_count >= 1


@pytest.mark.asyncio
async def test_async_update_data_tracks_los_events_and_durations(mock_hass) -> None:
    """LOS transitions should fire events and keep outage timing metadata."""
    devices = [
        {
            "HostName": "Phone",
            "IPAddress": "10.0.0.2",
            "MACAddress": "AA:BB",
            "Active": True,
            "NetworkType": "WLAN",
        }
    ]
    client = _client(
        get_devices_response=Mock(return_value=devices),
        get_wan_status=Mock(
            side_effect=[
                {
                    "PON_loss_of_signal": False,
                    "PON_onu_state": "O5",
                    "PON_registration_status": 5,
                },
                {
                    "PON_loss_of_signal": True,
                    "PON_onu_state": "O2",
                    "PON_registration_status": 2,
                },
                {
                    "PON_loss_of_signal": False,
                    "PON_onu_state": "O5",
                    "PON_registration_status": 5,
                },
            ]
        ),
    )
    coordinator = _make_coordinator(mock_hass, _entry(), client)

    with patch("custom_components.zte_tracker.coordinator.datetime") as fake_datetime:
        fake_datetime.now.side_effect = [
            datetime(2026, 1, 1, 10, 0, 0),
            datetime(2026, 1, 1, 10, 0, 10),
            datetime(2026, 1, 1, 10, 0, 20),
            datetime(2026, 1, 1, 10, 0, 25),
            datetime(2026, 1, 1, 10, 0, 40),
            datetime(2026, 1, 1, 10, 0, 45),
        ]

        first = await coordinator._async_update_data()
        second = await coordinator._async_update_data()
        third = await coordinator._async_update_data()

    assert "PON_los_since" not in first["router_info"]
    assert second["router_info"]["PON_los_since"] == "2026-01-01T10:00:20"
    assert second["router_info"]["PON_los_duration_seconds"] == 5
    assert third["router_info"]["PON_last_outage_seconds"] == 25
    assert third["router_info"]["PON_last_recovery_at"] == "2026-01-01T10:00:45"

    fired = mock_hass.bus.async_fire.call_args_list
    assert len(fired) == 4
    assert fired[0].args[0] == EVENT_LOS_STATE_CHANGED
    assert fired[0].args[1]["los"] is True
    assert fired[1].args[0] == EVENT_LOS_DROPPED
    assert fired[1].args[1]["los"] is True
    assert fired[2].args[0] == EVENT_LOS_STATE_CHANGED
    assert fired[2].args[1]["los"] is False
    assert fired[2].args[1]["outage_duration_seconds"] == 25
    assert fired[3].args[0] == EVENT_LOS_RECOVERED
    assert fired[3].args[1]["los"] is False
    assert fired[3].args[1]["outage_duration_seconds"] == 25


def test_legacy_get_scanner_and_control_helpers(mock_hass) -> None:
    """Legacy scanner lookup should return the shared scanner instance."""
    scanner = zteDeviceScanner(
        mock_hass, _client(get_models=Mock(return_value=["F6640"]))
    )
    mock_hass.data = {DOMAIN: {"scanner": scanner}}
    assert get_scanner(mock_hass, {}) is scanner

    scanner.pause()
    assert scanner.scanning is False
    scanner.resume()
    assert scanner.scanning is True


def test_legacy_scanner_handles_success_and_failures(mock_hass) -> None:
    """The legacy scanner should track active devices and safe fallbacks."""
    client = _client(
        get_models=Mock(return_value=["F6640"]),
        get_devices_response=Mock(
            return_value=[
                {
                    "HostName": "Phone",
                    "IPAddress": "10.0.0.2",
                    "MACAddress": "AA:BB",
                    "Active": True,
                    "IconType": "smartphone",
                },
                {
                    "HostName": "Offline",
                    "IPAddress": "10.0.0.3",
                    "MACAddress": "CC:DD",
                    "Active": False,
                },
            ]
        ),
    )
    scanner = zteDeviceScanner(mock_hass, client)

    assert scanner.scan_devices() == ["AA:BB"]
    assert scanner.get_device_name("AA:BB") == "Phone"
    assert scanner.get_device_name("ZZ:ZZ") is None

    scanner.status = "paused"
    assert scanner._get_data() == []

    scanner.status = "on"
    client.login.return_value = False
    assert scanner.scan_devices() == []

    client.login.side_effect = RuntimeError("boom")
    assert scanner._get_data() == []
    assert client.logout.called


def test_scan_interval_defaults_to_adaptive_polling(mock_hass) -> None:
    """Without the option the coordinator keeps adapting its interval."""
    coordinator = ZteDataCoordinator(_hass(mock_hass), _entry())

    coordinator._adjust_update_interval(3)

    assert coordinator.update_interval == FAST_UPDATE_INTERVAL


def test_fixed_scan_interval_is_never_adapted(mock_hass) -> None:
    """A configured interval wins over the 30/60/120 s adaptive logic."""
    coordinator = ZteDataCoordinator(
        _hass(mock_hass), _entry(options={CONF_SCAN_INTERVAL: 15})
    )
    assert coordinator.update_interval == timedelta(seconds=15)

    for count in (1, 1, 1, 1, 1, 1, 1, 5):
        coordinator._adjust_update_interval(count)

    assert coordinator.update_interval == timedelta(seconds=15)


def test_set_scan_interval_switches_at_runtime(mock_hass) -> None:
    """The options listener can change the interval without a reload."""
    coordinator = ZteDataCoordinator(_hass(mock_hass), _entry())

    coordinator.set_scan_interval(20)
    assert coordinator.update_interval == timedelta(seconds=20)

    coordinator.set_scan_interval(0)
    coordinator._adjust_update_interval(3)
    assert coordinator.update_interval == FAST_UPDATE_INTERVAL


def test_adaptive_fast_uses_shorter_steps(mock_hass) -> None:
    """The fast preset adapts between 10, 30 and 60 seconds."""
    coordinator = ZteDataCoordinator(
        _hass(mock_hass), _entry(options={CONF_SCAN_INTERVAL: ADAPTIVE_FAST})
    )
    assert coordinator.update_interval == timedelta(seconds=30)

    coordinator._adjust_update_interval(3)
    assert coordinator.update_interval == timedelta(seconds=10)

    for _ in range(7):
        coordinator._adjust_update_interval(3)
    assert coordinator.update_interval == timedelta(seconds=60)

    coordinator.set_scan_interval(0)
    coordinator._adjust_update_interval(5)
    assert coordinator.update_interval == FAST_UPDATE_INTERVAL


def test_settings_summary_reports_mode_and_interval(mock_hass) -> None:
    """Diagnostics and bundles read the effective refresh settings."""
    coordinator = ZteDataCoordinator(_hass(mock_hass), _entry(options={}))
    summary = coordinator.settings_summary()
    assert summary["poll_mode"] == "adaptive_balanced"
    assert summary["adaptive_steps_seconds"] == [30, 60, 120]
    assert summary["poll_interval_seconds"] == 60
    assert summary["join_refresh_running"] is False

    coordinator.set_scan_interval(ADAPTIVE_FAST)
    assert coordinator.settings_summary()["poll_mode"] == "adaptive_fast"
    coordinator.set_scan_interval(ADAPTIVE_RELAXED)
    assert coordinator.settings_summary()["poll_mode"] == "adaptive_relaxed"

    coordinator.set_scan_interval(45)
    summary = coordinator.settings_summary()
    assert summary["poll_mode"] == "fixed"
    assert summary["adaptive_steps_seconds"] is None
    assert summary["poll_interval_seconds"] == 45


def test_adaptive_relaxed_uses_longer_steps(mock_hass) -> None:
    """The relaxed preset adapts between 60, 120 and 300 seconds."""
    coordinator = ZteDataCoordinator(
        _hass(mock_hass), _entry(options={CONF_SCAN_INTERVAL: ADAPTIVE_RELAXED})
    )
    assert coordinator.update_interval == timedelta(seconds=120)

    coordinator._adjust_update_interval(3)
    assert coordinator.update_interval == timedelta(seconds=60)

    for _ in range(7):
        coordinator._adjust_update_interval(3)
    assert coordinator.update_interval == timedelta(seconds=300)


def test_is_device_active_matches_mac_case_insensitively(mock_hass) -> None:
    """Only a device the router lists as active counts as connected."""
    coordinator = ZteDataCoordinator(_hass(mock_hass), _entry())
    coordinator.data = {
        "devices": {
            "AA:BB:CC:DD:EE:01": {"active": True},
            "AA:BB:CC:DD:EE:02": {"active": False},
        }
    }

    assert coordinator.is_device_active("aa:bb:cc:dd:ee:01")
    assert not coordinator.is_device_active("aa:bb:cc:dd:ee:02")
    assert not coordinator.is_device_active("aa:bb:cc:dd:ee:03")
    coordinator.data = None
    assert not coordinator.is_device_active("aa:bb:cc:dd:ee:01")


def test_unchanged_scan_interval_keeps_adaptive_progress(mock_hass) -> None:
    """Saving unrelated options must not drop a settled install to a faster tier."""
    coordinator = ZteDataCoordinator(_hass(mock_hass), _entry())
    for _ in range(7):
        coordinator._adjust_update_interval(3)
    settled = coordinator.update_interval

    coordinator.set_scan_interval(0)
    assert coordinator.update_interval == settled
    assert coordinator._stable_count > 5

    coordinator.set_scan_interval(ADAPTIVE_FAST)
    assert coordinator._stable_count == 0
