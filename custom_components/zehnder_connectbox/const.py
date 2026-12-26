"""Constants for the Zehnder ConnectBox integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "zehnder_connectbox"
DEFAULT_NAME: Final = "Zehnder ConnectBox"
MANUFACTURER: Final = "Zehnder"

# Of the config entries. Up to 1, an entry was called like the system.
MINOR_VERSION: Final = 2

CONF_APP_ID: Final = "app_id"
CONF_APP_UUID: Final = "app_uuid"
CONF_CERTIFICATE_SHA256: Final = "certificate_sha256"
CONF_GATEWAY_UUID: Final = "gateway_uuid"
CONF_REMOTE_UUID: Final = "remote_uuid"

# Option: minutes between two requests for the live values of a unit.
CONF_TELEMETRY_INTERVAL: Final = "telemetry_interval"
DEFAULT_TELEMETRY_INTERVAL: Final = 2
MAXIMUM_TELEMETRY_INTERVAL: Final = 30

PAIRING_TIMEOUT: Final = 120.0
# The state is stored on the ConnectBox; reading it does not use the radio.
POLL_INTERVAL: Final = timedelta(seconds=10)
