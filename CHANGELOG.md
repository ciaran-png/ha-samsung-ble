# Changelog

## 0.1.1, 2026-12-26

- The example device in the docs, fixtures and screenshots was replaced with made-up values. No change to how the integration works.
- README: how to add the repository in the Marketplace, on Home Assistant 2026.11 and newer.

## 0.1.0, 2026-12-23

First release.

- Reads the status frames Samsung appliances broadcast over Bluetooth LE. It only listens: it never connects to the appliance and cannot control it.
- Refrigerators: fridge and freezer temperature as shown on the panel, door, Power Cool and Power Freeze. Verified on one model, an `RF25C5551SR/AA`, with captures from macOS, from a radio on advertising channel 37 and from an ESPHome Bluetooth proxy.
- Washers, dryers, dishwashers, AirDressers, ovens, ranges, microwaves, cooktops, air conditioners, air purifiers, dehumidifiers and robot vacuums: entities built from protocol research. None of these has been checked on a real unit yet.
- Setup shows the signal strength and the scanner that received the appliance, and can check that an appliance is yours by watching for a change while you operate it.
- Tested against Home Assistant 2026.10.4 and 2026.12.3.
