"""Unit tests for the ford-ev-stats ZeroG Extension service (v0.3.0, kWh-only).

Run with: STARPILOT=/tmp/StarPilot-testing python3 -B -m unittest discover -s tests -v
"""
import json
import os
import sys
import types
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

  def test_lightning_live_decode(self):
    ctx = FakeContext(self.defaults)
    out = self.svc.handle("startup", {}, ctx)
    self.check_contract(out)
    self.assertEqual(
      set(out.keys()),
      {"road_kwh", "home_kwh", "home_pack", "galaxy_kwh", "galaxy_details", "signal_status"},
    )
    self.assertEqual(out["road_kwh"], "--")
    self.assertEqual(out["home_pack"], "Waiting CAN")

    frames = [make_07a(398.0), make_24b(21.0), make_24c(soc_bms=70.0, soc_disp=72.0, pack_c=25.0), make_458(92.45)]
    out = self.svc.handle("can", {"frames": frames}, ctx)
    self.check_contract(out)

    self.assertEqual(
      set(out.keys()),
      {"road_kwh", "home_kwh", "home_pack", "galaxy_kwh", "galaxy_details", "signal_status"},
    )
    self.assertEqual(out["road_kwh"], "92.5 kWh")
    self.assertEqual(out["home_kwh"], "92.5 kWh")
    self.assertEqual(out["home_pack"], "72% | 77F")
    self.assertEqual(out["galaxy_kwh"], "92.5 kWh")
    self.assertEqual(out["galaxy_details"], "72.0% disp | 77F | 398V")
    self.assertEqual(out["signal_status"], "0x458:OK 0x24C:OK(disp) 0x07A:OK 0x24B:OK 398V")
    self.assertEqual(ctx.saves, 1)
    self.assertNotIn("daily", ctx.state)
    self.assertEqual(set(ctx.state.keys()), {"last"})
    self.assertNotIn("full_kwh", ctx.state["last"])
    self.assertNotIn("health_pct", ctx.state["last"])
    self.assertNotIn("date", ctx.state["last"])
    self.assertAlmostEqual(ctx.state["last"]["energy"], 92.5, places=1)

  def test_sentinel_rejection_and_mach_e_zero_guards(self):
    ctx = FakeContext(dict(self.defaults, packProfile="Mustang Mach-E ER (91 kWh)"))
    self.svc.handle("startup", {}, ctx)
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
    self.assertIn("0x07A:INV", out["signal_status"])
    self.assertIn("0x24B:INV", out["signal_status"])

    # Mach-E with valid BMS SoC, zeroed byte 6 (disp), and zeroed 0x458 arriving BEFORE 0x24C
    mache_frames = [
      make_458(raw_override=0),
      make_24c(soc_bms=68.5, raw_disp=0, pack_c=20.0),
      make_07a(362.0),
    ]
    out = self.svc.handle("can", {"frames": mache_frames}, ctx)
    self.check_contract(out)
    self.assertEqual(out["road_kwh"], "68% SoC")
    self.assertEqual(out["home_kwh"], "68% SoC")
    self.assertEqual(out["galaxy_kwh"], "68.5% SoC")
    self.assertIn("0x458 absent", out["galaxy_details"])
    self.assertIn("0x458:ZERO", out["signal_status"])
    self.assertIn("0x24C:OK(bms)", out["signal_status"])
    self.assertNotIn("daily", ctx.state)

  def test_fallback_estimation_opt_in_and_pack_profiles(self):
    for profile, rated in self.svc.PACK_PROFILES.items():
      settings = dict(self.defaults, packProfile=profile, estimateKwhFallback=True)
      ctx = FakeContext(settings)
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_bms=50.0, raw_disp=0, pack_c=18.0)]}, ctx)
      self.check_contract(out)
      expected = f"~{rated * 0.5:.1f} kWh"
      self.assertEqual(out["road_kwh"], expected, profile)
      self.assertEqual(out["home_kwh"], expected, profile)
      self.assertEqual(out["galaxy_kwh"], expected, profile)
      self.assertIn(f"~est ({rated:.0f} kWh pack)", out["galaxy_details"], profile)

    # Custom slider with roadShowSocPct=True
    ctx = FakeContext(dict(
      self.defaults,
      packProfile="Custom (use slider below)",
      customPackKwh=100,
      estimateKwhFallback=True,
      roadShowSocPct=True,
    ))
    self.svc.handle("startup", {}, ctx)
    out = self.svc.handle("can", {"frames": [make_24c(soc_bms=45.0, raw_disp=0, pack_c=18.0)]}, ctx)
    self.check_contract(out)
    self.assertEqual(out["road_kwh"], "~45.0kWh 45%")
    self.assertEqual(out["galaxy_kwh"], "~45.0 kWh")

  def test_legacy_v02_state_migration(self):
    legacy_state = {
      "daily": {"2025-12-30": {"k": 128.4, "h": 98.0, "t": 25.0, "n": 4}},
      "last": {
        "soc": 72.0,
        "soc_src": "disp",
        "energy": 91.8,
        "full_kwh": 127.5,
        "health_pct": 97.3,
        "pack_c": 24.0,
        "volt": 398.0,
        "has_458": True,
        "date": "2025-12-30",
      },
    }
    ctx = FakeContext(self.defaults, state=legacy_state)
    out = self.svc.handle("startup", {}, ctx)
    self.check_contract(out)
    self.assertEqual(out["road_kwh"], "91.8 kWh")
    self.assertEqual(out["galaxy_kwh"], "91.8 kWh")
    self.assertEqual(out["home_pack"], "72% | 75F")

    with mock.patch.object(self.svc.time, "monotonic", return_value=10.0):
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=71.0, pack_c=24.0), make_458(90.5)]}, ctx)
      self.check_contract(out)
    self.assertEqual(ctx.saves, 1)
    self.assertNotIn("daily", ctx.state)
    self.assertNotIn("full_kwh", ctx.state["last"])
    self.assertNotIn("health_pct", ctx.state["last"])
    self.assertNotIn("date", ctx.state["last"])
    self.assertAlmostEqual(ctx.state["last"]["energy"], 90.5, places=1)

  def test_save_rate_limiting_and_offroad(self):
    ctx = FakeContext(self.defaults)
    with mock.patch.object(self.svc.time, "monotonic", return_value=10.0):
      self.svc.handle("startup", {}, ctx)
      self.svc.handle("can", {"frames": [make_24c(soc_disp=80.0), make_458(102.4)]}, ctx)
      self.assertEqual(ctx.saves, 1)
    with mock.patch.object(self.svc.time, "monotonic", return_value=25.0):
      self.svc.handle("can", {"frames": [make_24c(soc_disp=79.0), make_458(101.0)]}, ctx)
      self.assertEqual(ctx.saves, 1)
    with mock.patch.object(self.svc.time, "monotonic", return_value=30.0):
      out = self.svc.handle("offroad", {}, ctx)
      self.check_contract(out)
      self.assertEqual(ctx.saves, 2)
      self.assertAlmostEqual(ctx.state["last"]["energy"], 101.0, places=1)

    with mock.patch.object(self.svc.time, "monotonic", return_value=100.0):
      self.svc.handle("can", {"frames": [make_24c(soc_disp=78.0), make_458(99.5)]}, ctx)
      self.assertEqual(ctx.saves, 3)

  def test_non_bus0_and_malformed_frames(self):
    ctx = FakeContext(self.defaults)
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
    self.assertIsNone(self.svc.handle("action", {"id": "clear_log"}, ctx))

  def test_temp_unit_stale_and_road_soc_toggle(self):
    ctx = FakeContext(dict(self.defaults, tempUnit="C", roadShowSocPct=True))
    with mock.patch.object(self.svc.time, "monotonic", return_value=10.0):
      self.svc.handle("startup", {}, ctx)
      out = self.svc.handle("can", {"frames": [make_24c(soc_disp=70.0, pack_c=22.0), make_458(90.0)]}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "90.0kWh 70%")
      self.assertEqual(out["home_pack"], "70% | 22C")
      self.assertIn("22C", out["galaxy_details"])
    with mock.patch.object(self.svc.time, "monotonic", return_value=55.0):
      out = self.svc.handle("tick", {"time": 55.0}, ctx)
      self.check_contract(out)
      self.assertIn("STALE", out["signal_status"])
    with mock.patch.object(self.svc.time, "monotonic", return_value=60.0):
      out = self.svc.handle("offroad", {}, ctx)
      self.check_contract(out)
      self.assertEqual(out["road_kwh"], "90.0kWh 70%")

  def test_manifest_has_no_soh_or_unused_permissions(self):
    ext = self.manifest["extension"]
    self.assertEqual(self.manifest["version"], "0.3.0")
    self.assertNotIn("actions", ext["access"])
    self.assertNotIn("action", ext["service"]["events"])
    self.assertNotIn("testedOn", self.manifest)
    for row in self.manifest["settings"]:
      text = f"{row['id']} {row['label']}".lower()
      for banned in ("soh", "health", "daily"):
        self.assertNotIn(banned, text, f"Unexpected {banned!r} in setting {row['id']}")
    for view in ext["views"]:
      text = f"{view['id']} {view['title']} {view.get('text', '')}".lower()
      for banned in ("soh", "health", "daily"):
        self.assertNotIn(banned, text, f"Unexpected {banned!r} in view {view['id']}")
      self.assertNotIn("chart", view)
      self.assertNotIn("action", view)

    ctx = FakeContext(self.defaults)
    out = self.svc.handle("startup", {}, ctx)
    self.check_contract(out)
    for view in ext["views"]:
      if "key" in view:
        self.assertIn(view["key"], out, f"Missing output key for view {view['id']}")


if __name__ == "__main__":
  unittest.main()
