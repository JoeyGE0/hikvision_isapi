"""Webhook body handling, sender matching and event discovery parsing."""
from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import xml.etree.ElementTree as ET

import pytest

from custom_components.hikvision_isapi.api import (
    HikvisionISAPI,
    _event_from_trigger,
    _trigger_notifies_center,
)
from custom_components.hikvision_isapi.const import DOMAIN, EVENT_IO, detection_id_for
from custom_components.hikvision_isapi.notifications import (
    AlertRejected,
    CameraAlert,
    CameraWebhookView,
    UnknownSender,
    binary_sensor_unique_ids,
    extract_alert_xml,
)

NS = "http://www.hikvision.com/ver20/XMLSchema"
ALERT = (
    f'<EventNotificationAlert version="2.0" xmlns="{NS}">'
    "<macAddress>aa:bb:cc:dd:ee:ff</macAddress><channelID>1</channelID>"
    "<eventType>VMD</eventType><activeState>active</activeState>"
    "</EventNotificationAlert>"
)


# --- body extraction ---------------------------------------------------------


def test_plain_xml_with_charset():
    assert extract_alert_xml('application/xml; charset="UTF-8"', ALERT.encode()) == ALERT


def _multipart(closing: bool) -> bytes:
    parts = (
        b"--bnd\r\nContent-Type: application/xml\r\nContent-Length: %d\r\n\r\n%s\r\n"
        b"--bnd\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xff\xe0JPEGDATA\r\n"
    ) % (len(ALERT), ALERT.encode())
    return parts + (b"--bnd--\r\n" if closing else b"")


@pytest.mark.parametrize("closing", [True, False])
def test_multipart_xml_part(closing):
    xml = extract_alert_xml("multipart/form-data; boundary=bnd", _multipart(closing))
    assert xml.strip() == ALERT


def test_xml_body_without_content_type():
    assert extract_alert_xml("", ALERT.encode()) == ALERT


def test_unknown_body_rejected():
    with pytest.raises(AlertRejected):
        extract_alert_xml("application/octet-stream", b"\x00\x01")


# --- unique ids --------------------------------------------------------------


def test_unique_ids_channel_alert():
    alert = CameraAlert(event_id="motiondetection", channel_id=2)
    cams = [{"id": 1}, {"id": 2}]
    assert binary_sensor_unique_ids("garage", alert, cams) == [
        "garage_2_motiondetection",
        "garage_motiondetection",
        "garage_1_motiondetection",
    ]


def test_unique_ids_channel_zero_tries_first_camera():
    alert = CameraAlert(event_id="motiondetection", channel_id=0)
    assert binary_sensor_unique_ids("garage", alert, [{"id": 1}]) == [
        "garage_motiondetection",
        "garage_1_motiondetection",
    ]


def test_unique_ids_io():
    alert = CameraAlert(event_id=EVENT_IO, io_port_id=1)
    assert binary_sensor_unique_ids("garage", alert, [{"id": 1}]) == ["garage_1_io"]


# --- sender matching (no blocking DNS) ---------------------------------------


def _hass_with(entries: dict[str, dict]):
    hass = Mock()
    hass.data = {DOMAIN: entries}
    hass.config_entries.async_entries.return_value = [
        SimpleNamespace(entry_id=eid, disabled_by=None, data={}) for eid in entries
    ]
    hass.loop = Mock()
    hass.loop.getaddrinfo = AsyncMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 0))]
    )
    return hass


@pytest.mark.asyncio
async def test_match_by_mac():
    hass = _hass_with(
        {
            "a": {"host": "192.168.1.10", "device_info": {"macAddress": "11:11:11:11:11:11"}},
            "b": {"host": "192.168.1.11", "device_info": {"macAddress": "AA:BB:CC:DD:EE:FF"}},
        }
    )
    view = CameraWebhookView(hass)
    entry = await view._async_entry_for("10.0.0.1", CameraAlert("motiondetection", mac="aa:bb:cc:dd:ee:ff"))
    assert entry.entry_id == "b"
    hass.loop.getaddrinfo.assert_not_called()


@pytest.mark.asyncio
async def test_match_by_hostname_uses_async_resolver_and_caches():
    hass = _hass_with(
        {
            "a": {"host": "192.168.1.10", "device_info": {}},
            "b": {"host": "garage.lan", "device_info": {}},
        }
    )
    view = CameraWebhookView(hass)
    with patch("socket.gethostbyname", side_effect=AssertionError("blocking lookup")):
        for _ in range(2):
            entry = await view._async_entry_for("192.168.1.50", CameraAlert("motiondetection"))
            assert entry.entry_id == "b"
    assert hass.loop.getaddrinfo.await_count == 1


@pytest.mark.asyncio
async def test_unknown_sender():
    hass = _hass_with({"a": {"host": "192.168.1.10"}, "b": {"host": "192.168.1.11"}})
    with pytest.raises(UnknownSender):
        await CameraWebhookView(hass)._async_entry_for("192.168.1.99", CameraAlert("motiondetection"))


def test_nvr_channel_mapping():
    hass = _hass_with(
        {"n": {"capabilities": {"is_nvr": True}, "cameras": [{"id": 5, "input_port": 1}]}}
    )
    view = CameraWebhookView(hass)
    entry = SimpleNamespace(entry_id="n")
    alert = CameraAlert("motiondetection", channel_id=33)
    view._apply_nvr_channel(entry, alert)
    assert alert.channel_id == 5
    alert = CameraAlert("motiondetection", channel_id=34)
    view._apply_nvr_channel(entry, alert)
    assert alert.channel_id == 2


# --- event discovery ---------------------------------------------------------


def _trigger(body: str) -> ET.Element:
    return ET.fromstring(f'<EventTrigger xmlns="{NS}">{body}</EventTrigger>')


def test_trigger_with_center_enabled():
    trig = _trigger(
        "<eventType>VMD</eventType><videoInputChannelID>1</videoInputChannelID>"
        "<EventTriggerNotificationList><EventTriggerNotification>"
        "<notificationMethod>center</notificationMethod>"
        "</EventTriggerNotification></EventTriggerNotificationList>"
    )
    assert _event_from_trigger(trig) == {
        "event_id": "motiondetection",
        "channel_id": 1,
        "io_port_id": 0,
        "disabled": False,
    }


def test_trigger_io_proxy_port_and_no_center():
    trig = _trigger(
        "<eventType>IO</eventType><dynInputIOPortID>3</dynInputIOPortID>"
        "<EventTriggerNotificationList><EventTriggerNotification>"
        "<notificationMethod>email</notificationMethod>"
        "</EventTriggerNotification></EventTriggerNotificationList>"
    )
    assert _event_from_trigger(trig) == {
        "event_id": EVENT_IO,
        "channel_id": 0,
        "io_port_id": 3,
        "disabled": True,
    }


def test_trigger_unknown_type_skipped():
    assert _event_from_trigger(_trigger("<eventType>audioexception</eventType>")) is None


def test_missing_notification_list():
    trig = _trigger("<eventType>VMD</eventType>")
    assert _trigger_notifies_center(trig) is True
    assert _trigger_notifies_center(trig, missing_list_disabled=True) is False


def test_aliases():
    assert detection_id_for("VMDHumanVehicle") == "motiondetection"
    assert detection_id_for("linecrossing") == "linedetection"
    assert detection_id_for("nope") is None


def _api() -> HikvisionISAPI:
    api = HikvisionISAPI.__new__(HikvisionISAPI)
    api.host = "192.168.1.10"
    api._auth = None
    api.verify_ssl = False
    api.capabilities = {"input_ports": 1}
    return api


def test_supported_events_from_triggers_and_channel_caps():
    api = _api()
    triggers = ET.fromstring(
        f'<EventNotification xmlns="{NS}"><EventTriggerList>'
        "<EventTrigger><eventType>VMD</eventType><videoInputChannelID>1</videoInputChannelID></EventTrigger>"
        "<EventTrigger><eventType>linedetection</eventType><videoInputChannelID>1</videoInputChannelID></EventTrigger>"
        "</EventTriggerList></EventNotification>"
    )
    caps = ET.fromstring(
        f'<ChannelEventCapList xmlns="{NS}"><ChannelEventCap>'
        '<channelID>1</channelID><eventType opt="VMD,scenechangedetection"/>'
        "</ChannelEventCap></ChannelEventCapList>"
    )
    scene = ET.fromstring(
        f'<EventTrigger xmlns="{NS}"><eventType>scenechangedetection</eventType></EventTrigger>'
    )
    paths = {
        "/ISAPI/Event/triggers": triggers,
        "/ISAPI/Event/channels/capabilities": caps,
        "/ISAPI/Event/triggers/SceneChangeDetection-1": scene,
    }
    api._get = lambda path: paths[path]
    api._test_endpoint_exists = lambda path: path in paths
    events = api.get_supported_events()
    got = [(e.id, e.channel_id, e.disabled) for e in events]
    assert got == [
        ("motiondetection", 1, False),
        ("linedetection", 1, False),
        ("scenechangedetection", 1, True),
    ]


def test_mutex_conflicts_parsed():
    api = _api()
    response = Mock(status_code=200)
    response.json.return_value = {
        "MutexFunctionList": [{"mutexFunction": "linedetection", "channelID": [1]}]
    }
    with patch("custom_components.hikvision_isapi.api.requests.post", return_value=response) as post:
        conflicts = api.get_event_switch_mutex("motiondetection", 1)
    assert post.call_args.kwargs["json"] == {"function": "VMDHumanVehicle", "channelID": 1}
    assert [(c.event_id, c.channels) for c in conflicts] == [("linedetection", (1,))]


def test_mutex_skipped_for_non_exclusive():
    with patch("custom_components.hikvision_isapi.api.requests.post") as post:
        assert _api().get_event_switch_mutex("videoloss", 1) == []
    post.assert_not_called()
