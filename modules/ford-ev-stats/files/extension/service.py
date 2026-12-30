"""Ford EV Stats ZeroG Extension service (passive bus-0 CAN only).

Decodes traction-battery kWh remaining and pack telemetry confirmed in BluePilot
for Ford F-150 Lightning and auto-detects availability on Mustang Mach-E:
  0x07A (122)  Battery_Traction_1_FD1: pack voltage (17|10@0+ * 0.5 V)
  0x24B (587)  Battery_Traction_3_FD1: coolant temp (41|8@0+ * 0.5 - 60 C)
  0x24C (588)  Battery_Traction_4_FD1: BMS SoC (29|14@0+ * 0.01 %),
                                       displayed SoC (55|8@0+ * 0.5 %),
                                       pack temp (9|10@0+ * 0.5 - 50 C)
  0x458 (1112) Battery_Traction_6_FD1: energy left (31|12@0+ * 0.05 kWh)

Note: State of Health (SOH) and daily capacity logging are intentionally omitted
because Ford's reported HVBAT_SOH requires active BECM UDS 0x7E4 DID 0x490C
polling over OBD-II, which receive-only ZeroG extensions cannot perform.
"""
import json
import math
import time

ADDR_BATT1 = 0x07A   # 122
ADDR_BATT3 = 0x24B   # 587
ADDR_BATT4 = 0x24C   # 588
ADDR_BATT6 = 0x458   # 1112

PACK_PROFILES = {
  "F-150 Lightning ER (131 kWh)": 131.0,
  "F-150 Lightning Flash/ER (123 kWh)": 123.0,
  "F-150 Lightning SR (98 kWh)": 98.0,
  "Mustang Mach-E ER (91 kWh)": 91.0,
  "Mustang Mach-E SR LFP (72 kWh)": 72.0,
  "Mustang Mach-E SR NCM (70 kWh)": 70.0,
}
DEFAULT_PACK_KWH = 131.0
CUSTOM_PACK_CHOICE = "Custom (use slider below)"

SAVE_INTERVAL_S = 60.0
STALE_AFTER_S = 30.0
MAX_STATE_BYTES = 7200
MAX_STR_LEN = 128

_LIVE = {}


def _new_live():
  return {
    "volt": None,
    "coolant_c": None,
    "soc_bms": None,
    "soc_disp": None,
    "soc_disp_zero_ignored": False,
    "pack_c": None,
    "energy_raw": None,
    "energy_kwh": None,
    "energy_zero_ignored": False,
    "seen_07a": False,
    "seen_24b": False,
    "seen_24c": False,
    "seen_458": False,
    "last_can_mono": None,
    "last_458_mono": None,
    "last_save_mono": None,
    "dirty": False,
    "stale": False,
    "last_output": None,
  }


def _reset_live():
  _LIVE.clear()
  _LIVE.update(_new_live())


_reset_live()


def motorola(dat: bytes, start: int, length: int, signed: bool = False) -> int | None:
  """Extract a big-endian (DBC @0) bit field; start is the MSB bit index."""
  if length <= 0 or not isinstance(dat, (bytes, bytearray)):
    return None
  value = 0
  bit = start
  for _ in range(length):
    byte, b = divmod(bit, 8)
    if byte >= len(dat):
      return None
    value = (value << 1) | ((dat[byte] >> b) & 1)
    bit = (byte + 1) * 8 + 7 if b == 0 else bit - 1
  if signed and value >= (1 << (length - 1)):
    value -= (1 << length)
  return value


def _is_finite_num(value) -> bool:
  return type(value) in (int, float) and math.isfinite(value)


def _clamp_str(text: str, limit: int = MAX_STR_LEN) -> str:
  cleaned = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in str(text))
  if len(cleaned) > limit:
    return cleaned[:limit - 3] + "..."
  return cleaned


def _rated_pack_kwh(settings: dict) -> float:
  profile = settings.get("packProfile")
  if isinstance(profile, str) and profile in PACK_PROFILES:
    return PACK_PROFILES[profile]
  custom = settings.get("customPackKwh", DEFAULT_PACK_KWH)
  if _is_finite_num(custom) and 50.0 <= float(custom) <= 160.0:
    return float(custom)
  return DEFAULT_PACK_KWH


def _temp_str(temp_c: float | None, settings: dict) -> str:
  if not _is_finite_num(temp_c):
    return "--"
  if settings.get("tempUnit", "F") == "C":
    return f"{temp_c:.0f}C"
  return f"{temp_c * 9.0 / 5.0 + 32.0:.0f}F"


def _active_soc(live: dict) -> tuple[float | None, str | None]:
  if _is_finite_num(live["soc_disp"]):
    return float(live["soc_disp"]), "disp"
  if _is_finite_num(live["soc_bms"]):
    return float(live["soc_bms"]), "bms"
  return None, None


def _reconcile_energy(live: dict) -> None:
  """Drop 0x458 raw==0 when active SoC > 3% so unpopulated Mach-E bytes do not show 0 kWh."""
  raw = live["energy_raw"]
  if raw is None:
    live["energy_kwh"] = None
    return
  soc, _ = _active_soc(live)
  if raw == 0 and soc is not None and soc > 3.0:
    live["energy_kwh"] = None
    live["energy_zero_ignored"] = True
  else:
    live["energy_kwh"] = round(raw * 0.05, 2)
    live["energy_zero_ignored"] = False


def _decode_frame(addr: int, dat: bytes, live: dict) -> bool:
  changed = False
  if addr == ADDR_BATT1:
    raw = motorola(dat, 17, 10, signed=False)
    if raw is not None:
      live["seen_07a"] = True
      if raw < 1020:
        volt = round(raw * 0.5, 1)
        if 100.0 <= volt <= 500.0:
          live["volt"] = volt
          changed = True
  elif addr == ADDR_BATT3:
    raw = motorola(dat, 41, 8, signed=False)
    if raw is not None:
      live["seen_24b"] = True
      if raw < 254:
        coolant = round(raw * 0.5 - 60.0, 1)
        if -50.0 <= coolant <= 100.0:
          live["coolant_c"] = coolant
          changed = True
  elif addr == ADDR_BATT4:
    raw_bms = motorola(dat, 29, 14, signed=False)
    raw_disp = motorola(dat, 55, 8, signed=False)
    raw_temp = motorola(dat, 9, 10, signed=False)
    if raw_bms is not None or raw_disp is not None or raw_temp is not None:
      live["seen_24c"] = True
    if raw_bms is not None and 0 <= raw_bms <= 10000:
      live["soc_bms"] = round(raw_bms * 0.01, 2)
      changed = True
    if raw_disp is not None and 0 <= raw_disp <= 200:
      bms = live["soc_bms"]
      if raw_disp == 0 and bms is not None and bms > 5.0:
        live["soc_disp"] = None
        live["soc_disp_zero_ignored"] = True
      else:
        live["soc_disp"] = round(raw_disp * 0.5, 1)
        live["soc_disp_zero_ignored"] = False
        changed = True
    if raw_temp is not None and raw_temp < 1020:
      temp_c = round(raw_temp * 0.5 - 50.0, 1)
      if -45.0 <= temp_c <= 100.0:
        live["pack_c"] = temp_c
        changed = True
    _reconcile_energy(live)
  elif addr == ADDR_BATT6:
    raw = motorola(dat, 31, 12, signed=False)
    if raw is not None:
      live["seen_458"] = True
      if 0 <= raw < 4094:
        live["energy_raw"] = raw
        _reconcile_energy(live)
        changed = True
  return changed


def _parse_can_batch(frames, live: dict) -> bool:
  if not isinstance(frames, list):
    return False
  decoded = False
  saw_458 = False
  for frame in frames:
    if not isinstance(frame, dict):
      continue
    if frame.get("bus") != 0:
      continue
    addr = frame.get("address")
    if type(addr) is not int or addr not in (ADDR_BATT1, ADDR_BATT3, ADDR_BATT4, ADDR_BATT6):
      continue
    hex_data = frame.get("data")
    if not isinstance(hex_data, str) or len(hex_data) > 128:
      continue
    try:
      dat = bytes.fromhex(hex_data)
    except ValueError:
      continue
    if _decode_frame(addr, dat, live):
      decoded = True
      if addr == ADDR_BATT6:
        saw_458 = True
  if saw_458 and _is_finite_num(live["energy_kwh"]):
    live["last_458_mono"] = time.monotonic()
  return decoded


def _state_size(state: dict) -> int:
  return len(json.dumps(state, separators=(",", ":"), allow_nan=False).encode())


def _save_state(context, now_mono: float) -> None:
  context.state.pop("daily", None)
  last = context.state.get("last")
  if isinstance(last, dict):
    for legacy_key in ("full_kwh", "health_pct", "date"):
      last.pop(legacy_key, None)
  if _state_size(context.state) > MAX_STATE_BYTES:
    # Safeguard if extra keys ever grew beyond the ZeroG packet cap.
    context.state.clear()
    if isinstance(last, dict):
      context.state["last"] = last
    if _state_size(context.state) > MAX_STATE_BYTES:
      context.state.clear()
  context.save()
  _LIVE["last_save_mono"] = now_mono
  _LIVE["dirty"] = False


def _update_last(state: dict, soc: float | None, soc_src: str | None,
                 energy_kwh: float | None, pack_c: float | None,
                 coolant_c: float | None, volt: float | None,
                 has_458: bool) -> None:
  last = dict(state.get("last")) if isinstance(state.get("last"), dict) else {}
  for legacy_key in ("full_kwh", "health_pct", "date"):
    last.pop(legacy_key, None)
  if _is_finite_num(soc):
    last["soc"] = round(float(soc), 1)
  if soc_src in ("disp", "bms"):
    last["soc_src"] = soc_src
  if _is_finite_num(energy_kwh):
    last["energy"] = round(float(energy_kwh), 1)
  if _is_finite_num(pack_c):
    last["pack_c"] = round(float(pack_c), 1)
  if _is_finite_num(coolant_c):
    last["coolant_c"] = round(float(coolant_c), 1)
  if _is_finite_num(volt):
    last["volt"] = round(float(volt), 1)
  last["has_458"] = bool(has_458 or last.get("has_458", False))
  state["last"] = last
  _LIVE["dirty"] = True


def _signal_status(live: dict) -> str:
  if not (live["seen_458"] or live["seen_24c"] or live["seen_07a"] or live["seen_24b"]):
    return "Waiting for bus-0 CAN frames"
  if live["seen_458"]:
    if live["energy_zero_ignored"]:
      s458 = "ZERO"
    elif _is_finite_num(live["energy_kwh"]):
      s458 = "OK"
    else:
      s458 = "INV"
  else:
    s458 = "NONE"
  _, soc_src = _active_soc(live)
  if live["seen_24c"]:
    s24c = f"OK({soc_src})" if soc_src else "INV"
  else:
    s24c = "NONE"
  s07a = "OK" if _is_finite_num(live["volt"]) else ("INV" if live["seen_07a"] else "NONE")
  s24b = "OK" if _is_finite_num(live["coolant_c"]) else ("INV" if live["seen_24b"] else "NONE")
  parts = [f"0x458:{s458}", f"0x24C:{s24c}", f"0x07A:{s07a}", f"0x24B:{s24b}"]
  if _is_finite_num(live["volt"]):
    parts.append(f"{live['volt']:.0f}V")
  if live["stale"]:
    parts.append("STALE")
  return _clamp_str(" ".join(parts))


def _format_output(context) -> dict:
  settings = context.settings if isinstance(context.settings, dict) else {}
  state = context.state if isinstance(context.state, dict) else {}
  last = state.get("last") if isinstance(state.get("last"), dict) else {}
  rated_kwh = _rated_pack_kwh(settings)
  show_soc_pct = bool(settings.get("roadShowSocPct", False))
  fallback_enabled = bool(settings.get("estimateKwhFallback", False))

  live_soc, live_soc_src = _active_soc(_LIVE)
  live_energy = _LIVE["energy_kwh"]
  live_has_can = _LIVE["seen_24c"] or _LIVE["seen_458"] or _LIVE["seen_24b"] or _LIVE["seen_07a"]
  use_live = live_has_can and not _LIVE["stale"]

  soc = live_soc if (use_live and live_soc is not None) else last.get("soc")
  soc_src = live_soc_src if (use_live and live_soc is not None) else last.get("soc_src")
  energy = live_energy if (use_live and live_energy is not None) else (
    None if (use_live and live_soc is not None) else last.get("energy")
  )
  pack_c = _LIVE["pack_c"] if (use_live and _LIVE["pack_c"] is not None) else last.get("pack_c")
  volt = _LIVE["volt"] if (use_live and _LIVE["volt"] is not None) else last.get("volt")
  has_458 = bool(_is_finite_num(live_energy) or (not use_live and last.get("has_458")))

  # 1) road_kwh (concise for bold legibility on C4 142x42 and C3X 254x72)
  if _is_finite_num(energy):
    if show_soc_pct and _is_finite_num(soc):
      road_kwh = f"{float(energy):.1f}kWh {float(soc):.0f}%"
    else:
      road_kwh = f"{float(energy):.1f} kWh"
  elif fallback_enabled and _is_finite_num(soc):
    est_rem = rated_kwh * (float(soc) / 100.0)
    if show_soc_pct:
      road_kwh = f"~{est_rem:.1f}kWh {float(soc):.0f}%"
    else:
      road_kwh = f"~{est_rem:.1f} kWh"
  elif _is_finite_num(soc):
    road_kwh = f"{float(soc):.0f}% SoC"
  else:
    road_kwh = "--"

  # 2) home_kwh (single priority number)
  if _is_finite_num(energy):
    home_kwh = f"{float(energy):.1f} kWh"
  elif fallback_enabled and _is_finite_num(soc):
    est_rem = rated_kwh * (float(soc) / 100.0)
    home_kwh = f"~{est_rem:.1f} kWh"
  elif _is_finite_num(soc):
    home_kwh = f"{float(soc):.0f}% SoC"
  else:
    home_kwh = "--"

  # 3) home_pack (short tap-to-expand readout, <= 24 chars for C4/C3X)
  temp_txt = _temp_str(pack_c, settings)
  pack_parts = []
  if _is_finite_num(soc) and _is_finite_num(pack_c):
    pack_parts.append(f"{float(soc):.0f}%")
    pack_parts.append(temp_txt)
  elif _is_finite_num(soc):
    pack_parts.append(f"{float(soc):.0f}% SoC")
  elif _is_finite_num(pack_c):
    pack_parts.append(temp_txt)
  elif _is_finite_num(volt):
    pack_parts.append(f"{float(volt):.0f}V")
  home_pack = " | ".join(pack_parts) if pack_parts else "Waiting CAN"

  # 4) galaxy_kwh (2.5rem bold hero readout)
  if _is_finite_num(energy):
    galaxy_kwh = f"{float(energy):.1f} kWh"
  elif fallback_enabled and _is_finite_num(soc):
    est_rem = rated_kwh * (float(soc) / 100.0)
    galaxy_kwh = f"~{est_rem:.1f} kWh"
  elif _is_finite_num(soc):
    galaxy_kwh = f"{float(soc):.1f}% SoC"
  else:
    galaxy_kwh = "--"

  # 5) galaxy_details (secondary pack telemetry)
  detail_parts = []
  if _is_finite_num(soc):
    src_suffix = f" {soc_src}" if soc_src in ("disp", "bms") else " SoC"
    detail_parts.append(f"{float(soc):.1f}%{src_suffix}")
  if not has_458 and _LIVE["seen_24c"]:
    if fallback_enabled:
      detail_parts.append(f"~est ({rated_kwh:.0f} kWh pack)")
    else:
      detail_parts.append("0x458 absent")
  if _is_finite_num(pack_c):
    detail_parts.append(temp_txt)
  if _is_finite_num(volt):
    detail_parts.append(f"{float(volt):.0f}V")
  galaxy_details = " | ".join(detail_parts) if detail_parts else "Waiting for bus-0 CAN"

  # 6) signal_status
  signal_status = _signal_status(_LIVE)

  return {
    "road_kwh": _clamp_str(road_kwh),
    "home_kwh": _clamp_str(home_kwh),
    "home_pack": _clamp_str(home_pack, limit=24),
    "galaxy_kwh": _clamp_str(galaxy_kwh),
    "galaxy_details": _clamp_str(galaxy_details),
    "signal_status": _clamp_str(signal_status),
  }


def handle(event, data, context):
  now_mono = time.monotonic()

  if event == "startup":
    _reset_live()
    out = _format_output(context)
    _LIVE["last_output"] = out
    return out

  if event == "can":
    frames = data.get("frames") if isinstance(data, dict) else None
    if _parse_can_batch(frames, _LIVE):
      _LIVE["last_can_mono"] = now_mono
      _LIVE["stale"] = False
      soc, soc_src = _active_soc(_LIVE)
      energy = _LIVE["energy_kwh"]
      _update_last(
        context.state,
        soc,
        soc_src,
        energy,
        _LIVE["pack_c"],
        _LIVE["coolant_c"],
        _LIVE["volt"],
        _is_finite_num(energy),
      )
      if _LIVE["dirty"] and (_LIVE["last_save_mono"] is None or now_mono - _LIVE["last_save_mono"] >= SAVE_INTERVAL_S):
        _save_state(context, now_mono)
    out = _format_output(context)
    if out == _LIVE["last_output"]:
      return None
    _LIVE["last_output"] = out
    return out

  if event == "tick":
    if _LIVE["last_can_mono"] is not None and now_mono - _LIVE["last_can_mono"] > STALE_AFTER_S:
      _LIVE["stale"] = True
    if _LIVE["dirty"] and (_LIVE["last_save_mono"] is None or now_mono - _LIVE["last_save_mono"] >= SAVE_INTERVAL_S):
      _save_state(context, now_mono)
    out = _format_output(context)
    if out == _LIVE["last_output"]:
      return None
    _LIVE["last_output"] = out
    return out

  if event == "offroad":
    if _LIVE["dirty"]:
      _save_state(context, now_mono)
    out = _format_output(context)
    _LIVE["last_output"] = out
    return out

  return None
