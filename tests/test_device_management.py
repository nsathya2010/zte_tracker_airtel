"""Device policy tests using Home Assistant's real platforms and registries."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.zte_tracker.const import CONF_REGISTER_NEW_DEVICES, DOMAIN
from custom_components.zte_tracker.device_management import normalize_mac

MAC = "AA:BB:CC:DD:EE:FF"
OTHER_MAC = "11:22:33:44:55:66"


@pytest_asyncio.fixture
async def router(hass, enable_custom_integrations):
    """Load the real integration with router HTTP calls replaced."""
    client = SimpleNamespace(
        host="192.168.1.1", model="F6640", username="admin",
        base_url="http://192.168.1.1", paths={}, mesh_topology=False,
        query_wan_status=True, query_router_details=True,
        statusmsg="OK", login_data=None, session=None,
        login=Mock(return_value=True), logout=Mock(),
        get_devices_response=Mock(return_value=[{
            "MACAddress": MAC, "HostName": "Phone",
            "IPAddress": "10.0.0.2", "Active": True,
        }]),
        get_wan_status=Mock(return_value={}),
        get_router_details=Mock(return_value={}),
    )
    entry = MockConfigEntry(
        domain=DOMAIN, title="Router", entry_id="management-router",
        data={"host": client.host, "model": client.model,
              "username": "admin", "password": "test"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.zte_tracker.coordinator.zteClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield SimpleNamespace(
            hass=hass, entry=entry, client=client,
            coordinator=hass.data[DOMAIN][entry.entry_id],
            entities=er.async_get(hass), devices=dr.async_get(hass),
        )
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _tracker(router, mac=MAC):
    return next((
        entity for entity in router.entities.entities.values()
        if entity.platform == DOMAIN and entity.domain == "device_tracker"
        and normalize_mac(entity.unique_id) == normalize_mac(mac)
    ), None)


async def _poll(router):
    data = await router.coordinator._async_update_data()
    router.coordinator.async_set_updated_data(data)
    await router.hass.async_block_till_done()


@pytest.mark.asyncio
async def test_delete_is_permanent_and_cleans_owned_entities(router):
    entity = _tracker(router)
    assert entity is not None
    device_id = entity.device_id
    extra = router.entities.async_get_or_create(
        "sensor", DOMAIN, "phone_metric",
        config_entry=router.entry, device_id=device_id,
    )
    manager = router.coordinator.device_management
    await manager.async_manage(MAC.lower(), "delete")
    await router.hass.async_block_till_done()
    assert router.entities.async_get(entity.entity_id) is None
    assert router.entities.async_get(extra.entity_id) is None
    assert router.devices.async_get(device_id) is None
    assert router.hass.states.get(entity.entity_id) is None
    assert not router.coordinator._device_cache
    assert MAC not in router.coordinator.data["devices"]
    await _poll(router)
    assert _tracker(router) is None
    assert manager.devices() == {}
    assert await router.hass.config_entries.async_reload(router.entry.entry_id)
    await router.hass.async_block_till_done()
    router.coordinator = router.hass.data[DOMAIN][router.entry.entry_id]
    assert router.coordinator.device_management.is_blocked(MAC)
    assert _tracker(router) is None


@pytest.mark.asyncio
async def test_ignore_survives_reload_reconnect_and_can_be_undone(router):
    manager = router.coordinator.device_management
    await manager.async_manage(MAC, "ignore")
    await router.hass.async_block_till_done()
    assert _tracker(router) is None
    assert await router.hass.config_entries.async_reload(router.entry.entry_id)
    await router.hass.async_block_till_done()
    router.coordinator = router.hass.data[DOMAIN][router.entry.entry_id]
    manager = router.coordinator.device_management
    assert manager.devices()[normalize_mac(MAC)]["status"] == "Ignored"
    router.client.get_devices_response.return_value = []
    await _poll(router)
    assert manager.devices()[normalize_mac(MAC)]["active"] is False
    router.client.get_devices_response.return_value = [{
        "MACAddress": MAC.lower().replace(":", "-"), "HostName": "Phone",
        "IPAddress": "10.0.0.3", "Active": True,
    }]
    await _poll(router)
    assert _tracker(router) is None
    await manager.async_manage(MAC, "unignore")
    await _poll(router)
    entity = _tracker(router)
    assert entity is not None
    assert router.hass.states.get(entity.entity_id).state == "home"
    await _poll(router)
    assert len(manager.registered_trackers()) == 1


@pytest.mark.asyncio
async def test_discovery_disabled_keeps_existing_trackers_updating(router):
    entity = _tracker(router)
    router.hass.config_entries.async_update_entry(
        router.entry, options={CONF_REGISTER_NEW_DEVICES: False},
    )
    await router.hass.async_block_till_done()
    assert not router.coordinator.register_new_devices
    router.client.get_devices_response.return_value = [{
        "MACAddress": OTHER_MAC, "HostName": "New", "Active": True,
    }]
    await _poll(router)
    assert router.hass.states.get(entity.entity_id).state == "not_home"
    assert _tracker(router, OTHER_MAC) is None
    router.client.get_devices_response.return_value.append({
        "MACAddress": MAC.lower(), "HostName": "Phone", "Active": True,
    })
    await _poll(router)
    assert router.hass.states.get(entity.entity_id).state == "home"
    assert _tracker(router).unique_id == MAC
    manager = router.coordinator.device_management
    await manager.async_manage(MAC, "ignore")
    await router.hass.async_block_till_done()
    await manager.async_manage(MAC, "unignore")
    await _poll(router)
    assert _tracker(router) is None
    assert await router.hass.config_entries.async_reload(router.entry.entry_id)
    await router.hass.async_block_till_done()
    router.coordinator = router.hass.data[DOMAIN][router.entry.entry_id]
    assert not router.coordinator.register_new_devices
    assert _tracker(router, OTHER_MAC) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("with_foreign_entity", [False, True])
async def test_cleanup_preserves_shared_devices_and_other_integrations(
    router, with_foreign_entity
):
    entity = _tracker(router)
    foreign_entry = MockConfigEntry(domain="other", entry_id="other-entry")
    foreign_entry.add_to_hass(router.hass)
    device = router.devices.async_get_or_create(
        config_entry_id=foreign_entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, MAC)},
        identifiers={("other", "phone")},
    )
    assert device.id == entity.device_id
    if with_foreign_entity:
        foreign_entity = router.entities.async_get_or_create(
            "sensor", "other", "phone_battery",
            config_entry=foreign_entry, device_id=device.id,
        )
    router_device = router.devices.async_get_device(
        identifiers={(DOMAIN, router.entry.entry_id)}
    )
    await router.coordinator.device_management.async_manage(MAC, "delete")
    await router.hass.async_block_till_done()
    assert router.devices.async_get(device.id) is not None
    assert router.devices.async_get(device.id).config_entries == {foreign_entry.entry_id}
    assert router.devices.async_get(router_device.id) is not None
    if with_foreign_entity:
        assert router.entities.async_get(foreign_entity.entity_id) is not None
    assert _tracker(router) is None


@pytest.mark.asyncio
async def test_storage_failure_leaves_registered_device_intact(router):
    entity = _tracker(router)
    manager = router.coordinator.device_management
    with patch.object(manager.store, "async_save", AsyncMock(side_effect=OSError("full"))):
        with pytest.raises(OSError, match="full"):
            await manager.async_manage(MAC, "delete")
    assert not manager.is_blocked(MAC)
    assert router.entities.async_get(entity.entity_id) is not None
    await _poll(router)
    assert router.hass.states.get(entity.entity_id).state == "home"


@pytest.mark.asyncio
async def test_delete_during_queued_discovery_does_not_leave_ghost_entity(router):
    router.client.get_devices_response.return_value.append({
        "MACAddress": OTHER_MAC, "HostName": "New", "Active": True,
    })
    data = await router.coordinator._async_update_data()
    router.coordinator.async_set_updated_data(data)
    await router.coordinator.device_management.async_manage(OTHER_MAC, "delete")
    await router.hass.async_block_till_done()
    await _poll(router)
    assert _tracker(router, OTHER_MAC) is None
    assert not any(
        state.attributes.get("mac_address") == OTHER_MAC
        for state in router.hass.states.async_all("device_tracker")
    )
