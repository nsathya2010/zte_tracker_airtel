"""Persistent discovery policy and entry-scoped registry cleanup."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import CONF_DEVICE_TRACKING, DOMAIN

if TYPE_CHECKING:
    from .coordinator import ZteDataCoordinator


def normalize_mac(mac: str) -> str:
    """Compare router and registry MACs without changing existing unique IDs."""
    return dr.format_mac(mac.strip())


def storage_key(entry_id: str) -> str:
    """Return the entry's private Home Assistant storage key."""
    return f"{DOMAIN}.{entry_id}.devices"


class DeviceManagement:
    """Manage ignored devices and permanent deletion tombstones per router."""

    def __init__(self, coordinator: ZteDataCoordinator) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.entry_id = coordinator.entry.entry_id
        self.store = Store(self.hass, 1, storage_key(self.entry_id))
        self.ignored: dict[str, dict[str, str]] = {}
        self.deleted: set[str] = set()
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Load policy before discovery and finish any interrupted cleanup."""
        data = await self.store.async_load()
        if data is not None:
            self.ignored = {
                normalize_mac(mac): details for mac, details in data["ignored"].items()
            }
            self.deleted = {normalize_mac(mac) for mac in data["deleted"]}
        for mac in self.ignored.keys() | self.deleted:
            self.async_cleanup_registry(mac)
        self.async_apply_tracking_setting()

    def async_apply_tracking_setting(self) -> None:
        """Remove all client registrations when the persistent master gate is off."""
        if self.coordinator.entry.options.get(CONF_DEVICE_TRACKING, True):
            return
        macs = set(self.registered_trackers())
        for device in dr.async_get(self.hass).devices.values():
            if (
                self.entry_id not in device.config_entries
                or (DOMAIN, self.entry_id) in device.identifiers
            ):
                continue
            macs.update(
                normalize_mac(value)
                for kind, value in device.connections
                if kind == dr.CONNECTION_NETWORK_MAC
            )
        for mac in macs:
            self.async_cleanup_registry(mac)

    def is_blocked(self, mac: str) -> bool:
        """Return whether a device must never be registered."""
        if not self.coordinator.entry.options.get(CONF_DEVICE_TRACKING, True):
            return True
        mac = normalize_mac(mac)
        return mac in self.ignored or mac in self.deleted

    def registered_trackers(self) -> dict[str, er.RegistryEntry]:
        """Index this entry's trackers by canonical MAC."""
        return {
            normalize_mac(entity.unique_id): entity
            for entity in er.async_get(self.hass).entities.values()
            if entity.config_entry_id == self.entry_id
            and entity.platform == DOMAIN
            and entity.domain == "device_tracker"
            and entity.unique_id
        }

    def devices(self) -> dict[str, dict[str, Any]]:
        """Return observed, registered-offline and ignored devices for the UI."""
        registered = self.registered_trackers()
        devices = {
            mac: {**details, "active": False}
            for mac, details in self.ignored.items()
        }
        for mac, entity in registered.items():
            devices.setdefault(mac, {"name": entity.name or entity.original_name})
        for mac, details in (self.coordinator.data or {}).get("devices", {}).items():
            devices[normalize_mac(mac)] = dict(details)
        for mac in self.deleted:
            devices.pop(mac, None)
        for mac, details in devices.items():
            details["status"] = (
                "Ignored" if mac in self.ignored
                else "Registered" if mac in registered else "Unregistered"
            )
        return devices

    async def async_manage(self, mac: str, action: str) -> None:
        """Persist policy before removing entities, including during a poll."""
        mac = normalize_mac(mac)
        async with self._lock:
            devices = self.devices()
            if mac not in devices or action not in {"delete", "ignore", "unignore"}:
                raise HomeAssistantError("Unknown device or device action")
            if action == "unignore" and mac not in self.ignored:
                raise HomeAssistantError("Device is not ignored")

            old_ignored, old_deleted = self.ignored, self.deleted
            self.ignored, self.deleted = dict(old_ignored), set(old_deleted)
            if action == "ignore":
                details = devices[mac]
                self.ignored[mac] = {
                    key: details[key] for key in ("name", "ip") if details.get(key)
                }
            elif action == "delete":
                self.ignored.pop(mac, None)
                self.deleted.add(mac)
            else:
                # Keep the registration gate closed until the write succeeds.
                pass

            try:
                saved_ignored = dict(self.ignored)
                if action == "unignore":
                    saved_ignored.pop(mac)
                await self.store.async_save(
                    {"ignored": saved_ignored, "deleted": sorted(self.deleted)}
                )
            except (OSError, HomeAssistantError):
                self.ignored, self.deleted = old_ignored, old_deleted
                raise
            self.ignored = saved_ignored

            if action != "unignore":
                self.coordinator.forget_device(mac)
                self.async_cleanup_registry(mac)
            # Unignore respects the registration switch; no router I/O is needed.
            self.coordinator.async_update_listeners()

    def async_cleanup_registry(self, mac: str) -> None:
        """Remove only our entities; preserve devices shared with other owners."""
        mac = normalize_mac(mac)
        entities = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        owned = [
            entity for entity in entities.entities.values()
            if entity.config_entry_id == self.entry_id and entity.platform == DOMAIN
        ]
        trackers = [
            entity for entity in owned
            if entity.domain == "device_tracker"
            and normalize_mac(entity.unique_id) == mac
        ]
        device_ids = {entity.device_id for entity in trackers if entity.device_id}
        # Also find orphaned child devices left by an interrupted deletion.
        for device in devices.devices.values():
            if self.entry_id not in device.config_entries:
                continue
            if (DOMAIN, self.entry_id) in device.identifiers:
                continue
            if any(
                kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac
                for kind, value in device.connections
            ):
                device_ids.add(device.id)
        router = devices.async_get_device(identifiers={(DOMAIN, self.entry_id)})
        if router:
            device_ids.discard(router.id)
        for entity in owned:
            if entity in trackers or entity.device_id in device_ids:
                entities.async_remove(entity.entity_id)
        for device_id in device_ids:
            device = devices.async_get(device_id)
            if device is None:
                continue
            remaining = [
                entity for entity in entities.entities.values()
                if entity.device_id == device_id
            ]
            if (
                device.config_entries == {self.entry_id}
                and all(domain == DOMAIN for domain, _ in device.identifiers)
                and not remaining
            ):
                devices.async_remove_device(device_id)
            elif (
                device.config_entries - {self.entry_id}
                and not any(e.config_entry_id == self.entry_id for e in remaining)
            ):
                devices.async_update_device(
                    device_id, remove_config_entry_id=self.entry_id
                )
