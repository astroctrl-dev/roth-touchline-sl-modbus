# Roth Touchline SL Modbus 1.0.1

Home Assistant integration for a Roth Touchline SL Master using transparent Modbus RTU over TCP. See [setup and usage](docs/setup.md) and the [license](LICENSE).

Add [this repository](https://github.com/astroctrl-dev/roth-touchline-sl-modbus) to HACS as a custom repository of type **Integration**. HACS installs the integration from `custom_components/roth_touchline_sl/` in the repository.

The integration and its own materials are [MIT licensed](LICENSE). Roth manuals are linked for reference and are not included in that license.

## Zone selection

Setup and options use one optional field. `S01-S10, S14-S20, S24` selects only those software zones. Leave the field blank to scan software zones S01–S48, not a manufacturer range. Saved legacy selections are combined without duplicates; this migration was verified offline. Live picker branding and the loaded build have not been verified.

## Window status

Window open/closed status is controller-reported from the documented register and has not been verified; no window contact was available and no window-status test was performed.
