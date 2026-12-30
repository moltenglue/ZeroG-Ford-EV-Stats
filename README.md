# Ford EV Stats — StarPilot ZeroG Extension

A standalone **StarPilot ZeroG Extension** (`Extensions: 1`, `Studio: 1`, catalog format `12`) for **Ford F-150 Lightning** and **Mustang Mach-E**.

It reads **receive-only passive bus-0 CAN frames** to display a subtle, legible **battery kWh remaining** widget onroad, on the comma Home screen, and in Galaxy, along with secondary pack telemetry (SoC%, pack temperature, voltage) and live CAN signal status.

> **Why SOH Is Not Included**
>
> Ford's reported battery State of Health (`HVBAT_SOH`) is **not broadcast passively** on bus 0 — it is only available via active UDS `0x22` polling to the BECM (`0x7E4 → 0x7EC`, DID `0x490C`) over the OBD-II port with comma power (confirmed by BluePilot's `can_signals.py`). StarPilot ZeroG extensions are receive-only on CAN and cannot poll OBD-II.
>
> Rather than display a temperature-sensitive capacity estimate as SOH, `v0.3.0` removes SOH and daily capacity logging entirely and focuses cleanly on **kWh remaining**.

## Module Details

- **Source shorthand:** `moltenglue/ZeroG-Ford-EV-Stats` *(because the repository is named `ZeroG-Ford-EV-Stats` rather than `ZeroG`, add it with the full `owner/repo` shorthand in StarPilot Galaxy → ZeroG → Sources)*
- **Package ID:** `ford-ev-stats`
- **Author:** `moltenglue`
- **Version:** `0.3.0`
- **Catalog format:** `12` (`Extensions: 1`, `Studio: 1`)
- **Access:** `can`, `display`, `python`, `storage` (receive-only; no CAN transmit, no actions, no driving hooks, no network access)
- **Layout:** Prioritizes a single bold, uncluttered **current kWh remaining** readout (`font: "bold"`) on the left side while driving, on Home (tap to see compact SoC% and pack temp), and as the Galaxy hero card; secondary telemetry (SoC%, pack temp, voltage) lives in **Pack Details** and **CAN Signal Status**.
- **Files:** `modules/ford-ev-stats/files/extension/service.py`, `modules/ford-ev-stats/files/pictures/{onroad_ui,galaxy_dashboard,galaxy_settings}.jpg`
- **Tooling credit:** Built with ZeroG tooling from [firestar5683/ZeroG](https://github.com/firestar5683/ZeroG).
- **Status:** Experimental — validated offline against StarPilot `testing` (`850d6cdef460a3fc6baa41c0bcaf5efb59fa38bd`). Not yet tested on physical vehicles (no `testedOn` entry).

## UI Previews (Concept Mockups)

> These images are **AI-generated concept previews** illustrating the intended layout and controls (not screenshots captured from a live comma device or Galaxy session).

### Onroad Widget
![Onroad UI concept preview](modules/ford-ev-stats/files/pictures/onroad_ui.jpg)

### Galaxy Dashboard
![Galaxy dashboard concept preview](modules/ford-ev-stats/files/pictures/galaxy_dashboard.jpg)

### Galaxy Settings
![Galaxy settings concept preview](modules/ford-ev-stats/files/pictures/galaxy_settings.jpg)

## CAN Signals (Bus 0, Receive-Only)

Bit positions match BluePilot's `bluepilot/selfdrive/dc_charge/can_signals.py` and `opendbc/dbc/ford_lincoln_base_pt.dbc`:

| Frame (Hex / Dec) | DBC Message | Signal | Scaling | Vehicle Notes |
|---|---|---|---|---|
| `0x458` / `1112` | `Battery_Traction_6_FD1` | Energy remaining | `31\|12@0+ × 0.05 kWh` | **Confirmed on F-150 Lightning in BluePilot; unconfirmed on Mach-E** |
| `0x24C` / `588` | `Battery_Traction_4_FD1` | BMS SoC (`BattTracSoc2_Pc_Actl`) | `29\|14@0+ × 0.01 %` | Lightning & Mach-E |
| `0x24C` / `588` | `Battery_Traction_4_FD1` | Displayed SoC | `55\|8@0+ × 0.5 %` | Lightning confirmed; ignored if `0` while BMS SoC `> 5%` |
| `0x24C` / `588` | `Battery_Traction_4_FD1` | Pack temp (`BattTrac_Te_Actl`) | `9\|10@0+ × 0.5 − 50 °C` | Rejects `>= 1020` fault sentinels |
| `0x07A` / `122` | `Battery_Traction_1_FD1` | Pack voltage | `17\|10@0+ × 0.5 V` | Lightning & Mach-E |
| `0x24B` / `587` | `Battery_Traction_3_FD1` | Coolant temp | `41\|8@0+ × 0.5 − 60 °C` | Lightning & Mach-E |

### Verifying `0x458` on Mustang Mach-E

Open **Galaxy → ZeroG → Installed → Ford EV Stats** and check the **CAN Signal Status** card:

- `0x458:OK` — Your vehicle broadcasts energy remaining on `0x458`; live kWh remaining is active.
- `0x458:ZERO` or `0x458:NONE` — Your trim does not populate `0x458` on bus 0. SoC% continues to display from `0x24C` (`OK(disp)` or `OK(bms)`). You can optionally toggle **Estimate kWh if 0x458 absent** to display an approximate `~kWh` figure derived from `SoC × rated pack`.

## Settings (`Galaxy → ZeroG → Installed → Settings`)

| Setting ID | Type | Default | Purpose |
|---|---|---|---|
| `enableService` | toggle | `true` | Enable/disable receive-only bus-0 CAN monitoring |
| `showRoadKwh` | toggle | `true` | Show compact left-side bold road card (`kWh` remaining) |
| `showHomeWidget` | toggle | `true` | Show compact tile on comma Home screen (tap for SoC% / pack temp) |
| `showGalaxyDashboard` | toggle | `true` | Show Galaxy hero card, `Pack Details`, and `CAN Signal Status` |
| `roadShowSocPct` | toggle | `false` | Optionally append rounded SoC% beside kWh on the compact road card |
| `tempUnit` | select | `F` | Pack temperature unit (`F` or `C`) in Home and Galaxy |
| `estimateKwhFallback` | toggle | `false` | Opt-in `~kWh` estimate from `SoC × rated pack` when `0x458` is absent |
| `packProfile` | select | `F-150 Lightning ER (131 kWh)` | Rated usable kWh (`131`, `123`, `98`, `91`, `72`, `70`, or `Custom`) used only for opt-in fallback |
| `customPackKwh` | slider | `131` | Custom usable pack size (`50–160 kWh`) when `packProfile` is `Custom` |

## Storage

- Stores only the last observed reading (`soc`, `soc_src`, `energy`, `pack_c`, `coolant_c`, `volt`, `has_458`) so Home and Galaxy can display the latest battery status while parked.
- No daily history log is stored; upgrading from `v0.2.x` reads the last observed `energy` cleanly and removes legacy `daily`, `full_kwh`, `health_pct`, and `date` keys on the next save.
- Saves at most once every 60 s while driving and flushes on `offroad` if dirty.

## Local Validation & Device Testing

With a trusted StarPilot `testing` checkout at `STARPILOT`:

```sh
# Regenerate and validate zerog.json against StarPilot
python3 -B catalog.py --starpilot "$STARPILOT"

# Run package diagnostics
STARPILOT="$STARPILOT" python3 -B zerog.py test ford-ev-stats

# Run unit tests (without writing .pyc files into the repo)
STARPILOT="$STARPILOT" python3 -B -m unittest discover -s tests -v

# Preview C3, C3X, C4, and Galaxy layout sketches
STARPILOT="$STARPILOT" python3 -B zerog.py preview ford-ev-stats --data values.json --output ./preview

# Build a local install bundle (does not push or modify zerog.json)
STARPILOT="$STARPILOT" python3 -B zerog.py install ford-ev-stats --output ford-ev-stats.zip

# Upload to an authorized, parked comma device for review
STARPILOT="$STARPILOT" python3 -B zerog.py install ford-ev-stats --device <SSH_HOST>
```

After uploading to a parked device, open **Galaxy → ZeroG → Sources → Review upload**, compare the printed SHA-256 digest, and install.

## Disable / Uninstall

Open **Galaxy → ZeroG → Installed**, select **Ford EV Stats**, and toggle individual views/monitoring under **Settings**, or disable / uninstall the module directly. On startup failure, StarPilot Safe Mode disables all ZeroG modules automatically.
