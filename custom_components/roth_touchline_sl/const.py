"""Constants and semantic measurement definitions."""
from enum import StrEnum

DOMAIN = "roth_touchline_sl"
CONF_SOURCE = "source"
CONF_SOURCE_PROFILE = "source_profile"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_UNIT = "unit"
OWNER_RTU_PROFILE = "owner_rtu_over_tcp"

CONF_SYSTEM_NAME = "system_name"
CONF_ZONES = "zones"
CONF_ROOM_ZONE_RANGE = "room_zone_range"
CONF_ROOM_ZONE_SELECTION = "room_zone_selection"
CONF_FLOOR_ZONES = "floor_zones"
CONF_CONFIRM_BMS_FIRMWARE = "confirm_bms_firmware"
CONF_CONFIRMED_BMS_EPOCH = "confirmed_bms_epoch"
CONF_ALLOW_FLOOR_CHANGES = "allow_floor_changes"
CONF_NAME_LANGUAGE = "name_language"
DEFAULT_NAME_LANGUAGE = "default"
SUPPORTED_NAME_LANGUAGES = ("nb", "nn", "en-GB", "de")

class Quality(StrEnum):
    VALID = "valid"
    MISSING = "missing"
    UNCONFIGURED = "unconfigured"
    INVALID = "invalid"

class MeasurementKind(StrEnum):
    FLOOR_MEASURED = "floor_measured"
    FLOOR_MODE = "floor_mode"
    FLOOR_UPPER_LIMIT = "floor_upper_limit"
    FLOOR_LOWER_LIMIT = "floor_lower_limit"
    ROOM_MEASURED = "room_measured"
    ROOM_TARGET = "room_target"
    ROOM_HUMIDITY = "room_humidity"
    MASTER_CONFIGURED_MODE = "master_configured_mode"
    ZONE_HEAT_DEMAND = "zone_heat_demand"
    ROOM_RF_SIGNAL = "rf_signal"
    ROOM_BATTERY = "battery"
    WINDOW_STATE = "window_state"
    ACTUATOR_OPENING = "actuator_opening"

# Values are raw printed semantics; these keys are not Modbus addresses.
SCALE = {
    MeasurementKind.FLOOR_MEASURED: 0.1,
    MeasurementKind.ROOM_MEASURED: 0.1,
    MeasurementKind.ROOM_TARGET: 0.1,
    MeasurementKind.ZONE_HEAT_DEMAND: 1.0,
    MeasurementKind.ACTUATOR_OPENING: 1.0,
}
