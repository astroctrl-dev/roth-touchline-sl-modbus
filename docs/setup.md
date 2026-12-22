# Roth Touchline SL setup and upgrade

## Connect the gateway

![Connection overview: Home Assistant to a transparent TCP/IP gateway, then RS485 A/B to the Roth Master BMS/Modbus port. Signal GND is optional only if both manuals support it.](images/connection-overview.svg)

Use a transparent RS485-to-TCP server, not native Modbus TCP. Match the gateway's serial settings to the Master under **Service menu > Modbus**. The Roth defaults are **19200 8E1**: 19,200 baud, 8 data bits, even parity, one stop bit. Follow both manuals for terminal labels and polarity. Connect optional signal GND only if both manuals support it; the figure is not a pinout.

Enter your gateway host, TCP port and Master unit in Home Assistant. Use the settings for your equipment. Stop other active gateway clients before saving. See the [Roth Touchline SL Modbus RTU specification (UK, 15 July 2024)](https://www.roth-uk.com/fileadmin/user_upload/Roth_North_Europe/Images_for_Roth_North_Europe/UK/Pdf_files/Support/Firmware/Modbus_RTU_integration_UK_20240715.pdf).

## Set up reads

Add **Roth Touchline SL** in Home Assistant. Confirm the supported Gen 2 equipment once and select the zones to scan. Automatic reads use the confirmed supported Gen 2 profile only when no explicit map is configured. They cover selected/detected room zones; a selected detected room can expose the standard Home Assistant set-temperature action. A selection alone does not issue a command or prove a thermostat is present. An explicit per-entry read map replaces the automatic profile and must match the entry and its connection. A mismatched map does not establish room/floor coverage or fall back to automatic reads. With no configured map and no confirmed supported profile, do not infer room/floor coverage; unsupported configurations may expose only generic Master telemetry. The connection check reads one Master register.

**Unavailable** does not mean zero or a current measurement. Configured operating mode, actual direction and zone demand are different signals; demand does not show actuator opening. The optional floor card uses existing measured floor sensor IDs. See the generic card template in the integration's `dashboard/` directory.

## Upgrade the existing entry

Back up your Home Assistant configuration. Keep the same entry, entity registry, options and local discovery state. Use **Reconfigure** on that entry for host, port or unit edits. Older entries with a saved host and port but no unit retain unit `1`. A previously mapped entity retains its identity and history when the same Home Assistant entry, semantic channel (zone and signal kind) and validated register match. Do not rely on arbitrary remapping to carry identity forward. An established entity with no fresh usable reading has no current value. The confirmed profile and explicit-map rules above still apply. No mapping or control grant from another installation is restored. Changing the endpoint and then changing it back does not restore a previous commissioning grant.

Choose a display-name language in the entry's options. **Default** uses the Home Assistant installation language when that locale or its base language is supported; otherwise it falls back to British English (`en-GB`). Choose a supported language to override it, or select **Default** to revert. Use Home Assistant's entity settings for your own display names.

## Room control

On the confirmed supported Gen 2 profile, use the standard Home Assistant set-temperature action for one selected, detected room. A changed target requires a fresh pre-read and effective controller readback. An unchanged target is confirmed without writing. HVAC mode changes are not supported. A room using an explicit map needs separate commissioning for any room control; a read map alone does not authorize a write.

## Floor mode and limits

Floor mode is under development. The selector shows **Off**, **Protection**, and **Comfort** and displays the observed mode. Selecting an option sends no write. The integration does not identify the floor sensor type or hide Protection based on detected, guessed, or configured infrared sensor type. The [Roth L-12 manual, page 19, §§2.10.3–2.10.4](https://www.roth-uk.com/fileadmin/user_upload/Roth_North_Europe/Images_for_Roth_North_Europe/UK/Pdf_files/Products/Touchline_SL/User_Manual_Roth_Touchline_SL_Controller_8ch__Master__L12__20240402_UK.pdf#page=19) lists Off/Protection/Comfort for the cabled local menu and Off/Comfort for integrated IR. It does not establish whether a Modbus Protection request would be rejected.

Both stored limits are read-only. A successfully read limit is shown even when inactive; a missing or invalid limit is unknown.

The only floor write is **Protection → Off** for an already commissioned cabled floor, through the existing `floor_snapshot` and `apply_floor` actions. It requires an active Home Assistant administrator, the entry's floor opt-in, a fresh one-use draft and matching effective readback from the same zone. A rejection or failed, missing, or mismatched readback is not reported as applied. Other floor transitions are not supported. No grant is shipped or restored on upgrade. Read settings, the read map and dashboard options cannot authorize floor control.
