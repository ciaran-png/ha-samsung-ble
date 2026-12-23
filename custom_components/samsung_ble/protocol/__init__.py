"""Pure-Python decoder for Samsung Digital Appliance BLE advertisements.

This package has no dependency on Home Assistant (or on anything outside the
standard library), so it can be tested and reused on its own.
"""

from .appliance import SamsungAppliance
from .const import (
    MN_ID_DIGITAL_APPLIANCES,
    SAMSUNG_COMPANY_ID,
    DaDeviceType,
    ProductGroup,
)
from .parser import (
    UNIT_CELSIUS,
    UNIT_FAHRENHEIT,
    CompartmentTemp,
    SamsungFrame,
    SamsungIdentity420C,
    SamsungScanResponse,
    SamsungStatus421F,
    collect_payloads,
    device_type_name,
    is_supported_frame,
    parse_420c,
    parse_421f,
    parse_samsung_manufacturer_data,
    parse_scan_response,
)

__all__ = [
    "MN_ID_DIGITAL_APPLIANCES",
    "SAMSUNG_COMPANY_ID",
    "UNIT_CELSIUS",
    "UNIT_FAHRENHEIT",
    "CompartmentTemp",
    "DaDeviceType",
    "ProductGroup",
    "SamsungAppliance",
    "SamsungFrame",
    "SamsungIdentity420C",
    "SamsungScanResponse",
    "SamsungStatus421F",
    "collect_payloads",
    "device_type_name",
    "is_supported_frame",
    "parse_420c",
    "parse_421f",
    "parse_samsung_manufacturer_data",
    "parse_scan_response",
]
