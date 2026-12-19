import asyncio
import logging

import requests
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import device_registry as dr
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.components.network import async_get_source_ip

from pathlib import Path

from .const import (
    DOMAIN,
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    CONF_ENTITY_ITEMS,
    CONF_ENTITY_KNOWN_SUPPORTED,
    CONF_INTEGRATION_PROFILE,
    CONF_LEGACY_FULL_INSTALL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    ALARM_SERVER_PATH,
    CONF_SET_ALARM_SERVER,
    CONF_ALARM_SERVER_HOST,
    CONF_VERIFY_SSL,
    RTSP_PORT_FORCED,
    ISAPI_BOOT_RETRY_DELAYS,
    PROFILE_ADVANCED,
)
from .api import HikvisionISAPI, AuthenticationError
from .coordinator import HikvisionDataUpdateCoordinator
from .device_helpers import build_configuration_url, build_primary_device_info
from .entity_profiles import entry_needs_advanced_profile_heal
from .notifications import CameraWebhookView

_LOGGER = logging.getLogger(__name__)

_INTEGRATION_DIR = Path(__file__).resolve().parent

_BASE_PLATFORMS = [
    "sensor",
    "select",
    "number",
    "media_player",
    "binary_sensor",
    "camera",
    "button",
    "switch",
    "siren",
]


# Checked once at import (imports run in the executor, not the event loop).
_HAS_UPDATE_PLATFORM = (_INTEGRATION_DIR / "update.py").is_file()


def _entry_platforms() -> list[str]:
    """Platforms to load; skip update if update.py missing (partial HACS install)."""
    platforms = list(_BASE_PLATFORMS)
    if _HAS_UPDATE_PLATFORM:
        platforms.append("update")
    else:
        _LOGGER.warning(
            "update.py is missing from %s — firmware update entity disabled. "
            "Re-download the integration in HACS (Redownload) to restore it.",
            _INTEGRATION_DIR,
        )
    return platforms


def legacy_major_version_minor(version: int) -> int:
    """Unused helper kept for tests; majors now match CONFIG_ENTRY_VERSION."""
    return CONFIG_ENTRY_MINOR_VERSION


@callback
def async_heal_legacy_entry_versions(hass: HomeAssistant) -> None:
    """Clamp any future-major entries down to the current handler version.

    Dig builds stored majors 2/3; CONFIG_ENTRY_VERSION is 3 so those load
    without rewriting. This only runs if an entry somehow exceeds that.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.version <= CONFIG_ENTRY_VERSION:
            continue
        _LOGGER.warning(
            "Config entry %s was stored with version %s; rewriting to %s.%s",
            entry.title,
            entry.version,
            CONFIG_ENTRY_VERSION,
            CONFIG_ENTRY_MINOR_VERSION,
        )
        hass.config_entries.async_update_entry(
            entry,
            version=CONFIG_ENTRY_VERSION,
            minor_version=CONFIG_ENTRY_MINOR_VERSION,
        )


async def async_setup(hass: HomeAssistant, config: dict):
    async_heal_legacy_entry_versions(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate older majors/minors up to CONFIG_ENTRY_VERSION.

    Dig builds used major 2 (profile) and 3 (entity picker). Handler VERSION is
    3 so those entries load. Entries still on major 1 (with minor 1-3) are
    brought up here.
    """
    if config_entry.version > CONFIG_ENTRY_VERSION:
        return False

    data = dict(config_entry.data)
    version = config_entry.version
    minor = config_entry.minor_version
    changed = False

    # Additive keys introduced across majors 1→3 / minors 1→3.
    if version < 2 or (version == 1 and minor < 2):
        if CONF_INTEGRATION_PROFILE not in data:
            data[CONF_INTEGRATION_PROFILE] = PROFILE_ADVANCED
            changed = True

    if version < 3 or (version == 1 and minor < 3):
        if not isinstance(data.get(CONF_ENTITY_ITEMS), dict):
            data[CONF_LEGACY_FULL_INSTALL] = True
            data.setdefault(CONF_INTEGRATION_PROFILE, PROFILE_ADVANCED)
            changed = True

    if version != CONFIG_ENTRY_VERSION or minor != CONFIG_ENTRY_MINOR_VERSION:
        version = CONFIG_ENTRY_VERSION
        minor = CONFIG_ENTRY_MINOR_VERSION
        changed = True

    if changed:
        hass.config_entries.async_update_entry(
            config_entry,
            data=data,
            version=version,
            minor_version=minor,
        )
    return True


async def _discover_isapi_capabilities(
    hass: HomeAssistant, api: HikvisionISAPI, host: str
) -> tuple[dict, list]:
    """Run feature + event discovery, retrying when ISAPI returns transient boot errors."""
    detected_features: dict = {}
    supported_events: list = []
    attempts = (0,) + ISAPI_BOOT_RETRY_DELAYS

    for attempt, delay in enumerate(attempts):
        if delay:
            _LOGGER.info(
                "ISAPI returned transient errors on %s; retrying discovery in %ss (%d/%d)",
                host,
                delay,
                attempt + 1,
                len(attempts),
            )
            await asyncio.sleep(delay)

        api.isapi_boot_unstable = False

        try:
            detected_features = await hass.async_add_executor_job(api.detect_features)
            api.detected_features = detected_features
            if not detected_features:
                _LOGGER.warning(
                    "Feature detection returned empty on %s (attempt %d/%d)",
                    host,
                    attempt + 1,
                    len(attempts),
                )
        except Exception as err:
            _LOGGER.error(
                "Feature detection failed on %s (attempt %d/%d): %s",
                host,
                attempt + 1,
                len(attempts),
                err,
            )
            detected_features = {}
            api.detected_features = detected_features
            api.isapi_boot_unstable = True

        supported_events = []
        if hasattr(api, "get_supported_events"):
            try:
                supported_events = await hass.async_add_executor_job(api.get_supported_events)
                api.supported_events = supported_events
            except Exception as err:
                _LOGGER.warning(
                    "Failed to get supported events on %s (attempt %d/%d): %s",
                    host,
                    attempt + 1,
                    len(attempts),
                    err,
                )
                api.isapi_boot_unstable = True

        if not api.isapi_boot_unstable:
            break
        if detected_features or supported_events:
            # Feature/event data recovered despite partial probe failures (common on G2).
            api.isapi_boot_unstable = False
            break
    else:
        _LOGGER.warning(
            "ISAPI discovery on %s still hit transient errors after %d attempts; "
            "only confirmed capabilities will be exposed",
            host,
            len(attempts),
        )

    return detected_features, supported_events


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    _LOGGER.info("=== HIKVISION ISAPI: Setting up integration for %s ===", entry.data.get("host", "unknown"))
    hass.data.setdefault(DOMAIN, {})

    # Repair Basic profile left with Advanced leftovers (bad reauth/reconfigure).
    # Updating data here does not recurse setup; entities load with the healed profile.
    if entry_needs_advanced_profile_heal(entry):
        healed = {**entry.data, CONF_INTEGRATION_PROFILE: PROFILE_ADVANCED}
        hass.config_entries.async_update_entry(entry, data=healed)
        _LOGGER.warning(
            "Healed %s back to Advanced profile (Basic was set while Advanced "
            "entity preferences were still stored)",
            entry.data.get("host"),
        )
    
    # Get device info and create device
    host = entry.data["host"]
    username = entry.data["username"]
    password = entry.data["password"]
    update_interval = entry.data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
    verify_ssl = entry.data.get(CONF_VERIFY_SSL, True)
    rtsp_port_forced = entry.data.get(RTSP_PORT_FORCED)
    
    api = HikvisionISAPI(host, username, password, verify_ssl=verify_ssl, rtsp_port_forced=rtsp_port_forced)
    
    # Fetch device info - validate connection and credentials
    try:
        device_info = await hass.async_add_executor_job(api.get_device_info)
        if not device_info:
            raise ConfigEntryNotReady(
                f"Connected to {host} but received no device information. "
                f"Confirm ISAPI is enabled on the camera and try again."
            )
        
        # Store device info in API instance
        api.device_info = device_info
        
        # Get capabilities and discover cameras
        capabilities = await hass.async_add_executor_job(api.get_capabilities)
        api.capabilities = capabilities
        cameras = await hass.async_add_executor_job(api.get_cameras)
        api.cameras = cameras
        
        detected_features, supported_events = await _discover_isapi_capabilities(
            hass, api, host
        )
        
        _LOGGER.info("Discovered %d camera(s) on %s (NVR: %s), %d supported events", 
                    len(cameras), host, capabilities.get("is_nvr", False), len(supported_events))
    except AuthenticationError as err:
        _LOGGER.error("Authentication failed for %s: %s", host, err)
        raise ConfigEntryAuthFailed(
            f"Authentication failed for {host}. Open the integration and use "
            f"Re-authenticate to enter the password set on the camera after reset "
            f"(username is case-sensitive, e.g. 'admin' not 'Admin')."
        ) from err
    except requests.exceptions.SSLError as err:
        _LOGGER.error("SSL verification failed for %s: %s", host, err)
        raise ConfigEntryNotReady(
            f"SSL verification failed for {host}. Reconfigure the integration and "
            f"disable 'Verify SSL certificate' if the camera uses HTTP."
        ) from err
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as err:
        _LOGGER.error("Cannot reach %s: %s", host, err)
        raise ConfigEntryNotReady(
            f"Cannot reach {host}. Check the camera is online, on the same network, "
            f"and ISAPI is enabled (camera may still be booting after restore)."
        ) from err
    except Exception as err:
        _LOGGER.error("Failed to set up %s: %s", host, err)
        raise ConfigEntryNotReady(
            f"Failed to set up {host}: {err}"
        ) from err
    
    device_registry = dr.async_get(hass)
    
    # Build identifiers - use serial number as primary, fallback to host
    serial_number = device_info.get("serialNumber")
    if serial_number:
        identifiers = {(DOMAIN, serial_number)}
        nvr_device_identifier = serial_number  # For via_device on NVR cameras
    else:
        identifiers = {(DOMAIN, host)}
        nvr_device_identifier = host  # For via_device on NVR cameras
    
    if mac_address := device_info.get("macAddress"):
        # Add MAC address identifier for registry linking with other local integrations
        identifiers.add(("mac", mac_address.lower()))
    
    # Build connections - MAC address for display in device info
    connections = set()
    if mac_address := device_info.get("macAddress"):
        connections.add((dr.CONNECTION_NETWORK_MAC, mac_address.lower()))
    
    # Only include hardware version if it's meaningful (not "0x0" or empty)
    hw_version = device_info.get("hardwareVersion")
    if hw_version in ("0x0", "0", "", None):
        hw_version = None
    
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=identifiers,
        connections=connections,
        configuration_url=build_configuration_url(host),
        manufacturer=device_info.get("manufacturer", "Hikvision").title(),
        model=device_info.get("model", "Hikvision Camera"),
        name=device_info.get("deviceName", host),
        sw_version=device_info.get("firmwareVersion"),
        hw_version=hw_version,
    )
    
    # Store data BEFORE creating coordinator (coordinator needs it)
    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "api_lock": asyncio.Lock(),
        "device_info": device_info,
        "capabilities": capabilities,
        "cameras": cameras,
        "supported_events": supported_events,
        "detected_features": detected_features,
        "host": host,
        "nvr_device_identifier": nvr_device_identifier,  # For via_device on NVR cameras
        "ha_device_info": build_primary_device_info(DOMAIN, device_info, host),
        **entry.data
    }
    
    # Create coordinator
    coordinator = HikvisionDataUpdateCoordinator(hass, entry, api, update_interval)
    await coordinator.async_config_entry_first_refresh()
    
    # Store coordinator in data
    hass.data[DOMAIN][entry.entry_id]["coordinator"] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, _entry_platforms())

    # Only register notification view once if multiple instances
    if get_first_instance_unique_id(hass) == entry.unique_id:
        view = CameraWebhookView(hass)
        hass.http.register_view(view)
        _LOGGER.info("=== HIKVISION ISAPI: Registered notification webhook at: %s ===", view.url)
    else:
        _LOGGER.info("=== HIKVISION ISAPI: Using existing webhook (not first instance) ===")

    # Set alarm server if enabled (background — don't block setup)
    if entry.data.get(CONF_SET_ALARM_SERVER, True):
        async def _configure_alarm_server() -> None:
            alarm_server_host = entry.data.get(CONF_ALARM_SERVER_HOST)
            if not alarm_server_host:
                local_ip = await async_get_source_ip(hass)
                alarm_server_host = f"http://{local_ip}:8123"
            try:
                actual_path = await hass.async_add_executor_job(
                    api.set_alarm_server, alarm_server_host, ALARM_SERVER_PATH
                )
                if actual_path:
                    _LOGGER.info("=== HIKVISION ISAPI: Successfully configured notification host on camera (path: %s) ===", actual_path)
                    if actual_path != ALARM_SERVER_PATH:
                        _LOGGER.info("=== HIKVISION ISAPI: Using existing notification path: %s ===", actual_path)
                    try:
                        await hass.async_add_executor_job(
                            api.ensure_http_alarm_notifications_for_events,
                            None,
                        )
                    except Exception as notify_err:
                        _LOGGER.warning(
                            "=== HIKVISION ISAPI: Could not enable Surveillance Center on event triggers: %s ===",
                            notify_err,
                        )
                else:
                    _LOGGER.warning("=== HIKVISION ISAPI: Failed to configure notification host on camera ===")
            except Exception as e:
                _LOGGER.error("=== HIKVISION ISAPI: Error configuring notification host: %s ===", e)

        hass.async_create_task(_configure_alarm_server())

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    # Don't reset alarm server on unload - leave it configured
    # This prevents the camera from being reset to "/" which breaks notifications
    
    await hass.config_entries.async_unload_platforms(entry, _entry_platforms())
    hass.data[DOMAIN].pop(entry.entry_id, None)
    # Invalidate the shared firmware-archive cache so reloading the integration
    # forces a fresh fetch (it's keyed under DOMAIN, not the entry, so it would
    # otherwise survive a reload and keep serving stale firmware info).
    fw_cache = hass.data.get(DOMAIN, {}).get("_firmware_archive_cache")
    if fw_cache is not None:
        fw_cache["bundle"] = None
        fw_cache["fetched_at"] = 0.0
    return True


def get_first_instance_unique_id(hass: HomeAssistant) -> str:
    """Get entry unique_id for first instance of integration."""
    entries = [entry for entry in hass.config_entries.async_entries(DOMAIN) if not entry.disabled_by]
    if entries:
        return entries[0].unique_id
    return ""
