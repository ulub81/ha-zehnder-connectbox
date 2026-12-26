"""Constants of the ConnectBox protocol and the ventilation units behind it."""

from __future__ import annotations

from typing import Final

DEFAULT_PORT: Final = 36643

SUPPORTED_PRODUCT_TYPE: Final = 30
PRODUCT_VARIANT_COMFOSPOT_50: Final = 1
PRODUCT_VARIANT_COMFOAIR_70: Final = 2

# Room ventilation values 0-4 are verified fan levels. The unit's control panel
# places sensor-controlled operation ("Lüfterstufe AUTO") directly after level
# 4, and the official app offers it per room and situation in place of a fan
# level. Six ComfoSpot 50 units set to Auto in the app reported this value for
# the active situation, and writing it selects Auto on the unit.
VENTILATION_LEVELS: Final = (0, 1, 2, 3, 4)
SENSOR_MODE_LEVEL: Final = 5
