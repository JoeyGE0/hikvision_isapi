"""Constants for Hikvision ISAPI integration."""
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from homeassistant.components.binary_sensor import BinarySensorDeviceClass

DOMAIN = "hikvision_isapi"

# Config entry schema version. Dig builds briefly wrote major 2/3 for additive
# keys. HA refuses entries whose major is higher than the installed handler, so
# this must stay at 3 to load those installs. Prefer bumping MINOR_VERSION for
# future additive-only changes when possible.
CONFIG_ENTRY_VERSION: Final = 3
CONFIG_ENTRY_MINOR_VERSION: Final = 1

# After this interval from the previous scan, re-run feature detection; if the
# capability dict changes, the config entry reloads so entities match the device.
FEATURE_CAPABILITY_RESCAN_INTERVAL: Final = timedelta(hours=6)
# First scheduled scan relative to coordinator startup (so new firmware/options
# show up without waiting a full 6h).
FEATURE_CAPABILITY_FIRST_SCAN: Final = timedelta(minutes=15)
CONF_HOST = "host"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_VERIFY_SSL = "verify_ssl"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_SET_ALARM_SERVER: Final = "set_alarm_server"
CONF_ALARM_SERVER_HOST: Final = "alarm_server"
RTSP_PORT_FORCED: Final = "rtsp_port_forced"

# Basic vs Advanced entity profiles (config flow + platform gating).
CONF_INTEGRATION_PROFILE: Final = "integration_profile"
CONF_ENTITY_GROUPS: Final = "entity_groups"
CONF_ENTITY_ITEMS: Final = "entity_items"
# Per-category item ids that were supported at last probe (for default-on merge).
CONF_ENTITY_KNOWN_SUPPORTED: Final = "entity_known_supported"
# Pre–Basic/Advanced upgrade: keep all entities until user saves customize.
CONF_LEGACY_FULL_INSTALL: Final = "legacy_full_install"
# Inner field key inside each config-flow section (category dropdown).
CUSTOMIZE_SECTION_ITEMS_KEY: Final = "items"
PROFILE_BASIC: Final = "basic"
PROFILE_ADVANCED: Final = "advanced"

ENTITY_GROUP_DETECTIONS: Final = "detections"
ENTITY_GROUP_CAMERA: Final = "camera"
ENTITY_GROUP_ESSENTIAL_SYSTEM: Final = "essential_system"
ENTITY_GROUP_SYSTEM_DIAGNOSTICS: Final = "system_diagnostics"
ENTITY_GROUP_DAY_NIGHT: Final = "day_night"
ENTITY_GROUP_SUPPLEMENT_LIGHT: Final = "supplement_light"
ENTITY_GROUP_SIREN: Final = "siren"
ENTITY_GROUP_DETECTION_SWITCHES: Final = "detection_switches"
ENTITY_GROUP_MOTION_TUNING: Final = "motion_tuning"
ENTITY_GROUP_IMAGE_ADJUSTMENT: Final = "image_adjustment"
ENTITY_GROUP_AUDIO_ALARM: Final = "audio_alarm"
ENTITY_GROUP_TWO_WAY_AUDIO: Final = "two_way_audio"
ENTITY_GROUP_ALARM_IO: Final = "alarm_io"
ENTITY_GROUP_VIDEO_ENCODING: Final = "video_encoding"

DEFAULT_UPDATE_INTERVAL = 30
SIREN_RETRIGGER_INTERVAL_SECONDS: Final = 0.5
# Brief pause before PUT when switching tones while a retrigger loop was active.
SIREN_TONE_SWITCH_SETTLE_SECONDS: Final = 0.3

# Webhook path for event notifications (single path for all instances)
ALARM_SERVER_PATH: Final = "/api/hikvision"

# Home Assistant event fired when camera events occur
HIKVISION_EVENT: Final = f"{DOMAIN}_event"

# Detection id for the camera's alarm inputs. Also used in entity unique_ids.
EVENT_IO: Final = "io"


@dataclass(frozen=True, slots=True)
class DetectionSpec:
    """One camera detection we turn into a binary sensor.

    The dict key in DETECTIONS is the eventType the camera reports (lowercase),
    which is also what entity unique_ids are built from, so keys never change.
    """

    name: str
    device_class: BinarySensorDeviceClass | None = None
    # IDs to try under /ISAPI/Event/triggers/<id>. G2 cameras often reject some.
    trigger_ids: tuple[str, ...] = ()
    # Other eventType strings cameras send for this detection.
    aliases: tuple[str, ...] = ()
    # Camera only allows one of these at a time; check System/mutexFunction first.
    exclusive: bool = False
    # ID the mutexFunction endpoint expects, when it differs from the key.
    exclusive_check_id: str | None = None


DETECTIONS: Final[dict[str, DetectionSpec]] = {
    "motiondetection": DetectionSpec(
        name="Motion",
        device_class=BinarySensorDeviceClass.MOTION,
        trigger_ids=("VMDHumanVehicle", "VMD", "motionDetection"),
        aliases=(
            "vmd", "vmdhuman", "vmdvehicle", "vmdhumanvehicle",
            "vcahuman", "vcavehicle", "vcahumanvehicle",
            "humandetection", "human_detection", "pedestrian",
            "vehicledetection", "vehicle_detection", "thermometry",
        ),
        exclusive=True,
        exclusive_check_id="VMDHumanVehicle",
    ),
    "tamperdetection": DetectionSpec(
        name="Video Tampering",
        device_class=BinarySensorDeviceClass.TAMPER,
        trigger_ids=("shelteralarm", "tamperDetection"),
        aliases=("shelteralarm", "shelter"),
    ),
    "videoloss": DetectionSpec(
        name="Video Loss",
        device_class=BinarySensorDeviceClass.PROBLEM,
        trigger_ids=("videoLoss",),
    ),
    "scenechangedetection": DetectionSpec(
        name="Scene Change",
        device_class=BinarySensorDeviceClass.TAMPER,
        trigger_ids=("SceneChangeDetection",),
        exclusive=True,
    ),
    "fielddetection": DetectionSpec(
        name="Intrusion",
        device_class=BinarySensorDeviceClass.MOTION,
        trigger_ids=("FieldDetection", "intrusion"),
        aliases=("intrusion", "intrusiondetection"),
        exclusive=True,
    ),
    "linedetection": DetectionSpec(
        name="Line Crossing",
        device_class=BinarySensorDeviceClass.MOTION,
        trigger_ids=("LineDetection", "linecrossing"),
        aliases=("linecrossing",),
        exclusive=True,
    ),
    "regionentrance": DetectionSpec(
        name="Region Entrance",
        device_class=BinarySensorDeviceClass.MOTION,
        trigger_ids=("regionEntrance",),
    ),
    "regionexiting": DetectionSpec(
        name="Region Exiting",
        device_class=BinarySensorDeviceClass.MOTION,
        trigger_ids=("regionExiting",),
    ),
    "defocus": DetectionSpec(
        name="Defocus",
        device_class=BinarySensorDeviceClass.PROBLEM,
        trigger_ids=("DefocusDetection", "defocusdetection"),
        aliases=("defocusdetection",),
    ),
    EVENT_IO: DetectionSpec(name="Alarm Input", trigger_ids=("inputs",)),
}

_DETECTION_LOOKUP: Final[dict[str, str]] = {
    name.lower(): key
    for key, spec in DETECTIONS.items()
    for name in (key, *spec.aliases)
}


def detection_id_for(event_type: str | None) -> str | None:
    """Our detection key for an eventType string from the camera, or None."""
    if not event_type:
        return None
    return _DETECTION_LOOKUP.get(event_type.strip().lower())


# Delays (seconds) before retrying ISAPI discovery when the camera returns transient
# errors during boot (HTTP 500, timeouts). First attempt is immediate.
ISAPI_BOOT_RETRY_DELAYS: Final = (20, 40)

# Stream names in /ISAPI/Streaming/channels order: stream id = channel * 100 + index.
STREAM_NAMES: Final = ("Main Stream", "Sub-stream", "Third Stream", "Transcoded Stream")

# Hikvision MAC address prefixes (OUI) for DHCP discovery
HIKVISION_MAC_PREFIXES: Final = [
    "00:BC:99",
    "04:03:12",
    "04:EE:CD",
    "08:3B:C1",
    "08:54:11",
    "08:A1:89",
    "08:CC:81",
    "0C:75:D2",
    "10:12:FB",
    "18:68:CB",
    "18:80:25",
    "24:0F:9B",
    "24:28:FD",
    "24:32:AE",
    "24:48:45",
    "28:57:BE",
    "2C:A5:9C",
    "34:09:62",
    "3C:1B:F8",
    "40:AC:BF",
    "44:19:B6",
    "44:47:CC",
    "44:A6:42",
    "48:78:5B",
    "4C:1F:86",
    "4C:62:DF",
    "4C:BD:8F",
    "4C:F5:DC",
    "50:E5:38",
    "54:8C:81",
    "54:C4:15",
    "58:03:FB",
    "58:50:ED",
    "5C:34:5B",
    "64:DB:8B",
    "68:6D:BC",
    "74:3F:C2",
    "80:48:9F",
    "80:7C:62",
    "80:BE:AF",
    "80:F5:AE",
    "84:94:59",
    "84:9A:40",
    "88:DE:39",
    "8C:22:D2",
    "8C:E7:48",
    "94:E1:AC",
    "98:8B:0A",
    "98:9D:E5",
    "98:DF:82",
    "98:F1:12",
    "A0:FF:0C",
    "A4:14:37",
    "A4:29:02",
    "A4:4B:D9",
    "A4:A4:59",
    "A4:D5:C2",
    "AC:B9:2F",
    "AC:CB:51",
    "B4:A3:82",
    "BC:5E:33",
    "BC:9B:5E",
    "BC:AD:28",
    "BC:BA:C2",
    "C0:51:7E",
    "C0:56:E3",
    "C0:6D:ED",
    "C4:2F:90",
    "C8:A7:02",
    "CC:13:F3",
    "D4:E8:53",
    "DC:07:F8",
    "DC:D2:6A",
    "E0:BA:AD",
    "E0:CA:3C",
    "E0:DF:13",
    "E4:D5:8B",
    "E8:A0:ED",
    "EC:A9:71",
    "EC:C8:9C",
    "F8:4D:FC",
    "FC:9F:FD",
]
