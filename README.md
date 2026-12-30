# Roth Touchline SL

Release version: **1.0.0**.

Home Assistant integration for a Roth Touchline SL Master using transparent Modbus RTU over TCP. See [setup and usage](docs/setup.md) and the [license](LICENSE).

Add [this repository](https://github.com/astroctrl-dev/roth-touchline-sl-modbus) to HACS as a custom repository of type **Integration**. HACS installs the integration from `custom_components/roth_touchline_sl/` in the repository.

The integration and its own materials are [MIT licensed](LICENSE). Roth manuals are linked for reference and are not included in that license.

## Window status

Window open/closed status is controller-reported from the documented register and has not been verified; no window contact was available and no window-status test was performed. This is not a claim of live migration or site verification.
