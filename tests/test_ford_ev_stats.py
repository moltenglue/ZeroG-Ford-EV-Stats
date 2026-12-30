"""Unit tests for the ford-ev-stats ZeroG Extension service.

Run with: STARPILOT=/tmp/StarPilot-testing python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MODULE_DIR = ROOT / "modules" / "ford-ev-stats"
SERVICE_PATH = MODULE_DIR / "files" / "extension" / "service.py"
MANIFEST_PATH = MODULE_DIR / "module.json"


def pack_motorola(buf: bytearray, start: int, length: int, raw: int) -> None:
  """Pack an unsigned big-endian (DBC @0) field where start is the MSB bit index."""
  bit = start
  for shift in range(length - 1, -1, -1):
    byte, b = divmod(bit, 8)
    if (raw >> shift) & 1:
      buf[byte] |= 1 << b
    else:
      buf[byte] &= ~(1 << b)
    bit = (byte + 1) * 8 + 7 if b == 0 else bit - 1


def make_07a(volt: float | None = 398.0, raw_override: int | None = None) -> dict:
  buf = bytearray(8)
  raw = raw_override if raw_override is not None else round(volt / 0.5)
  pack_motorola(buf, 17, 10, raw)
  return {"bus": 0, "address": 0x07A, "data": buf.hex(), "timestamp": 1}


def make_24b(coolant_c: float | None = 22.0, raw_override: int | None = None) -> dict:
  buf = bytearray(8)
  raw = raw_override if raw_override is not None else round((coolant_c + 60.0) / 0.5)
  pack_motorola(buf, 41, 8, raw)
  return {"bus": 0, "address": 0x24B, "data": buf.hex(), "timestamp": 1}


def make_24c(soc_bms: float | None = 70.0, soc_disp: float | None = 72.0,
             pack_c: float | None = 24.0, raw_bms: int | None = None,
             raw_disp: int | None = None, raw_temp: int | None = None) -> dict:
  buf = bytearray(8)
  rb = raw_bms if raw_bms is not None else (0 if soc_bms is None else round(soc_bms / 0.01))
  rd = raw_disp if raw_disp is not None else (0 if soc_disp is None else round(soc_disp / 0.5))
  rt = raw_temp if raw_temp is not None else (0 if pack_c is None else round((pack_c + 50.0) / 0.5))
  pack_motorola(buf, 29, 14, rb)
  pack_motorola(buf, 55, 8, rd)
  pack_motorola(buf, 9, 10, rt)
  return {"bus": 0, "address": 0x24C, "data": buf.hex(), "timestamp": 1}


def make_458(energy_kwh: float | None = 92.4, raw_override: int | None = None) -> dict:
  buf = bytearray(8)
  raw = raw_override if raw_override is not None else round(energy_kwh / 0.05)
  pack_motorola(buf, 31, 12, raw)
  return {"bus": 0, "address": 0x458, "data": buf.hex(), "timestamp": 1}


def load_service():
  import types
  code = SERVICE_PATH.read_bytes()
  mod = types.ModuleType("ford_ev_stats_service")
  mod.__file__ = str(SERVICE_PATH)
  exec(compile(code, str(SERVICE_PATH), "exec"), vars(mod))
  return mod


def load_zerog_output_validator():
  starpilot = os.environ.get("STARPILOT")
  if starpilot and Path(starpilot).is_dir():
    if starpilot not in sys.path:
      sys.path.insert(0, starpilot)
    from openpilot.starpilot.software import zerog_services
    return zerog_services.output
  return None


class FakeContext:
  def __init__(self, settings: dict | None = None, state: dict | None = None):
    self.settings = dict(settings or {})
    self.state = dict(state or {})
    self.saves = 0

  def save(self):
    raw = json.dumps(self.state, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > 8192:
      raise ValueError(f"State exceeded 8192 bytes: {len(raw)}")
    self.saves += 1


class FordEvStatsTest(unittest.TestCase):
  def setUp(self):
    self.manifest = json.loads(MANIFEST_PATH.read_bytes())
    self.defaults = {row["id"]: row["default"] for row in self.manifest["settings"]}
    self.svc = load_service()
    self.validate_output = load_zerog_output_validator()

  def check_contract(self, out):
    if out is None:
      return
    self.assertIsInstance(out, dict)
    self.assertLessEqual(len(out), 32)
    encoded = json.dumps(out, separators=(",", ":"), allow_nan=False).encode()
    self.assertLessEqual(len(encoded), 8192)
    for k, v in out.items():
      self.assertTrue(k.isidentifier() and len(k) <= 64, k)
      if isinstance(v, list):
        self.assertLessEqual(len(v), 64)
        for item in v:
          self.assertIn(type(item), (int, float))
      else:
        self.assertIn(type(v), (int, float, bool, str))
        self.assertLessEqual(len(str(v)), 128)
        self.assertTrue(all(32 <= ord(ch) < 127 for ch in str(v)), f"Non-ASCII in {k}: {v!r}")
    if self.validate_output is not None:
      self.validate_output(out)

  def test_motorola_round_trip(self):
    f07a = bytes.fromhex(make_07a(398.5)["data"])
    self.assertAlmostEqual(self.svc.motorola(f07a, 17, 10) * 0.5, 398.5)

    f24b = bytes.fromhex(make_24b(23.5)["data"])
    self.assertAlmostEqual(self.svc.motorola(f24b, 41, 8) * 0.5 - 60.0, 23.5)

    f24c = bytes.fromhex(make_24c(soc_bms=69.75, soc_disp=72.5, pack_c=26.5)["data"])
    self.assertAlmostEqual(self.svc.motorola(f24c, 29, 14) * 0.01, 69.75)
    self.assertAlmostEqual(self.svc.motorola(f24c, 55, 8) * 0.5, 72.5)
    self.assertAlmostEqual(self.svc.motorola(f24c, 9, 10) * 0.5 - 50.0, 26.5)

    f458 = bytes.fromhex(make_458(91.35)["data"])
    self.assertAlmostEqual(self.svc.motorola(f458, 31, 12) * 0.05, 91.35)

    self.assertIsNone(self.svc.motorola(b"\x01\x02", 31, 12))

  def test_lightning_live_decode_and_estimate(self):
    ctx = FakeContext(self.defaults)
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):  # 2025-12-30 UTC
      out = self.svc.handle("startup", {}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "--")

      frames = [make_07a(398.0), make_24b(21.0), make_24c(soc_bms=70.0, soc_disp=72.0, pack_c=25.0), make_458(92.45)]
      out = self.svc.handle("can", {"frames": frames}, ctx)
      self.check_contract(out)

      self.assertEqual(out["road_kwh"], "92.5 kWh")
      self.assertEqual(out["road_health"], "98.0%")
      self.assertEqual(out["home_kwh"], "92.5 kWh")
      self.assertEqual(out["home_health"], "98.0%")
      self.assertEqual(out["galaxy_kwh"], "92.5 kWh")
      self.assertEqual(out["galaxy_soh"], "98.0%")
      self.assertIn("72.0% disp", out["galaxy_details"])
      self.assertIn("128.4/131 kWh", out["galaxy_details"])
      self.assertIn("398V", out["galaxy_details"])
      self.assertIn("0x24C:OK(disp)", out["signal_status"])
      self.assertIn("0x458:OK", out["signal_status"])
      self.assertIn("398V", out["signal_status"])
      self.assertEqual(ctx.saves, 1)
      self.assertIn("2025-12-30", ctx.state["daily"])
      rec = ctx.state["daily"]["2025-12-30"]
      self.assertAlmostEqual(rec["k"], 128.4, places=1)
      self.assertAlmostEqual(rec["h"], 98.0, places=1)
      self.assertAlmostEqual(rec["t"], 25.0, places=1)
      self.assertEqual(rec["n"], 1)

  def test_sentinel_rejection_and_mach_e_zero_guards(self):
    ctx = FakeContext(dict(self.defaults, packProfile="Mustang Mach-E ER (91 kWh)"))
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
      self.svc.handle("startup", {}, ctx)
      # Invalid sentinels on 0x24C (16382 SNA BMS SoC, 1022 pack temp fault) and 0x458 (0xFFF SNA)
      bad_frames = [
        make_07a(raw_override=1022),
        make_24b(raw_override=255),
        make_24c(raw_bms=16382, raw_disp=255, raw_temp=1022),
        make_458(raw_override=0xFFF),
      ]
      out = self.svc.handle("can", {"frames": bad_frames}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "--")
      self.assertIn("0x24C:INV", out["signal_status"])
      self.assertIn("0x458:INV", out["signal_status"])

      # Mach-E with valid BMS SoC, zeroed byte 6 (disp), and zeroed 0x458 arriving BEFORE 0x24C
      mache_frames = [
        make_458(raw_override=0),
        make_24c(soc_bms=68.5, raw_disp=0, pack_c=20.0),
        make_07a(362.0),
      ]
      out = self.svc.handle("can", {"frames": mache_frames}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "68% SoC")
      self.assertEqual(out["road_health"], "No 0x458")
      self.assertIn("no 0x458", out["galaxy_details"])
      self.assertIn("0x24C:OK(bms)", out["signal_status"])
      self.assertIn("0x458:ZERO", out["signal_status"])
      self.assertNotIn("daily", ctx.state)

  def test_fallback_estimation_opt_in_does_not_log_daily(self):
    settings = dict(self.defaults, packProfile="Mustang Mach-E ER (91 kWh)", estimateKwhFallback=True)
    ctx = FakeContext(settings)
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_bms=50.0, raw_disp=0, pack_c=18.0)]}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "~45.5 kWh")
      self.assertEqual(out["road_health"], "No 0x458")
      self.assertNotIn("daily", ctx.state)

  def test_pack_profiles_and_mismatch_warning(self):
    for profile, rated in self.svc.PACK_PROFILES.items():
      settings = dict(self.defaults, packProfile=profile)
      ctx = FakeContext(settings)
      with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
        self.svc.handle("startup", {}, ctx)
        out = self.svc.handle("can", {"frames": [make_24c(soc_disp=80.0), make_458(rated * 0.80)]}, ctx)
        self.check_contract(out)
        self.assertEqual(out["road_health"], "100.0%", profile)

    # Custom slider
    ctx = FakeContext(dict(self.defaults, packProfile="Custom (use slider below)", customPackKwh=100))
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=50.0), make_458(48.0)]}, ctx)
      self.assertEqual(out["road_health"], "96.0%")

    # Wrong preset: Lightning ER energy (128 kWh full) on Mach-E SR NCM (70 kWh) -> >115%
    ctx = FakeContext(dict(self.defaults, packProfile="Mustang Mach-E SR NCM (70 kWh)"))
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=80.0), make_458(102.4)]}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_health"], "Check pack")
      self.assertEqual(out["galaxy_soh"], "Check pack")
      self.assertIn("Check pack", out["galaxy_details"])
      self.assertAlmostEqual(ctx.state["daily"]["2025-12-30"]["k"], 128.0, places=1)
      self.assertNotIn("h", ctx.state["daily"]["2025-12-30"])

  def test_daily_averaging_and_multi_day_charts(self):
    ctx = FakeContext(self.defaults)
    day1 = 1767052800.0  # 2025-12-30
    day2 = day1 + 86400
    with mock.patch.object(self.svc.time, "time", return_value=day1), \
         mock.patch.object(self.svc.time, "monotonic", return_value=10.0):
      self.svc.handle("startup", {}, ctx)
      # Sample 1: 80% SoC, 102.4 kWh -> 128.0 full kWh
      self.svc.handle("can", {"frames": [make_24c(soc_disp=80.0, pack_c=20.0), make_458(102.4)]}, ctx)
    with mock.patch.object(self.svc.time, "time", return_value=day1 + 10), \
         mock.patch.object(self.svc.time, "monotonic", return_value=20.0):
      # Sample 2: 50% SoC, 65.0 kWh -> 130.0 full kWh (same day -> mean 129.0)
      self.svc.handle("can", {"frames": [make_24c(soc_disp=50.0, pack_c=24.0), make_458(65.0)]}, ctx)
      rec1 = ctx.state["daily"]["2025-12-30"]
      self.assertEqual(rec1["n"], 2)
      self.assertAlmostEqual(rec1["k"], 129.0, places=2)
      self.assertAlmostEqual(rec1["t"], 22.0, places=1)
      # Save was rate-limited on second sample (10s < 60s)
      self.assertEqual(ctx.saves, 1)
    with mock.patch.object(self.svc.time, "time", return_value=day2), \
         mock.patch.object(self.svc.time, "monotonic", return_value=30.0):
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=60.0, pack_c=25.0), make_458(76.2)]}, ctx)
      self.check_contract(out)
      # New date triggers immediate save
      self.assertEqual(ctx.saves, 2)
      self.assertEqual(out["kwh_chart"], [129.0, 127.0])
      self.assertEqual(len(out["health_chart"]), 2)
      self.assertIn("| 2d", out["daily_summary"])

  def test_unsynced_clock_guard(self):
    ctx = FakeContext(self.defaults)
    with mock.patch.object(self.svc.time, "time", return_value=1000.0):  # 1970
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=70.0), make_458(90.0)]}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "90.0 kWh")
      self.assertNotIn("daily", ctx.state)
      self.assertNotIn("date", ctx.state.get("last", {}))

  def test_storage_pruning_under_220_days(self):
    ctx = FakeContext(self.defaults)
    start_ts = 1735689600.0  # 2025-01-01 UTC
    mono = 1.0
    self.svc.handle("startup", {}, ctx)
    for d in range(220):
      with mock.patch.object(self.svc.time, "time", return_value=start_ts + d * 86400), \
           mock.patch.object(self.svc.time, "monotonic", return_value=mono):
        out = self.svc.handle("can", {"frames": [make_24c(soc_disp=75.0, pack_c=22.0), make_458(95.0 - (d % 5) * 0.2)]}, ctx)
        self.check_contract(out)
      mono += 100.0
    raw = json.dumps(ctx.state, separators=(",", ":"), allow_nan=False).encode()
    self.assertLessEqual(len(raw), 7200)
    self.assertLessEqual(len(ctx.state["daily"]), 120)
    self.assertEqual(len(out["kwh_chart"]), 64)
    self.assertEqual(len(out["health_chart"]), 64)

  def test_non_bus0_malformed_and_clear_action(self):
    ctx = FakeContext(self.defaults)
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0):
      initial = self.svc.handle("startup", {}, ctx)
      self.assertEqual(initial["road_kwh"], "--")
      bad = [
        {"bus": 1, "address": 0x458, "data": make_458(90.0)["data"], "timestamp": 1},
        {"bus": 0, "address": 0x458, "data": "ZZZZ", "timestamp": 1},
        {"bus": 0, "address": 0x458, "data": "0102", "timestamp": 1},
        "not-a-dict",
        {"bus": 0, "address": 0x999, "data": "0011223344556677", "timestamp": 1},
      ]
      out = self.svc.handle("can", {"frames": bad}, ctx)
      self.assertIsNone(out)
      self.assertEqual(ctx.saves, 0)

      # Populate then clear
      self.svc.handle("can", {"frames": [make_24c(soc_disp=70.0), make_458(91.0)]}, ctx)
      self.assertTrue(ctx.state["daily"])
      out = self.svc.handle("action", {"id": "clear_log"}, ctx)
      self.check_contract(out)
      self.assertEqual(ctx.state["daily"], {})
      self.assertNotIn("last", ctx.state)
      self.assertEqual(out["kwh_chart"], [])
      self.assertEqual(out["road_kwh"], "--")

  def test_temp_unit_and_stale_and_offroad(self):
    ctx = FakeContext(dict(self.defaults, tempUnit="C", roadShowSocPct=True))
    with mock.patch.object(self.svc.time, "time", return_value=1767052800.0), \
         mock.patch.object(self.svc.time, "monotonic", return_value=10.0):
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=70.0, pack_c=22.0), make_458(90.0)]}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "90.0kWh 70%")
      self.assertIn("22C", out["galaxy_details"])
    with mock.patch.object(self.svc.time, "time", return_value=1767052845.0), \
         mock.patch.object(self.svc.time, "monotonic", return_value=55.0):
      out = self.svc.handle("tick", {"time": 55.0}, ctx)
      self.check_contract(out)
      self.assertIn("STALE", out["signal_status"])
    with mock.patch.object(self.svc.time, "time", return_value=1767052850.0), \
         mock.patch.object(self.svc.time, "monotonic", return_value=60.0):
      out = self.svc.handle("offroad", {}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "90.0kWh 70%")


if __name__ == "__main__":
  unittest.main()
