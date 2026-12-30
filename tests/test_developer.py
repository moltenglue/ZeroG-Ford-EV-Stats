"""Set STARPILOT to a trusted release checkout, then run python3 -m unittest discover -s tests."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


class DeveloperTools(unittest.TestCase):
  def setUp(self):
    self.checkout = Path(os.environ["STARPILOT"]).resolve(strict=True)
    root = Path(__file__).resolve().parents[1]
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.repo = Path(tmp.name)
    for file in ("zerog.py", "catalog.py", "studio.py", "studio.html"):
      shutil.copy(root / file, self.repo)
    self.run_tool("create", "dashboard", "--kind", "dashboard")

  def run_tool(self, *args, success=True):
    result = subprocess.run([sys.executable, "-B", "zerog.py", *args], cwd=self.repo, timeout=30, capture_output=True, text=True, check=False,
                            env=dict(os.environ, STARPILOT=str(self.checkout)))
    self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
    return json.loads(result.stdout or result.stderr)

  def test_radar_api_versions(self):
    for version, expected in ((1, 7), (2, 11)):
      key = f"radar{version}"
      args = ["--radar-api", "2"] if version == 2 else []
      self.run_tool("create", key, "--kind", "radar", "--platform", "DODGE_INTREPID_2003", "--dashcam", *args)
      source = (self.repo / "modules" / key / "files/radar.py").read_text()
      self.assertEqual("fingerprint" in source, version == 2)
      result = self.run_tool("test", key)
      self.assertEqual(result["results"][0]["format"], expected)
    old = self.repo / "old/openpilot/starpilot"
    old.mkdir(parents=True)
    (old / "zerog_api.json").write_text('{"Radar":1,"Port":1,"ExternalPort":1}')
    report = self.run_tool("test", "radar2", "--against", "old", success=False)
    self.assertIn("Radar API 2", report["results"][-1]["error"])

  def test_signal_dashboard(self):
    self.run_tool("create", "scope", "--kind", "dashboard", "--signal", "vehicle.vEgo")
    path = self.repo / "modules/scope/module.json"
    spec = json.loads(path.read_bytes())["extension"]
    self.assertEqual(spec["service"]["mode"], "parked")
    self.assertEqual(spec["service"]["events"], ["startup", "vehicle", "action"])
    self.assertIn("vehicle", spec["access"])
    self.assertNotIn("driving", spec["access"])
    (self.repo / "samples").write_text('{"event":"vehicle","data":{"vEgo":12.5}}\n{"event":"vehicle","data":{"vEgo":18}}\n'
                                        '{"event":"action","data":{"name":"reset"}}\n')
    result = self.run_tool("replay", "scope", "--events", "samples", "--allow-code")
    self.assertEqual(result["results"][1]["data"], {"value": 18, "history": [12.5, 18]})
    self.assertEqual(result["results"][2]["data"]["history"], [])
    self.run_tool("create", "invalid", "--kind", "dashboard", "--signal", "vehicle.unknown", success=False)
    self.assertFalse((self.repo / "modules/invalid").exists())

  def test_manifest_form(self):
    from argparse import Namespace
    from unittest.mock import patch
    import studio
    import zerog

    args = Namespace(starpilot=self.checkout, against=[], device=None)
    path = self.repo / "modules/dashboard/module.json"
    original = json.loads(path.read_bytes())
    private = {"type": "secret", "id": "endpoint", "label": "Endpoint", "default": ""}
    original["settings"].append(private)
    path.write_text(json.dumps(original))
    with patch.object(zerog, "ROOT", self.repo), patch.object(zerog, "CATALOG", self.repo / "catalog.py"):
      def call(action, **payload):
        return studio.dispatch(zerog, args, dict(id="dashboard", action=action, **payload))

      inspected = call("inspect")
      self.assertNotIn(private, inspected["item"]["settings"])
      digest = inspected["revision"]
      changes = {"description": "Cornering and navigation", "testedOn": ["7.1.5"],
                 "service": {"events": ["action", "vehicle"], "mode": "parked", "period": 10},
                 "toggles": [{"id": "history", "label": "Plot history", "default": True}],
                 "views": {"summary": {"when": "history", "unit": " m/s", "accent": "#9372af"}}}
      call("save", changes=changes, revision=digest)
      saved = json.loads(path.read_bytes())
      self.assertIn(private, saved["settings"])
      self.assertEqual(saved["description"], changes["description"])
      self.assertIn("vehicle", saved["extension"]["access"])
      self.assertEqual(saved["extension"]["views"][0]["when"], "history")
      self.assertEqual(saved["extension"]["views"][1], original["extension"]["views"][1])
      self.assertFalse((self.repo / "zerog.json").exists())
      with self.assertRaisesRegex(ValueError, "changed on disk"):
        call("save", changes={"name": "Stale"}, revision=digest)
      digest = call("inspect")["revision"]
      for invalid in ({"id": "elsewhere"}, {"service": {"period": 0}}, {"views": {"summary": {"when": "missing"}}},
                      {"toggles": [{"id": "endpoint", "label": "Hide", "default": False}]}, {"testedOn": ["invalid"]}):
        with self.assertRaises(ValueError):
          call("save", changes=invalid, revision=digest)
        self.assertEqual(json.loads(path.read_bytes()), saved)
      call("catalog")
      self.assertTrue((self.repo / "zerog.json").is_file())
      other = self.repo / "outside"
      path.rename(other)
      path.symlink_to(other)
      with self.assertRaises(ValueError):
        call("save", changes={"name": "Linked"}, revision=digest)
      self.assertEqual(json.loads(other.read_bytes()), saved)


  def test_settings(self):
    settings = self.repo / "settings.json"
    for value in ({"unknown": True}, {"active": 1}):
      settings.write_text(json.dumps(value))
      error = self.run_tool("preview", "dashboard", "--settings", str(settings), success=False)
      self.assertIn("invalid value", error["error"])
    settings.write_text('{"active": false}')
    skipped = self.run_tool("simulate", "dashboard", "--settings", str(settings), "--allow-code")
    self.assertEqual(skipped["results"], [])
    self.assertIn("active", skipped["skipped"])

  def test_preview_retains_last_output(self):
    service = self.repo / "modules/dashboard/files/extension/service.py"
    service.write_text('def handle(event, data, context):\n  if event == "startup":\n    return {"value": "<test>", "history": [2, 3, 1]}\n')
    result = self.run_tool("simulate", "dashboard", "--allow-code")
    self.assertEqual([row["event"] for row in result["results"]], ["startup", "tick"])
    self.assertEqual(result["results"][0]["data"], result["results"][1]["data"])
    (self.repo / "output.json").write_text(json.dumps(result))
    self.run_tool("preview", "dashboard", "--data", "output.json")
    svg = ET.parse(self.repo / "previews/Galaxy.svg")
    self.assertEqual(len(svg.findall(".//{*}polyline")), 1)
    self.assertIn("<test>", [node.text for node in svg.findall(".//{*}text")])
    self.assertFalse(svg.findall(".//{*}test"))

  def test_replay_preserves_earlier_values(self):
    service = self.repo / "modules/dashboard/files/extension/service.py"
    service.write_text('def handle(event, data, context):\n  context.state["value"] = event\n  return context.state\n')
    (self.repo / "events.jsonl").write_text('{"event":"startup"}\n{"event":"tick"}\n')
    result = self.run_tool("replay", "dashboard", "--allow-code", "--events", "events.jsonl")
    self.assertEqual([row["data"]["value"] for row in result["results"]], ["startup", "tick"])

  def test_focus_includes_dependencies_and_ignores_unrelated_drafts(self):
    import zipfile

    self.run_tool("create", "base", "--kind", "library")
    self.run_tool("create", "shared", "--kind", "library")
    self.run_tool("create", "draft")
    for name, dep in (("dashboard", "shared"), ("shared", "base")):
      path = self.repo / "modules" / name / "module.json"
      path.write_text(json.dumps(dict(json.loads(path.read_bytes()), depends={dep: "0.1.0"})))
    (self.repo / "modules/draft/module.json").write_text("{")
    catalog = self.repo / "zerog.json"
    catalog.write_text("untouched")
    result = self.run_tool("test", "dashboard")
    self.assertEqual(result["results"][0]["packages"], ["base", "dashboard", "shared"])
    self.run_tool("simulate", "dashboard", "--allow-code")
    self.run_tool("install", "dashboard", "--output", "upload.zip")
    with zipfile.ZipFile(self.repo / "upload.zip") as archive:
      self.assertFalse(any("/draft/" in f for f in archive.namelist()))
      self.assertEqual([m["id"] for m in json.loads(archive.read("zerog.json"))["modules"]], ["base", "dashboard", "shared"])
    self.assertEqual(catalog.read_text(), "untouched")
    all_modules = self.run_tool("test", success=False)
    self.assertIn("draft", all_modules["results"][0]["error"])

  def test_focus_never_omits_required_packages(self):
    manifest = self.repo / "modules/dashboard/module.json"
    manifest.write_text(json.dumps(dict(json.loads(manifest.read_bytes()), depends={"missing": "1.0.0"})))
    result = self.run_tool("test", "dashboard", success=False)
    self.assertIn("missing", result["results"][0]["error"])
    self.run_tool("install", "dashboard", "--output", "partial.zip", success=False)
    self.assertFalse((self.repo / "partial.zip").exists())

  def test_release_checks_keep_going_and_explain_missing_support(self):
    old = self.repo / "old/openpilot/starpilot"
    old.mkdir(parents=True)
    result = self.run_tool("test", "dashboard", "--against", "old", "--against", str(self.checkout), success=False)
    self.assertEqual([check["ok"] for check in result["results"]], [True, False, True])
    self.assertIn("ZeroG", result["results"][1]["error"])
    (old / "zerog_api.json").write_text('{"Port": 1, "ExternalPort": 1}')
    result = self.run_tool("test", "--against", "old", success=False)
    self.assertIn("dashboard", result["results"][1]["error"])
    self.assertIn("Extensions", result["results"][1]["error"])

  def test_service_prints_do_not_corrupt_preview_data(self):
    service = self.repo / "modules/dashboard/files/extension/service.py"
    service.write_text('print("loading")\ndef handle(event, data, context):\n  print(event)\n  return {"value": 1}\n')
    result = self.run_tool("simulate", "dashboard", "--allow-code")
    self.assertEqual(result["results"][-1]["data"], {"value": 1})

  def test_binding_and_direct_hook_preserve_recorded_stock(self):
    target = "openpilot.starpilot.ui.brand:home_description"
    self.run_tool("create", "ui", "--kind", "hook", "--target", target)
    folder = self.repo / "modules/ui"
    manifest = folder / "module.json"
    item = json.loads(manifest.read_bytes())
    self.assertEqual(item["extension"]["access"], ["python"])
    hook = folder / "files/extension/hooks.py"
    hook.write_text('def apply(next_call, settings, *args, **kwargs):\n  d = next_call(*args, **kwargs)\n  d["label"] = "edited"\n  return d\n')
    (self.repo / "events").write_text('{"stock": {"label": "original"}}\n')
    for direct in (False, True):
      if direct:
        item["hooks"] = item.pop("extension")["bindings"]
        manifest.write_text(json.dumps(item))
        hook.rename(folder / "files/hooks.py")
      data = self.run_tool("replay", "ui", "--binding", target, "--events", "events", "--allow-code")
      self.assertEqual(data["results"], [{"stock": {"label": "original"}, "result": {"label": "edited"}, "changed": True}])

  def test_workers_with_a_binding_and_older_release(self):
    self.run_tool("create", "pipeline", "--kind", "controller", "--with", "workers")
    folder = self.repo / "modules/pipeline"
    item = json.loads((folder / "module.json").read_bytes())
    spec = item["extension"]
    self.assertEqual({w["mode"] for w in spec["workers"].values()}, {"driving", "parked"})
    self.assertEqual(set(spec["access"]), {"driving", "python", "storage"})
    self.assertIn("lateral.controller", spec["bindings"])
    self.assertIn("longitudinal.controller", self.run_tool("api")["bindings"])
    self.assertEqual(self.run_tool("test", "pipeline")["results"][0]["format"], 14)
    old = self.repo / "old/openpilot/starpilot"
    old.mkdir(parents=True)
    (old / "zerog_api.json").write_text('{"Extensions":1,"Port":1,"ExternalPort":1}')
    report = self.run_tool("test", "pipeline", "--against", "old", success=False)
    self.assertIn("Workers API", report["results"][-1]["error"])
    (folder / "files/extension/worker_capture.py").write_text("def step(): pass")
    self.assertIn("step(context)", str(self.run_tool("test", "pipeline", success=False)))

  def test_head_pose_access_and_replay(self):
    self.run_tool("create", "wrong", "--kind", "hook", "--target", "home.render", "--head-pose", success=False)
    self.run_tool("create", "display", "--kind", "hook", "--target", "road.render", "--head-pose")
    folder = self.repo / "modules/display"
    spec = json.loads((folder / "module.json").read_bytes())["extension"]
    self.assertEqual(set(spec["access"]), {"python", "display", "head_pose"})
    self.assertEqual(self.run_tool("test", "display")["results"][0]["format"], 13)
    hook = folder / "files/extension/hooks.py"
    hook.write_text("""def apply(next_call, settings, *args, **kwargs):
  stock = next_call(*args, **kwargs)
  return next_call.head_pose.x if next_call.head_pose else stock
""")
    rows = self.repo / "rows"
    rows.write_text('{"stock":0,"head_pose":{"x":0.1,"y":0,"pitch":0,"yaw":0,"roll":0}}\n{"stock":0,"head_pose":null}\n')
    args = ("replay", "display", "--binding", "road.render", "--events", "rows", "--allow-code")
    results = self.run_tool(*args)["results"]
    self.assertEqual([r["result"] for r in results], [0.1, 0])
    self.assertEqual(results[0]["head_pose"]["x"], 0.1)
    self.assertIsNone(results[1]["head_pose"])
    rows.write_text('{"stock":0,"head_pose":{"x":0}}\n')
    self.run_tool(*args, success=False)
    old = self.repo / "old/openpilot/starpilot"
    old.mkdir(parents=True)
    (old / "zerog_api.json").write_text('{"Extensions":1,"Port":1,"ExternalPort":1}')
    report = self.run_tool("test", "display", "--against", "old", success=False)
    self.assertIn("HeadPose API", report["results"][-1]["error"])

  def test_replay_cannot_call_original_twice(self):
    self.run_tool("create", "wrapper", "--kind", "starport")
    hook = self.repo / "modules/wrapper/files/extension/hooks.py"
    hook.write_text('def apply(next_call, settings, *args, **kwargs):\n  next_call()\n  return next_call()\n')
    (self.repo / "rows").write_text('{"stock": 0}\n')
    result = self.run_tool("replay", "wrapper", "--binding", "starport.distance", "--events", "rows", "--allow-code", success=False)
    self.assertIn("only once", result["error"])

  def test_skipped_binding_cannot_report_a_successful_replay(self):
    target = "openpilot.starpilot.ui.brand:absent"
    self.run_tool("create", "optional", "--kind", "starport")
    folder = self.repo / "modules/optional"
    manifest = folder / "module.json"
    item = json.loads(manifest.read_bytes())
    item["extension"]["bindings"][target] = {"handler": "apply", "optional": True}
    manifest.write_text(json.dumps(item))
    (folder / "files/extension/hooks.py").write_text('raise RuntimeError()\ndef apply(next_call, settings, *args, **kwargs):\n  return True\n')
    (self.repo / "rows").write_text('{"stock": false}\n')
    for direct in (False, True):
      if direct:
        item["hooks"] = {target: {"handler": "apply", "optional": True}, "openpilot.starpilot.ui.brand:home_description": "apply"}
        del item["extension"]
        manifest.write_text(json.dumps(item))
        (folder / "files/extension/hooks.py").rename(folder / "files/hooks.py")
      result = self.run_tool("replay", "optional", "--binding", target, "--events", "rows", "--allow-code")
      self.assertIn(target, result["skipped"])
      self.assertEqual(result["results"], [])

  def test_validation_is_read_only_even_with_selected_ids(self):
    catalog = self.repo / "zerog.json"
    catalog.write_text("untouched")
    (self.repo / "modules/dashboard/files/extension/service.py").write_text(
      'raise RuntimeError()\ndef handle(event, data, context):\n  return None\n')
    requests = [{"method": "tools/call", "id": i, "jsonrpc": "2.0", "params": {"name": "validate", "arguments": {"ids": ids}}}
                for i, ids in enumerate((["dashboard"], ["../dashboard"], "dashboard", ["dashboard"] * 65))]
    result = subprocess.run([sys.executable, "-B", "zerog.py", "mcp"], cwd=self.repo, timeout=30, check=True, text=True, capture_output=True,
                            input="".join(json.dumps(request) + "\n" for request in requests))
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    self.assertFalse(replies[0]["result"]["isError"])
    self.assertEqual(len(replies), len(requests))
    for reply in replies[1:]:
      self.assertIn("error", reply)
    refused = subprocess.run([sys.executable, "-B", "catalog.py", "--only", "dashboard"], cwd=self.repo, timeout=30, check=False,
                             capture_output=True, text=True)
    self.assertNotEqual(refused.returncode, 0)
    self.assertIn("--check", refused.stderr)
    self.assertEqual(catalog.read_text(), "untouched")

  def test_api_lists_only_usable_starters_on_an_older_checkout(self):
    old = self.repo / "old/openpilot/starpilot"
    old.mkdir(parents=True)
    (old / "zerog_api.json").write_text('{"Theme":1,"StarBoard":1,"Radar":1}')
    result = self.run_tool("api", "--starpilot", "old")
    self.assertEqual(result["templates"], ["theme", "radar"])
    self.assertEqual(result["bindings"], {})

  def test_invalid_sample_names_line_before_loading_service(self):
    service = self.repo / "modules/dashboard/files/extension/service.py"
    service.write_text('raise RuntimeError()\ndef handle(event, data, context):\n  return None\n')
    for bad in ("{", "[]", '{"event":"unknown"}'):
      (self.repo / "events").write_text('{"event":"startup"}\n\n' + bad + "\n")
      error = self.run_tool("replay", "dashboard", "--events", "events", "--allow-code", success=False)
      self.assertIn("events line 3", error["error"])
      self.assertNotIn("RuntimeError", error["error"])

  def test_combined_starter_and_editions(self):
    self.run_tool("create", "mixed", "--kind", "widget", "--with", "dashboard", "--with", "road",
                  "--with", "hook", "--target", "starport.distance")
    path = self.repo / "modules/mixed/module.json"
    item = json.loads(path.read_bytes())
    self.assertEqual(len(item["settings"]), 5)
    item["depends"] = {"dashboard": "^0.1.0"}
    item["settings"].append({"id": "endpoint", "type": "secret", "label": "Webhook", "default": ""})
    path.write_text(json.dumps(item))
    self.assertTrue(self.run_tool("test", "mixed")["ok"])
    self.run_tool("install", "mixed", "--output", "mixed.zip")
    import zipfile
    with zipfile.ZipFile(self.repo / "mixed.zip") as archive:
      data = json.loads(archive.read("zerog.json"))
    self.assertEqual([r["id"] for r in data["modules"]], ["dashboard"])
    self.assertEqual(data["format"], 10)
    self.assertEqual(data["editions"][0]["format"], 12)
    self.assertEqual(data["editions"][0]["modules"][0]["id"], "mixed")
    settings = self.repo / "settings.json"
    settings.write_text('{"active":false}')
    frames = self.run_tool("preview", "mixed", "--settings", str(settings))["previews"]
    self.assertEqual({Path(file).stem for file in frames}, {"Galaxy", "C3", "C3X", "C4"})
    settings.write_text('{"endpoint":"private"}')
    result = self.run_tool("preview", "mixed", "--settings", str(settings), success=False)
    self.assertIn("invalid value", result["error"])
    self.assertNotIn("private", result["error"])
    report = self.run_tool("simulate", "mixed", "--allow-code")
    self.assertGreaterEqual(report["metrics"]["maxCallUs"], 0)

  def test_studio_requires_same_origin_and_explicit_execution(self):
    import http.client
    import re
    with subprocess.Popen([sys.executable, "-B", "zerog.py", "studio"], cwd=self.repo,
                          env=dict(os.environ, STARPILOT=str(self.checkout)), text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
      try:
        url = proc.stdout.readline().split()[-1].rstrip("/")
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        host = url.split("//")[1]
        def fetch(payload=None, **headers):
          conn = http.client.HTTPConnection(host, timeout=8)
          try:
            if payload is None:
              conn.request("GET", "/", headers=headers)
            else:
              conn.request("POST", "/api", json.dumps(payload), {"Content-Type": "application/json", **headers})
            response = conn.getresponse()
            return response.status, response.read().decode()
          finally:
            conn.close()
        status, html = fetch()
        self.assertEqual(status, 200)
        token = re.search(r'<script nonce="([^"]+)"', html)[1]
        self.assertEqual(fetch(Host="invalid")[0], 404)
        payload = {"action": "workspace"}
        self.assertEqual(fetch(payload, Origin=url)[0], 403)
        headers = {"Origin": url, "X-Studio": token}
        self.assertEqual(fetch(payload, **dict(headers, Origin="null"))[0], 403)
        self.assertEqual(fetch(payload, **headers)[0], 200)
        for action in ("replay", "upload"):
          self.assertEqual(fetch({"id": "dashboard", "action": action}, **headers)[0], 400)
        self.assertEqual(fetch({"id": "../other", "action": "create", "kind": "service"}, **headers)[0], 400)
        self.assertEqual(fetch({"id": "dashboard", "action": "preview"}, **headers)[0], 200)
      finally:
        proc.terminate()
        proc.wait(timeout=5)
