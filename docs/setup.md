# Roth Touchline SL setup and upgrade

## Connect the gateway

![Connection overview: Home Assistant to a transparent TCP/IP gateway, then RS485 A/B to the Roth Master BMS/Modbus port. Signal GND is optional only if both manuals support it.](images/connection-overview.svg)

Use a transparent RS485-to-TCP server, not native Modbus TCP. Match the gateway's serial settings to the Master under **Service menu > Modbus**. The Roth defaults are **19200 8E1**: 19,200 baud, 8 data bits, even parity, one stop bit. Follow both manuals for terminal labels and polarity. Connect optional signal GND only if both manuals support it; the figure is not a pinout.

Stop other active gateway clients before saving. See the [Roth Touchline SL Modbus RTU specification (UK, 15 July 2024)](https://www.roth-uk.com/fileadmin/user_upload/Roth_North_Europe/Images_for_Roth_North_Europe/UK/Pdf_files/Support/Firmware/Modbus_RTU_integration_UK_20240715.pdf).

## Set up automatic room discovery

Add **Roth Touchline SL** in Home Assistant. Enter the gateway host, TCP port and configured Master unit. Confirm your supported Gen 2 equipment once and select the zones to scan. No site-specific register map or permission file is required for automatic room discovery and setpoints on the confirmed profile.

**Set-temperature note:** On the supported Gen 2 automatic profile, a detected room selected in either zone field can offer set-temperature. The ‘Additional measured-room zones and ranges (no targets)’ label does not enforce read-only behavior. Selecting a room does not issue a command. A matching explicit map takes precedence over the automatic profile. Before a command, the integration requires a valid fresh target read; if that read is missing or invalid, it sends no write.

Confirm a Gen 2 Master marked **BMS/Modbus** with firmware **1.0.11** or later, and any fitted extensions with **1.0.12G** or later. The connection check reads one Master register. Selecting a zone does not establish that a thermostat is present.

**Unavailable** does not mean zero or a current measurement. Configured operating mode, actual direction and zone demand are different signals; demand does not show actuator opening. The optional floor card uses existing measured floor sensor IDs. See the generic card template in the integration's `dashboard/` directory.

## Change a room setpoint

Measured room temperature and the effective setpoint are separate. An unknown target does not hide the control on a detected room. Use `climate.set_temperature` for one room entity. The software step is 0.1 °C; this does not guarantee that the controller accepts every value. A failed fresh pre-read sends no write. A changed request sends at most one write, checks the response and reads back the effective target. On a mismatch or uncertain result, check the effective setting rather than blindly retrying. HVAC mode changes are not supported.

## Upgrade the existing entry

Back up your Home Assistant configuration. Keep the same entry, entity registry, options and local discovery state. Use **Reconfigure** on that entry for host, port or unit edits. Older entries with a saved host and port but no unit retain unit `1`. A route change requires a new equipment confirmation; changing back does not restore the old confirmation. Do not rely on arbitrary remapping to carry entity identity forward. Without a fresh usable reading, an established measured entity has no current value.

Choose a display-name language in the entry's options. **Default** uses the Home Assistant installation language when that locale or its base language is supported; otherwise it falls back to British English (`en-GB`). Choose a supported language to override it, or select **Default** to revert. Use Home Assistant's entity settings for your own display names.

## What was verified

In an offline Home Assistant test with a simulated gateway, setup, discovery scans, polling and reload sent no writes. An upgrade from a saved `0.2.7-beta.1` entry kept the selected zones, entity registry identity and user-assigned name. This did not verify physical extension behavior or an installation of the stable release.
