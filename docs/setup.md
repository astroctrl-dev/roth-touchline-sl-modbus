# Roth Touchline SL setup and upgrade

## Connect the gateway

![Connection overview: Home Assistant to a transparent TCP/IP gateway, then RS485 A/B to the Roth Master BMS/Modbus port. Signal GND is optional only if both manuals support it.](images/connection-overview.svg)

Use a transparent RS485-to-TCP server, not native Modbus TCP. Match the gateway's serial settings to the Master under **Service menu > Modbus**. The Roth defaults are **19200 8E1**: 19,200 baud, 8 data bits, even parity, one stop bit. Follow both manuals for terminal labels and polarity. Connect optional signal GND only if both manuals support it; the figure is not a pinout.

For example only, a gateway may listen at `192.168.0.10` on port `8900`, with Master unit ID `1`. Enter your own host, TCP port and Master unit in Home Assistant. The example host and port are not defaults. Stop other active gateway clients before saving. See the [Roth Touchline SL Modbus RTU specification (UK, 15 July 2024)](https://www.roth-uk.com/fileadmin/user_upload/Roth_North_Europe/Images_for_Roth_North_Europe/UK/Pdf_files/Support/Firmware/Modbus_RTU_integration_UK_20240715.pdf).

## Set up reads

Add **Roth Touchline SL** and select your rooms. The connection check reads one Master register. Selecting a room does not identify a device or map a register. Without a matching local read map, the entry polls only generic Master telemetry.

An installer reviews the registers for the exact equipment and provisions a per-entry JSON read map in the Home Assistant config directory. Use `roth_touchline_sl_read_map_<entry_id>.json` with `version: 1`, `entry_id`, the exact `connection` (`host`, `port`, `unit`), `channels` and `extension_slots`. Each channel has a `zone`, signal `kind` and reviewed `address`. Enter the zero-based Modbus wire offset used in the request. Each mapped zone needs a measured room input (`room_measured`). Floor mode and limit channels also need a measured floor input (`floor_measured`) for that same zone. Include optional floor channels and Extension slots only when verified. Do not infer addresses or floor type from a zone label or temperature. Keep the local file owned by the Home Assistant process and not group- or world-writable. Disable the entry and let it unload before editing local files. Re-enable it when the matching map is ready.

**Unavailable** does not mean zero or a current measurement. Configured operating mode, actual direction and zone demand are different signals; demand does not show actuator opening. The optional floor card uses existing measured floor sensor IDs. See the generic card template in the integration's `dashboard/` directory.

## Upgrade the existing entry

Back up your Home Assistant configuration. Keep the same entry, entity registry, options and local discovery state. Use **Reconfigure** on that entry for host, port or unit edits. Older entries with a saved host and port but no unit retain unit `1`. A previously mapped entity retains its identity and history when the same Home Assistant entry, semantic channel (zone and signal kind) and validated register match. Do not rely on arbitrary remapping to carry identity forward. Without a matching read map or a fresh usable reading, an established entity has no current value. No old site mapping or control grant is restored. A change away from an endpoint and back does not restore the previous control authority.

Choose a display-name language in the entry's options. **Default** uses the Home Assistant installation language when that locale or its base language is supported; otherwise it falls back to British English (`en-GB`). Choose a supported language to override it, or select **Default** to revert. Use Home Assistant's entity settings for your own display names.

## Optional local controls

Read settings, the read map and dashboard options cannot authorize control. A trusted local installer must commission the exact entry, route, equipment and zone for each permitted operation. Use independent model evidence and a matching current Master identity; neither a matching reading nor stored identity grants control. No grant is shipped or restored on upgrade. If commissioning is not in place, leave the entry read-only.

Before creating, changing or removing a local grant, disable the Home Assistant entry and wait for it to unload and for its pending I/O to finish. Do not change a grant while the entry is active.

A commissioned room can request one bounded target for one climate entity. A changed target requires controller readback; an unchanged target is confirmed without writing. HVAC mode changes are not supported. Floor control also requires an active Home Assistant administrator, the entry's floor opt-in and a verified cabled floor sensor. The only floor write is **Max temperature protection → Off**, with a fresh draft, unchanged required settings and controller readback. Floor limits and other transitions remain read-only.
