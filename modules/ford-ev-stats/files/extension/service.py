"""Ford EV Stats ZeroG Extension service (passive bus-0 CAN only).

Decodes traction-battery signals confirmed in BluePilot for Ford F-150 Lightning
and auto-detects availability on Mustang Mach-E:
  0x07A (122)  Battery_Traction_1_FD1: pack voltage (17|10@0+ * 0.5 V)
  0x24B (587)  Battery_Traction_3_FD1: coolant temp (41|8@0+ * 0.5 - 60 C)
  0x24C (588)  Battery_Traction_4_FD1: BMS SoC (29|14@0+ * 0.01 %),
                                       displayed SoC (55|8@0+ * 0.5 %),
                                       pack temp (9|10@0+ * 0.5 - 50 C)
  0x458 (1112) Battery_Traction_6_FD1: energy left (31|12@0+ * 0.05 kWh)

Note: Ford's reported battery State of Health (BECM UDS 0x7E4 DID 0x490C) is not
broadcast passively on bus 0 and cannot be polled by ZeroG extensions. This
service logs an estimated usable full-pack capacity (energy_kwh / soc) daily as
a passive proxy and labels it explicitly as an estimate.
"""
from datetime import datetime, timezone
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

MIN_VALID_WALL_TIME = 1704067200  # 2024-01-01T00:00:00Z
SAVE_INTERVAL_S = 60.0
STALE_AFTER_S = 30.0
MAX_DAILY_DAYS = 120
MAX_STATE_BYTES = 7200
MAX_CHART_POINTS = 64
MAX_STR_LEN = 128

MIN_EST_SOC_PCT = 20.0
MIN_FULL_KWH = 20.0
MAX_FULL_KWH = 200.0
MIN_HEALTH_PCT = 40.0
MAX_HEALTH_PCT = 115.0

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


def _prune_and_save(context, now_mono: float) -> None:
  daily = context.state.get("daily")
  if isinstance(daily, dict):
    keys = sorted(k for k in daily if isinstance(k, str))
    for k in list(keys):
      if len(daily) <= MAX_DAILY_DAYS and _state_size(context.state) <= MAX_STATE_BYTES:
        break
      daily.pop(k, None)
      keys.pop(0)
    while keys and _state_size(context.state) > MAX_STATE_BYTES:
      daily.pop(keys.pop(0), None)
  if _state_size(context.state) > MAX_STATE_BYTES:
    # Last-resort safeguard if extra keys ever grew beyond the ZeroG packet cap.
    last = context.state.get("last")
    context.state.clear()
    if isinstance(last, dict):
      context.state["last"] = last
  context.save()
  _LIVE["last_save_mono"] = now_mono
  _LIVE["dirty"] = False


def _ensure_daily(state: dict) -> dict:
  daily = state.get("daily")
  if not isinstance(daily, dict):
    daily = {}
    state["daily"] = daily
  return daily


def _compute_estimate(energy_kwh: float | None, soc: float | None, rated_kwh: float):
  """Return (est_full_kwh, est_health_pct_or_None, out_of_range_bool)."""
  if not _is_finite_num(energy_kwh) or not _is_finite_num(soc) or float(soc) < MIN_EST_SOC_PCT:
    return None, None, False
  est_full = float(energy_kwh) / (float(soc) / 100.0)
  if not (MIN_FULL_KWH <= est_full <= MAX_FULL_KWH):
    return None, None, False
  est_full = round(est_full, 2)
  pct = round(est_full / rated_kwh * 100.0, 1)
  if MIN_HEALTH_PCT <= pct <= MAX_HEALTH_PCT:
    return est_full, pct, False
  return est_full, None, True


def _record_daily(context, wall_now: float, soc: float | None, energy_kwh: float | None,
                  est_full: float | None, est_pct: float | None, pack_c: float | None) -> bool:
  """Update daily incremental mean; return True if a new date key was created."""
  if not _is_finite_num(wall_now) or wall_now < MIN_VALID_WALL_TIME:
    return False
  if est_full is None:
    return False
  date_key = datetime.fromtimestamp(float(wall_now), timezone.utc).strftime("%Y-%m-%d")
  daily = _ensure_daily(context.state)
  is_new = date_key not in daily
  rec = daily.get(date_key)
  if not isinstance(rec, dict):
    rec = {"n": 0}
  n_old = rec.get("n", 0)
  if type(n_old) is not int or n_old < 0:
    n_old = 0
  n_new = n_old + 1
  prev_k = rec.get("k")
  if _is_finite_num(prev_k) and n_old > 0:
    rec["k"] = round((float(prev_k) * n_old + est_full) / n_new, 2)
  else:
    rec["k"] = round(est_full, 2)
  if est_pct is not None:
    prev_h = rec.get("h")
    if _is_finite_num(prev_h) and n_old > 0:
      rec["h"] = round((float(prev_h) * n_old + est_pct) / n_new, 1)
    else:
      rec["h"] = round(est_pct, 1)
  else:
    rec.pop("h", None)
  if _is_finite_num(pack_c):
    prev_t = rec.get("t")
    if _is_finite_num(prev_t) and n_old > 0:
      rec["t"] = round((float(prev_t) * n_old + float(pack_c)) / n_new, 1)
    else:
      rec["t"] = round(float(pack_c), 1)
  if _is_finite_num(soc):
    rec["s"] = round(float(soc), 1)
  if _is_finite_num(energy_kwh):
    rec["e"] = round(float(energy_kwh), 1)
  rec["n"] = n_new
  daily[date_key] = rec
  _LIVE["dirty"] = True
  return is_new


def _update_last(state: dict, wall_now: float, soc: float | None, soc_src: str | None,
                 energy_kwh: float | None, est_full: float | None, est_pct: float | None,
                 pack_c: float | None, coolant_c: float | None, volt: float | None,
                 has_458: bool) -> None:
  last = dict(state.get("last")) if isinstance(state.get("last"), dict) else {}
  if _is_finite_num(soc):
    last["soc"] = round(float(soc), 1)
  if soc_src in ("disp", "bms"):
    last["soc_src"] = soc_src
  if _is_finite_num(energy_kwh):
    last["energy"] = round(float(energy_kwh), 1)
  if _is_finite_num(est_full):
    last["full_kwh"] = round(float(est_full), 2)
  if _is_finite_num(est_pct):
    last["health_pct"] = round(float(est_pct), 1)
  elif est_full is not None:
    last.pop("health_pct", None)
  if _is_finite_num(pack_c):
    last["pack_c"] = round(float(pack_c), 1)
  if _is_finite_num(coolant_c):
    last["coolant_c"] = round(float(coolant_c), 1)
  if _is_finite_num(volt):
    last["volt"] = round(float(volt), 1)
  last["has_458"] = bool(has_458 or last.get("has_458", False))
  if _is_finite_num(wall_now) and wall_now >= MIN_VALID_WALL_TIME:
    last["date"] = datetime.fromtimestamp(float(wall_now), timezone.utc).strftime("%Y-%m-%d")
  state["last"] = last
  _LIVE["dirty"] = True


def _build_charts(daily: dict, rated_kwh: float) -> tuple[list[float], list[float], list[tuple[str, dict]]]:
  entries = []
  for key in sorted(k for k in daily if isinstance(k, str) and isinstance(daily[k], dict)):
    rec = daily[key]
    if _is_finite_num(rec.get("k")):
      entries.append((key, rec))
  tail = entries[-MAX_CHART_POINTS:]
  kwh_chart = [round(float(rec["k"]), 2) for _, rec in tail]
  health_chart = []
  for _, rec in tail:
    pct = float(rec["k"]) / rated_kwh * 100.0
    if MIN_HEALTH_PCT <= pct <= MAX_HEALTH_PCT:
      health_chart.append(round(pct, 1))
  return health_chart, kwh_chart, entries


def _signal_status(live: dict) -> str:
  if not (live["seen_24c"] or live["seen_458"] or live["seen_24b"] or live["seen_07a"]):
    return "Waiting for bus-0 CAN frames"
  _, soc_src = _active_soc(live)
  if live["seen_24c"]:
    s24c = f"OK({soc_src})" if soc_src else "INV"
  else:
    s24c = "NONE"
  if live["seen_458"]:
    if live["energy_zero_ignored"]:
      s458 = "ZERO"
    elif _is_finite_num(live["energy_kwh"]):
      s458 = "OK"
    else:
      s458 = "INV"
  else:
    s458 = "NONE"
  s24b = "OK" if _is_finite_num(live["coolant_c"]) else ("INV" if live["seen_24b"] else "NONE")
  s07a = "OK" if _is_finite_num(live["volt"]) else ("INV" if live["seen_07a"] else "NONE")
  parts = [f"0x24C:{s24c}", f"0x458:{s458}", f"0x24B:{s24b}", f"0x07A:{s07a}"]
  if _is_finite_num(live["volt"]):
    parts.append(f"{live['volt']:.0f}V")
  if live["stale"]:
    parts.append("STALE")
  return _clamp_str(" ".join(parts))


def _format_output(context) -> dict:
  settings = context.settings if isinstance(context.settings, dict) else {}
  state = context.state if isinstance(context.state, dict) else {}
  daily = state.get("daily") if isinstance(state.get("daily"), dict) else {}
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
  energy = live_energy if (use_live and live_energy is not None) else (None if (use_live and live_soc is not None) else last.get("energy"))
  pack_c = _LIVE["pack_c"] if (use_live and _LIVE["pack_c"] is not None) else last.get("pack_c")
  volt = _LIVE["volt"] if (use_live and _LIVE["volt"] is not None) else last.get("volt")
  has_458 = bool(_is_finite_num(live_energy) or (not use_live and last.get("has_458")))

  health_chart, kwh_chart, entries = _build_charts(daily, rated_kwh)
  latest_full = entries[-1][1]["k"] if entries else last.get("full_kwh")

  est_full_live, est_pct_live, out_of_range_live = _compute_estimate(live_energy if use_live else None,
                                                                      live_soc if use_live else None,
                                                                      rated_kwh)
  if est_full_live is not None:
    est_full = est_full_live
    est_pct = est_pct_live
    out_of_range = out_of_range_live
  elif _is_finite_num(latest_full):
    est_full = float(latest_full)
    pct = round(est_full / rated_kwh * 100.0, 1)
    if MIN_HEALTH_PCT <= pct <= MAX_HEALTH_PCT:
      est_pct = pct
      out_of_range = False
    else:
      est_pct = None
      out_of_range = True
  else:
    est_full = None
    est_pct = None
    out_of_range = False

  # 1) road_kwh (keep concise for max bold legibility on C4 142x42 & C3X 254x72)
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

  # 2) road_health (title already reads "Est. SOH")
  if _is_finite_num(est_pct):
    road_health = f"{float(est_pct):.1f}%"
  elif out_of_range and _is_finite_num(est_full):
    road_health = "Check pack"
  elif not has_458 and _LIVE["seen_24c"]:
    road_health = "No 0x458"
  elif use_live and _is_finite_num(live_energy) and _is_finite_num(live_soc) and float(live_soc) < MIN_EST_SOC_PCT:
    road_health = "SoC <20%"
  else:
    road_health = "--"

  # 3) home_kwh (single priority number)
  if _is_finite_num(energy):
    home_kwh = f"{float(energy):.1f} kWh"
  elif fallback_enabled and _is_finite_num(soc):
    est_rem = rated_kwh * (float(soc) / 100.0)
    home_kwh = f"~{est_rem:.1f} kWh"
  elif _is_finite_num(soc):
    home_kwh = f"{float(soc):.0f}% SoC"
  else:
    home_kwh = "--"

  # 4) home_health (single priority number)
  if _is_finite_num(est_pct):
    home_health = f"{float(est_pct):.1f}%"
  elif out_of_range and _is_finite_num(est_full):
    home_health = "Check pack"
  elif not has_458 and _LIVE["seen_24c"]:
    home_health = "No 0x458"
  else:
    home_health = "--"

  # 5) galaxy_kwh (2.5rem bold hero readout)
  if _is_finite_num(energy):
    galaxy_kwh = f"{float(energy):.1f} kWh"
  elif fallback_enabled and _is_finite_num(soc):
    est_rem = rated_kwh * (float(soc) / 100.0)
    galaxy_kwh = f"~{est_rem:.1f} kWh"
  elif _is_finite_num(soc):
    galaxy_kwh = f"{float(soc):.1f}% SoC"
  else:
    galaxy_kwh = "--"

  # 6) galaxy_soh (2.5rem bold hero readout above sparkline)
  if _is_finite_num(est_pct):
    galaxy_soh = f"{float(est_pct):.1f}%"
  elif out_of_range and _is_finite_num(est_full):
    galaxy_soh = "Check pack"
  elif not has_458 and _LIVE["seen_24c"]:
    galaxy_soh = "No 0x458"
  else:
    galaxy_soh = "--"

  # 7) galaxy_details (secondary telemetry moved off the hero numbers)
  temp_txt = _temp_str(pack_c, settings)
  detail_parts = []
  if _is_finite_num(soc):
    src_suffix = f" {soc_src}" if soc_src in ("disp", "bms") else " SoC"
    detail_parts.append(f"{float(soc):.1f}%{src_suffix}")
  if out_of_range and _is_finite_num(est_full):
    detail_parts.append(f"Check pack: {float(est_full):.1f}/{rated_kwh:.0f} kWh")
  elif _is_finite_num(est_full):
    detail_parts.append(f"{float(est_full):.1f}/{rated_kwh:.0f} kWh")
  elif not has_458 and _LIVE["seen_24c"]:
    detail_parts.append("no 0x458 (SoH needs UDS 0x490C)")
  if _is_finite_num(pack_c):
    detail_parts.append(temp_txt)
  if _is_finite_num(volt):
    detail_parts.append(f"{float(volt):.0f}V")
  galaxy_details = " | ".join(detail_parts) if detail_parts else f"Waiting for bus-0 CAN ({rated_kwh:.0f} kWh pack)"

  # 8) signal_status
  signal_status = _signal_status(_LIVE)

  # 9) daily_summary (concise hero readout on galaxy_history)
  days = len(entries)
  if days >= 1:
    last_k = entries[-1][1]["k"]
    pct = float(last_k) / rated_kwh * 100.0
    if MIN_HEALTH_PCT <= pct <= MAX_HEALTH_PCT:
      daily_summary = f"{float(last_k):.1f} kWh ({pct:.1f}%) | {days}d"
    else:
      daily_summary = f"{float(last_k):.1f} kWh ({days}d)"
  else:
    daily_summary = "0 days logged"

  return {
    "road_kwh": _clamp_str(road_kwh),
    "road_health": _clamp_str(road_health),
    "home_kwh": _clamp_str(home_kwh),
    "home_health": _clamp_str(home_health),
    "galaxy_kwh": _clamp_str(galaxy_kwh),
    "galaxy_soh": _clamp_str(galaxy_soh),
    "galaxy_details": _clamp_str(galaxy_details),
    "signal_status": _clamp_str(signal_status),
    "daily_summary": _clamp_str(daily_summary),
    "health_chart": health_chart,
    "kwh_chart": kwh_chart,
  }


def handle(event, data, context):
  now_mono = time.monotonic()
  wall_now = time.time()

  if event == "startup":
    _reset_live()
    out = _format_output(context)
    _LIVE["last_output"] = out
    return out

  if event == "action":
    if isinstance(data, dict) and data.get("id") == "clear_log":
      context.state["daily"] = {}
      context.state.pop("last", None)
      _reset_live()
      _prune_and_save(context, now_mono)
      out = _format_output(context)
      _LIVE["last_output"] = out
      return out
    return None

  if event == "can":
    frames = data.get("frames") if isinstance(data, dict) else None
    if _parse_can_batch(frames, _LIVE):
      _LIVE["last_can_mono"] = now_mono
      _LIVE["stale"] = False
      settings = context.settings if isinstance(context.settings, dict) else {}
      rated_kwh = _rated_pack_kwh(settings)
      soc, soc_src = _active_soc(_LIVE)
      energy = _LIVE["energy_kwh"]
      est_full, est_pct, _ = _compute_estimate(energy, soc, rated_kwh)
      is_new_date = _record_daily(context, wall_now, soc, energy, est_full, est_pct, _LIVE["pack_c"])
      _update_last(
        context.state,
        wall_now,
        soc,
        soc_src,
        energy,
        est_full,
        est_pct,
        _LIVE["pack_c"],
        _LIVE["coolant_c"],
        _LIVE["volt"],
        _is_finite_num(energy),
      )
      if _LIVE["dirty"] and (is_new_date or _LIVE["last_save_mono"] is None or now_mono - _LIVE["last_save_mono"] >= SAVE_INTERVAL_S):
        _prune_and_save(context, now_mono)
    out = _format_output(context)
    if out == _LIVE["last_output"]:
      return None
    _LIVE["last_output"] = out
    return out

  if event == "tick":
    if _LIVE["last_can_mono"] is not None and now_mono - _LIVE["last_can_mono"] > STALE_AFTER_S:
      _LIVE["stale"] = True
    if _LIVE["dirty"] and (_LIVE["last_save_mono"] is None or now_mono - _LIVE["last_save_mono"] >= SAVE_INTERVAL_S):
      _prune_and_save(context, now_mono)
    out = _format_output(context)
    if out == _LIVE["last_output"]:
      return None
    _LIVE["last_output"] = out
    return out

  if event == "offroad":
    if _LIVE["dirty"]:
      _prune_and_save(context, now_mono)
    out = _format_output(context)
    _LIVE["last_output"] = out
    return out

  return None
