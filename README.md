# Roth Touchline SL

Home Assistant integration for a Roth Touchline SL Master using transparent Modbus RTU over TCP. See [setup and usage](docs/setup.md) and the [license](LICENSE).

Add [this repository](https://github.com/astroctrl-dev/roth-touchline-sl-modbus) to HACS as a custom repository of type **Integration**. HACS installs the integration from `custom_components/roth_touchline_sl/` in the repository.

With the confirmed supported Gen 2 profile, a detected room selected in either zone-selection field can offer Home Assistant's standard set-temperature action. Selecting a room does not issue a command.
