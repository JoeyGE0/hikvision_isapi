"""Webhook that receives alarm pushes from cameras (Surveillance Center / HTTP host).

Flow for each POST:
  1. pull the EventNotificationAlert XML out of the body (plain XML or multipart)
  2. parse it into a CameraAlert
  3. work out which config entry sent it (MAC first, then source IP)
  4. flip the matching binary sensor and fire ``hikvision_isapi_event``
"""
from __future__ import annotations

from dataclasses import dataclass
import email
import email.policy
from http import HTTPStatus
import ipaddress
import logging
import re
import socket
import time
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from aiohttp import hdrs, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONTENT_TYPE_TEXT_PLAIN, STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.util import slugify

from .const import ALARM_SERVER_PATH, DOMAIN, EVENT_IO, HIKVISION_EVENT, detection_id_for

_LOGGER = logging.getLogger(__name__)

_XML_MIME_TYPES = frozenset({"application/xml", "text/xml"})

# NVR/DVR: alarm channels above this are IP cameras on the recorder's PoE/network ports.
_NVR_IP_CHANNEL_OFFSET = 32

# Hostname -> IP cache for matching alerts by source address (seconds).
_HOST_CACHE_TTL = 300.0

# Throttle "entity not found" warnings when cameras spam events during reboot/upgrade.
_ENTITY_NOT_FOUND_LOG_INTERVAL = 60.0
_last_entity_not_found_log: dict[str, float] = {}

# Self-heal: reload config entry once when webhooks arrive but core entities are missing.
_ENTITY_MISSING_RELOAD_DELAY = 30.0
_ENTITY_MISSING_RELOAD_INTERVAL = 6 * 3600.0
_entity_missing_reload_pending: set[str] = set()
_last_entity_missing_reload: dict[str, float] = {}

# Bare "&" that isn't already an entity; some firmware sends these unescaped.
_BARE_AMPERSAND = re.compile(r"&(?!(?:[A-Za-z]+|#\d+|#x[0-9A-Fa-f]+);)")


class AlertSkipped(Exception):
    """Alert is valid but carries nothing we act on (logged at debug)."""


class AlertRejected(Exception):
    """Body or XML could not be understood."""


class UnknownSender(Exception):
    """No loaded config entry matches the camera that sent the alert."""


@dataclass(slots=True)
class CameraAlert:
    """What we keep from one EventNotificationAlert."""

    event_id: str
    channel_id: int = 0
    io_port_id: int = 0
    mac: str = ""
    serial_number: str | None = None
    region_id: int = 0
    detection_target: str | None = None
    # activeState="inactive": the detection has ended.
    ended: bool = False


# --- XML helpers -------------------------------------------------------------


def _xml_local_name(tag: str) -> str:
    """Tag name with any namespace URI removed."""
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1]


def _xml_text(elem) -> str:
    if elem is None or elem.text is None:
        return ""
    return elem.text.strip()


def _find_direct_child(parent, name: str):
    """First direct child with this tag name and non-empty text, any namespace."""
    for child in parent:
        if _xml_local_name(child.tag) == name and _xml_text(child):
            return child
    return None


def _find_named(parent, name: str):
    """Direct child first, then a descendant. Skips a nested tag when the real one is direct."""
    found = _find_direct_child(parent, name)
    if found is not None:
        return found
    for elem in parent.iter():
        if elem is parent:
            continue
        if _xml_local_name(elem.tag) == name and _xml_text(elem):
            return elem
    return None


def _first_int(parent, *names: str) -> int:
    """Int value of the first tag found (direct children win), else 0."""
    for finder in (_find_direct_child, _find_named):
        for name in names:
            text = _xml_text(finder(parent, name))
            if text:
                return int(text) if text.isdigit() else 0
    return 0


# --- body + alert parsing ----------------------------------------------------


def extract_alert_xml(content_type: str, body: bytes) -> str:
    """Return the alert XML from a camera POST body (plain XML or multipart with a JPEG)."""
    mime = content_type.split(";", 1)[0].strip().lower()

    if mime.startswith("multipart/"):
        # The stdlib MIME parser copes with cameras that leave off the closing boundary.
        message = email.message_from_bytes(
            b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body,
            policy=email.policy.compat32,
        )
        for part in message.walk():
            if part.get_content_type() in _XML_MIME_TYPES:
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        raise AlertRejected(f"multipart body has no XML part ({mime})")

    if mime in _XML_MIME_TYPES or body.lstrip().startswith(b"<"):
        return body.decode("utf-8", errors="replace")

    raise AlertRejected(f"unexpected Content-Type {content_type or '(none)'}")


def parse_alert(xml_text: str) -> CameraAlert | None:
    """Parse EventNotificationAlert XML. None means a detection type we don't handle."""
    try:
        root = ET.fromstring(_BARE_AMPERSAND.sub("&amp;", xml_text))
    except ET.ParseError as err:
        raise AlertRejected(f"invalid XML: {err}") from err

    if _xml_local_name(root.tag) == "EventNotificationAlert":
        alert = root
    else:
        alert = next(
            (el for el in root.iter() if _xml_local_name(el.tag) == "EventNotificationAlert"),
            None,
        )
    if alert is None:
        raise AlertRejected(f"no EventNotificationAlert (root <{_xml_local_name(root.tag)}>)")

    raw_type = _xml_text(_find_named(alert, "eventType")).lower()
    if raw_type in ("", "duration"):
        # Firmware with alert version 2.0 can report the real type inside DurationList.
        relation = _xml_text(_find_named(alert, "relationEvent")).lower()
        if not relation:
            if _find_named(alert, "eventType") is None and _find_named(alert, "DurationList") is None:
                raise AlertRejected("alert has no eventType")
            raise AlertSkipped("duration alert without relationEvent")
        raw_type = relation

    channel_id = _first_int(alert, "dynChannelID", "channelID")
    io_port_id = _first_int(alert, "dynInputIOPortID", "inputIOPortID")

    event_id = detection_id_for(raw_type)
    if event_id is None:
        _LOGGER.warning(
            "Ignoring unsupported event type: %s (channel=%s, io_port=%s). "
            "If this is motion/person/vehicle on a G2 camera, report this eventType string.",
            raw_type,
            channel_id,
            io_port_id,
        )
        return None

    region = _find_named(alert, "DetectionRegionEntry")
    region_id = 0
    target = None
    if region is not None:
        region_id = _first_int(region, "regionID")
        target = _xml_text(_find_named(region, "detectionTarget")) or None

    return CameraAlert(
        event_id=event_id,
        channel_id=channel_id,
        io_port_id=io_port_id,
        mac=_xml_text(_find_named(alert, "macAddress")),
        serial_number=_xml_text(_find_named(alert, "serialNumber")) or None,
        region_id=region_id,
        detection_target=target,
        ended=_xml_text(_find_named(alert, "activeState")).lower() == "inactive",
    )


def binary_sensor_unique_ids(device_slug: str, alert: CameraAlert, cameras: list[dict]) -> list[str]:
    """unique_ids to try for the alert's binary sensor, best guess first.

    Must line up with how binary_sensor.py names entities. Cameras don't agree on
    channel numbering (0 vs 1, NVR channels), so a few alternatives are tried.
    """
    if alert.event_id == EVENT_IO:
        return [f"{device_slug}_{alert.io_port_id}_{EVENT_IO}"]

    event = alert.event_id
    device_level = f"{device_slug}_{event}"
    candidates: list[str] = []
    if alert.channel_id:
        candidates.append(f"{device_slug}_{alert.channel_id}_{event}")
        candidates.append(device_level)
    else:
        candidates.append(device_level)
        first_camera = cameras[0].get("id", 1) if cameras else 0
        if first_camera:
            candidates.append(f"{device_slug}_{first_camera}_{event}")
    candidates.extend(
        f"{device_slug}_{cam['id']}_{event}"
        for cam in cameras
        if cam.get("id") is not None and cam["id"] != alert.channel_id
    )
    return list(dict.fromkeys(candidates))


# --- view --------------------------------------------------------------------


class CameraWebhookView(HomeAssistantView):
    """Receives alarm notifications for every configured camera on one URL."""

    url = ALARM_SERVER_PATH
    name = f"api:{DOMAIN}:alarm"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._host_ips: dict[str, tuple[str | None, float]] = {}

    async def post(self, request: web.Request) -> web.Response:
        """Handle one alarm push. Always 200 so the camera doesn't retry."""
        try:
            body = await request.read()
            xml_text = extract_alert_xml(request.headers.get(hdrs.CONTENT_TYPE, ""), body)
            alert = parse_alert(xml_text)
            if alert is not None:
                entry = await self._async_entry_for(request.remote or "", alert)
                self._apply_nvr_channel(entry, alert)
                self._update_sensor(entry, alert)
        except AlertSkipped as err:
            _LOGGER.debug("Alert from %s skipped: %s", request.remote, err)
        except UnknownSender as err:
            # Usual during reload / failed setup; not worth a traceback.
            _LOGGER.warning("Alert from %s not matched to a camera: %s", request.remote, err)
        except AlertRejected as err:
            _LOGGER.warning("Alert from %s rejected: %s", request.remote, err)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Error handling alert from %s", request.remote)
        return web.Response(status=HTTPStatus.OK, content_type=CONTENT_TYPE_TEXT_PLAIN)

    # -- which camera sent it --

    async def _async_entry_for(self, remote_ip: str, alert: CameraAlert) -> ConfigEntry:
        domain_data = self.hass.data.get(DOMAIN, {})
        entries = self.hass.config_entries.async_entries(DOMAIN)
        loaded = [e for e in entries if not e.disabled_by and e.entry_id in domain_data]

        if len(entries) == 1 and loaded:
            return loaded[0]

        mac = alert.mac.lower()
        if mac:
            for entry in loaded:
                entry_mac = domain_data[entry.entry_id].get("device_info", {}).get("macAddress", "")
                if entry_mac and entry_mac.lower() == mac:
                    return entry

        for entry in loaded:
            host = domain_data[entry.entry_id].get("host", "")
            hostname = urlparse(f"http://{host}").hostname or host
            if hostname and await self._async_resolve(hostname) == remote_ip:
                return entry

        known = [domain_data[e.entry_id].get("host", e.entry_id) for e in loaded]
        raise UnknownSender(f"{remote_ip} (mac {alert.mac or '?'}) not in {known}")

    async def _async_resolve(self, hostname: str) -> str | None:
        """IP for a configured host, resolved without blocking the event loop."""
        try:
            ipaddress.ip_address(hostname)
            return hostname
        except ValueError:
            pass
        now = time.monotonic()
        cached = self._host_ips.get(hostname)
        if cached and cached[1] > now:
            return cached[0]
        try:
            infos = await self.hass.loop.getaddrinfo(
                hostname, None, family=socket.AF_INET, type=socket.SOCK_STREAM
            )
            address = infos[0][4][0] if infos else None
        except OSError as err:
            _LOGGER.debug("Could not resolve %s: %s", hostname, err)
            address = None
        self._host_ips[hostname] = (address, now + _HOST_CACHE_TTL)
        return address

    def _apply_nvr_channel(self, entry: ConfigEntry, alert: CameraAlert) -> None:
        """Map an NVR's IP-camera alarm channel (33+) to the camera's channel id."""
        data = self.hass.data[DOMAIN][entry.entry_id]
        if alert.channel_id <= _NVR_IP_CHANNEL_OFFSET:
            return
        if not data.get("capabilities", {}).get("is_nvr", False):
            return
        port = alert.channel_id - _NVR_IP_CHANNEL_OFFSET
        by_port = {
            cam.get("input_port"): cam.get("id")
            for cam in data.get("cameras", [])
            if isinstance(cam, dict)
        }
        alert.channel_id = by_port.get(port) or port

    # -- sensor + bus event --

    def _update_sensor(self, entry: ConfigEntry, alert: CameraAlert) -> None:
        data = self.hass.data[DOMAIN][entry.entry_id]
        host = data.get("host", entry.data.get("host", ""))
        device_name = data.get("device_info", {}).get("deviceName", host)
        candidates = binary_sensor_unique_ids(
            slugify(device_name.lower()), alert, data.get("cameras", [])
        )
        _LOGGER.debug(
            "Alert %s ch%s io%s ended=%s from %s; trying %s",
            alert.event_id,
            alert.channel_id,
            alert.io_port_id,
            alert.ended,
            device_name,
            candidates,
        )

        registry = er.async_get(self.hass)
        for unique_id in candidates:
            entity_id = registry.async_get_entity_id(Platform.BINARY_SENSOR, DOMAIN, unique_id)
            state = self.hass.states.get(entity_id) if entity_id else None
            if state is None:
                continue
            if alert.ended:
                if state.state == STATE_ON:
                    self.hass.states.async_set(entity_id, STATE_OFF, state.attributes)
            elif state.state == STATE_OFF:
                self.hass.states.async_set(entity_id, STATE_ON, state.attributes)
                self._fire_bus_event(data, alert)
            return

        self._report_missing_entity(entry, alert, device_name, candidates[0])

    def _fire_bus_event(self, data: dict, alert: CameraAlert) -> None:
        """Fire hikvision_isapi_event for automations (payload keys are public, keep them)."""
        payload: dict = {
            "channel_id": alert.channel_id,
            "io_port_id": alert.io_port_id,
            "camera_name": data.get("device_info", {}).get("deviceName", ""),
            "event_id": alert.event_id,
        }
        if alert.detection_target:
            payload["detection_target"] = alert.detection_target
            payload["region_id"] = alert.region_id
        self.hass.bus.async_fire(HIKVISION_EVENT, payload)

    def _report_missing_entity(
        self, entry: ConfigEntry, alert: CameraAlert, device_name: str, unique_id: str
    ) -> None:
        """Log (throttled) and maybe reload when an alert has no matching entity."""
        throttle_key = f"{entry.entry_id}:{unique_id}"
        now = time.monotonic()
        if now - _last_entity_not_found_log.get(throttle_key, 0.0) < _ENTITY_NOT_FOUND_LOG_INTERVAL:
            _LOGGER.debug("No entity for %s (%s), warning throttled", alert.event_id, unique_id)
            return
        _last_entity_not_found_log[throttle_key] = now
        _LOGGER.warning(
            "No entity for event %s on %s (channel %s, unique_id %s); "
            "further warnings suppressed for %ss",
            alert.event_id,
            device_name,
            alert.channel_id,
            unique_id,
            int(_ENTITY_NOT_FOUND_LOG_INTERVAL),
        )
        self._maybe_schedule_missing_entity_reload(entry, alert.event_id, device_name)

    def _maybe_schedule_missing_entity_reload(
        self, entry, event_id: str, device_name: str
    ) -> None:
        """Reload the config entry when a webhook proves an event exists but its entity does not."""
        entry_id = entry.entry_id
        now = time.monotonic()
        last_reload = _last_entity_missing_reload.get(entry_id, 0.0)
        if entry_id in _entity_missing_reload_pending:
            return
        if now - last_reload < _ENTITY_MISSING_RELOAD_INTERVAL:
            return

        _entity_missing_reload_pending.add(entry_id)
        _last_entity_missing_reload[entry_id] = now
        _LOGGER.info(
            "Scheduling config entry reload for %s in %ss to recreate missing %s entity",
            device_name,
            int(_ENTITY_MISSING_RELOAD_DELAY),
            event_id,
        )

        hass = self.hass

        def _reload(_now: float) -> None:
            _entity_missing_reload_pending.discard(entry_id)
            hass.async_create_task(hass.config_entries.async_reload(entry_id))

        async_call_later(hass, _ENTITY_MISSING_RELOAD_DELAY, _reload)
