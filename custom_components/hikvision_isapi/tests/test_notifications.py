"""Webhook alert parsing. Namespace must not drop MAC or channel."""
from custom_components.hikvision_isapi.notifications import parse_alert

HIK_NS = "http://www.hikvision.com/ver20/XMLSchema"
ISAPI_NS = "http://www.isapi.org/ver20/XMLSchema"
PSIA_NS = "urn:psialliance-org"


def _parse(xml: str):
    return parse_alert(xml)


def _alert(namespace: str, body: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<EventNotificationAlert version="2.0" xmlns="{namespace}">'
        f"{body}"
        "</EventNotificationAlert>"
    )


_MOTION_BODY = """
    <ipAddress>192.168.1.64</ipAddress>
    <macAddress>01:17:24:45:D9:F4</macAddress>
    <channelID>1</channelID>
    <eventType>VMD</eventType>
    <eventState>active</eventState>
    <activeState>active</activeState>
    <Extensions><serialNumber>ABC123</serialNumber></Extensions>
"""


def test_hikvision_namespace_motion_unchanged():
    alert = _parse(_alert(HIK_NS, _MOTION_BODY))
    assert alert is not None
    assert alert.event_id == "motiondetection"
    assert alert.channel_id == 1
    assert alert.mac == "01:17:24:45:D9:F4"
    assert alert.ended is False
    assert alert.serial_number == "ABC123"


def test_other_namespace_fills_mac_and_channel():
    for namespace in (ISAPI_NS, PSIA_NS):
        alert = _parse(_alert(namespace, _MOTION_BODY))
        assert alert is not None
        assert alert.event_id == "motiondetection"
        assert alert.channel_id == 1
        assert alert.mac == "01:17:24:45:D9:F4"
        assert alert.ended is False


def test_line_crossing_alias_in_other_namespace():
    body = """
        <macAddress>aa:bb:cc:dd:ee:ff</macAddress>
        <channelID>3</channelID>
        <eventType>lineCrossing</eventType>
        <activeState>inactive</activeState>
    """
    alert = _parse(_alert(ISAPI_NS, body))
    assert alert.event_id == "linedetection"
    assert alert.channel_id == 3
    assert alert.mac == "aa:bb:cc:dd:ee:ff"
    assert alert.ended is True


def test_direct_channel_beats_nested_channel():
    body = """
        <Extensions><channelID>99</channelID></Extensions>
        <channelID>5</channelID>
        <eventType>VMD</eventType>
        <macAddress>01:02:03:04:05:06</macAddress>
    """
    alert = _parse(_alert(HIK_NS, body))
    assert alert.channel_id == 5


def test_direct_dyn_channel_beats_channel():
    body = """
        <channelID>1</channelID>
        <dynChannelID>7</dynChannelID>
        <eventType>VMD</eventType>
        <macAddress>01:02:03:04:05:06</macAddress>
    """
    alert = _parse(_alert(HIK_NS, body))
    assert alert.channel_id == 7
