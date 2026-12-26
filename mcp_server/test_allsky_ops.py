"""Run with: python3 -m unittest discover -s mcp_server"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from allsky_ops import Allsky, AllskyError

OPTIONS = [
    {"name": "head", "type": "header", "label": "Header"},
    {"name": "quality", "type": "integer", "label": "Quality", "minimum": 1, "maximum": 100, "action": "reload"},
    {"name": "delay", "type": "integer", "label": "Delay", "minimum": 0, "maximum": "none"},
    {"name": "gain", "type": "float", "label": "Gain", "default": 0, "minimum": 1, "maximum": 22.5},
    {"name": "flip", "type": "select_integer", "label": "Flip", "options": [{"value": 0}, {"value": 1}]},
    {"name": "usedarkframes", "type": "boolean", "label": "Use Darks"},
    {"name": "latitude", "type": "text", "label": "Latitude", "checkchanges": True, "action": "reload"},
    {"name": "keogramextraparameters", "type": "widetext", "label": "Extra", "optional": True},
    {"name": "HOST_PASSWORD", "type": "password", "label": "Password", "source": "${ALLSKY_ENV}"},
    {"name": "camera", "type": "text", "label": "Camera", "settingsonly": True},
]
SETTINGS = {
    "quality": 95, "delay": 10, "gain": 2, "flip": 0, "usedarkframes": False, "latitude": "59N",
    "keogramextraparameters": "", "camera": "RPi", "lastchanged": "2026-01-01 00:00:00",
}
HEATER = '''
class HEATER:
    meta_data = {
        "name": "Heater", "module": "allsky_heater", "events": ["periodic"],
        "arguments": {"level": "0", "pin": "18", "apikey": ""},
        "argumentdetails": {
            "level": {"required": "true", "type": {"fieldtype": "spinner", "min": 0, "max": 40}},
            "pin": {"type": {"fieldtype": "gpio"}},
            "apikey": {"secret": "true"},
        },
    }
raise RuntimeError("module code must never be run")
'''


def simple_module(name, *events):
    return f"metaData = {json.dumps({'name': name, 'events': list(events), 'arguments': {}})}\n"


class AllskyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for name in ("config/modules", "config/myFiles/modules", "scripts/modules", "tmp/extra", "pwm/pwmchip0/pwm0"):
            (self.home / name).mkdir(parents=True)
        self.write("variables.json", {"ALLSKY_MODULE_LOCATION": str(self.home / "opt")})
        self.write("config/options.json", OPTIONS)
        self.write("config/settings.json", SETTINGS)
        os.link(self.home / "config/settings.json", self.home / "config/settings_cam.json")
        (self.home / "config/myFiles/modules/allsky_heater.py").write_text(HEATER)
        for name in ("loadimage", "overlay", "stars", "saveimage"):
            (self.home / f"scripts/modules/allsky_{name}.py").write_text(simple_module(name, "night"))
        self.write("config/modules/postprocessing_night.json", {
            name: {"module": f"allsky_{name}.py", "metadata": {"arguments": {}}, "type": "system", "enabled": True}
            for name in ("loadimage", "overlay", "saveimage")
        })
        self.write("config/modules/postprocessing_periodic.json", {"heater": {
            "module": "allsky_heater.py", "type": "user", "enabled": True,
            "metadata": {"arguments": {"level": "0", "pin": "18", "apikey": "leaked"}},
        }})
        for name, value in (("enable", 1), ("period", 1000), ("duty_cycle", 300)):
            (self.home / "pwm/pwmchip0/pwm0" / name).write_text(str(value))
        self.make_changes("exit 0")
        self.allsky = Allsky(self.home)
        self.allsky.pwm_root = self.home / "pwm"
        self.allsky._service_state = lambda service: "active"
        self.allsky._systemctl = mock.Mock()

    def write(self, name, data):
        (self.home / name).write_text(json.dumps(data, indent=4))

    def read(self, name):
        return json.loads((self.home / name).read_text())

    def make_changes(self, script):
        path = self.home / "scripts/makeChanges.sh"
        path.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" > "{self.home}/args"\n{script}\n')
        path.chmod(0o755)

    def assertRefused(self, text, function, *args, **kwargs):
        with self.assertRaisesRegex(AllskyError, text):
            function(*args, **kwargs)

    def test_settings_preview_changes_nothing(self):
        before = (self.home / "config/settings.json").read_bytes()
        result = self.allsky.update_settings({"quality": 90})
        self.assertEqual(result["changes"], {"quality": {"from": 95, "to": 90}})
        self.assertFalse(result["applied"])
        self.assertEqual((self.home / "config/settings.json").read_bytes(), before)
        self.allsky._systemctl.assert_not_called()

    def test_settings_apply_keeps_hard_link_and_reloads(self):
        self.assertTrue(self.allsky.update_settings({"quality": "90"}, dry_run=False)["applied"])
        self.assertEqual(self.read("config/settings_cam.json")["quality"], 90)
        self.assertNotEqual(self.read("config/settings.json")["lastchanged"], SETTINGS["lastchanged"])
        self.assertFalse((self.home / "args").exists())
        self.allsky._systemctl.assert_called_once_with("reload-or-restart")

    def test_stopped_allsky_is_not_started_by_a_setting(self):
        self.allsky._service_state = lambda service: "inactive"
        self.allsky.update_settings({"quality": 90}, dry_run=False)
        self.allsky._systemctl.assert_not_called()

    def test_invalid_settings_are_refused(self):
        for name, value, error in (
            ("quality", 101, "maximum"), ("quality", 1.5, "fraction"), ("quality", True, "number"),
            ("gain", "nan", "number"), ("flip", 7, "one of"), ("usedarkframes", "maybe", "true or false"),
            ("latitude", "", "empty"), ("latitude", "59N; reboot", "not safe"), ("latitude", "$(id)", "not safe"),
            ("latitude", "a\nb", "not safe"), ("keogramextraparameters", "-x", "shell"),
            ("HOST_PASSWORD", "x", "credentials"), ("camera", "x", "managed"), ("nope", 1, "unknown"),
        ):
            with self.subTest(name=name, value=value):
                self.assertRefused(error, self.allsky.update_settings, {"delay": 5, name: value}, dry_run=False)
        self.assertEqual(self.read("config/settings.json"), SETTINGS)

    def test_make_changes_arguments_and_failure_rolls_back(self):
        self.make_changes("echo '<span>Bad</span> value'; exit 1")
        self.assertRefused("Bad value", self.allsky.update_settings, {"latitude": "60N", "delay": 5}, dry_run=False)
        self.assertEqual((self.home / "args").read_text().split("\n")[:-1],
                         ["--from", "WebUI", "latitude", "Latitude", "59N", "60N"])
        self.assertEqual(self.read("config/settings_cam.json"), SETTINGS)
        self.allsky._systemctl.assert_not_called()

    def test_value_undone_by_make_changes_is_reported(self):
        self.make_changes(f"sed -i 's/60N/59N/' {self.home}/config/settings.json")
        result = self.allsky.update_settings({"latitude": "60N"}, dry_run=False)
        self.assertEqual(result["rejected_by_allsky"], {"latitude": "59N"})
        self.assertFalse(result["applied"])

    def test_secrets_are_hidden(self):
        self.write("config/settings.json", {**SETTINGS, "HOST_PASSWORD": "hunter2"})
        self.assertNotIn("hunter2", json.dumps(self.allsky.list_settings("password")))
        self.assertNotIn("leaked", json.dumps(self.allsky.list_modules("periodic")))

    def test_module_arguments(self):
        update = self.allsky.update_module
        self.assertTrue(update("periodic", "heater", arguments={"level": 25}, dry_run=False)["applied"])
        saved = self.read("config/modules/postprocessing_periodic.json")
        self.assertEqual(saved["heater"]["metadata"]["arguments"]["level"], "25")
        self.assertEqual(saved, self.read("config/modules/postprocessing_periodic.json-last"))
        for arguments, error in (
            ({"level": 41}, "at most"), ({"level": "x"}, "number"), ({"pin": 19}, "pin changes"),
            ({"apikey": "x"}, "credentials"), ({"other": 1}, "no such"),
        ):
            with self.subTest(arguments=arguments):
                self.assertRefused(error, update, "periodic", "heater", arguments=arguments, dry_run=False)

    def test_hardware_changes_can_be_allowed(self):
        self.allsky.allow_hardware = True
        self.allsky.update_module("periodic", "heater", arguments={"pin": 19}, dry_run=False)
        saved = self.read("config/modules/postprocessing_periodic.json")
        self.assertEqual(saved["heater"]["metadata"]["arguments"]["pin"], "19")

    def test_stopping_a_gpio_module_warns_and_requests_cleanup(self):
        for result in (self.allsky.control("stop"), self.allsky.update_module("periodic", "heater", enabled=False)):
            self.assertIn("pwmchip0/pwm0 at 30.0%", result["warnings"][0])
        self.allsky._systemctl.assert_not_called()
        self.assertFalse((self.home / "tmp/disable").exists())
        self.allsky.update_module("periodic", "heater", enabled=False, dry_run=False)
        self.assertEqual(self.read("tmp/disable"), {"heater": "allsky_heater.py"})

    def test_flow_order_is_kept_valid(self):
        self.allsky.add_module("night", "stars", dry_run=False)
        self.assertEqual(list(self.read("config/modules/postprocessing_night.json")),
                         ["loadimage", "overlay", "stars", "saveimage"])
        self.assertFalse(self.read("config/modules/postprocessing_night.json")["stars"]["enabled"])
        self.allsky.reorder_modules("night", ["loadimage", "stars", "overlay", "saveimage"], dry_run=False)
        self.assertEqual(list(self.read("config/modules/postprocessing_night.json"))[1], "stars")
        self.assertRefused("first", self.allsky.reorder_modules, "night", ["stars", "loadimage", "overlay", "saveimage"])
        self.assertRefused("exactly once", self.allsky.reorder_modules, "night", ["loadimage", "saveimage"])
        self.assertRefused("required", self.allsky.remove_module, "night", "loadimage")
        self.assertRefused("cannot run", self.allsky.add_module, "night", "heater")

    def test_restore(self):
        backup = self.allsky.update_settings({"quality": 90}, dry_run=False)["backup"]
        self.allsky.restore_backup(backup, dry_run=False)
        self.assertEqual(self.read("config/settings_cam.json")["quality"], 95)

        backup = self.allsky.remove_module("periodic", "heater", dry_run=False)["backup"]
        self.assertEqual(self.read("config/modules/postprocessing_periodic.json"), {})
        self.assertRefused("GPIO", self.allsky.add_module, "periodic", "heater")
        self.allsky.restore_backup(backup, dry_run=False)
        self.assertIn("heater", self.read("config/modules/postprocessing_periodic.json"))
        self.assertRefused("no backup", self.allsky.restore_backup, "../settings.json")

    def test_default_and_restored_values_may_be_outside_limits(self):
        self.write("config/settings.json", {**SETTINGS, "gain": 0.5, "latitude": "O&#x27Neill"})
        backup = self.allsky.update_settings({"gain": 0, "latitude": "59N"}, dry_run=False)["backup"]
        self.assertRefused("minimum", self.allsky.update_settings, {"gain": 0.5})
        self.allsky.restore_backup(backup, dry_run=False)
        self.assertEqual(self.read("config/settings.json")["gain"], 0.5)
        self.assertEqual(self.read("config/settings.json")["latitude"], "O&#x27Neill")

    def test_restore_does_not_change_pins(self):
        backup = self.allsky.update_module("periodic", "heater", arguments={"level": 5}, dry_run=False)["backup"]
        flow = self.read("config/modules/postprocessing_periodic.json")
        flow["heater"]["metadata"]["arguments"]["pin"] = "19"
        self.write("config/modules/postprocessing_periodic.json", flow)
        self.assertRefused("different hardware pins", self.allsky.restore_backup, backup, dry_run=False)


if __name__ == "__main__":
    unittest.main()
