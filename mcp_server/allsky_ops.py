"""Read and safely modify an Allsky installation.

This has no dependency on the MCP SDK; server.py exposes it as MCP tools.
Settings are saved the same way html/includes/allskySettings.php does it, and
module flows the same way html/includes/moduleutil.php does it.
"""

import ast
import contextlib
import fcntl
import grp
import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from datetime import datetime
from pathlib import Path

EVENTS = ("day", "night", "daynight", "nightday", "periodic")
ACTIONS = ("start", "stop", "restart", "reload")
SERVICES = ("allsky", "allskyperiodic", "allskyserver")
WEB_GROUP = "www-data"
MAX_BACKUPS = 50

# makeChanges.sh exit codes that mean the settings were kept; 255 = with warnings.
MAKE_CHANGES_OK = (0, 255)

BLOCKED_SETTINGS = {
    "cameratype": "changing the camera reconfigures Allsky",
    "cameramodel": "changing the camera reconfigures Allsky",
    "cameranumber": "changing the camera reconfigures Allsky",
    "uselogin": "it controls access to the WebUI",
    "extraargs": "it is passed to a command line",
    "timelapseextraparameters": "it is passed to a command line",
    "keogramextraparameters": "it is evaluated by a shell",
    "startrailsextraparameters": "it is evaluated by a shell",
    "developermode": "it changes where module code is installed from",
    "developermodulerepo": "it changes where module code is installed from",
    "developermodulerepobranch": "it changes where module code is installed from",
}

SETTING_WARNINGS = {
    "daystokeep": "Lowering this permanently deletes older images at the end of the night.",
    "daystokeeplocalwebsite": "Lowering this permanently deletes older files from the local Website.",
    "daystokeepremotewebsite": "Lowering this permanently deletes older files from the remote Website.",
    "showonmap": "Enabling this publishes the camera's location on the public Allsky map.",
    "takedarkframes": "While enabled, Allsky takes dark frames instead of normal images.",
    "useremotewebsite": "Enabling this uploads images to the remote Website.",
    "useremoteserver": "Enabling this uploads images to the remote server.",
}

# Several scripts "eval" or system() text settings, so refuse anything special to a shell.
UNSAFE_SETTING_TEXT = re.compile(r"[\x00-\x1f\x7f`$\"'\\;|&<>]")
UNSAFE_ARGUMENT_TEXT = re.compile(r"[\x00-\x1f\x7f`]|\$\(")

# This module runs whatever file its arguments point to.
SCRIPT_MODULES = {"script"}
FIXED_MODULES = {"loadimage", "saveimage"}
NOT_MODULES = {"allsky_shared.py", "allsky_base.py"}


class AllskyError(Exception):
    """A problem that should be reported to the user."""


def is_true(value):
    return str(value).lower() == "true"


def plain_text(output):
    """Remove the terminal colors and HTML that the Allsky scripts output."""
    output = re.sub(r"\x1b\[[0-9;]*m|\x1b\(B", "", output)
    output = re.sub(r"<script>.*?</script>", "", output, flags=re.S)
    output = re.sub(r"<br\s*/?>", "\n", output)
    output = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", output))
    return "\n".join(line.strip() for line in output.splitlines() if line.strip())


class Allsky:
    def __init__(self, home, allow_hardware=False):
        self.home = Path(home).resolve()
        self.allow_hardware = allow_hardware
        self.config = self.home / "config"
        self.modules_dir = self.config / "modules"
        self.settings_file = self.config / "settings.json"
        self.options_file = self.config / "options.json"
        self.backup_dir = self.config / "mcp_backups"
        self.tmp = self.home / "tmp"
        self.pwm_root = Path("/sys/class/pwm")
        if not self.settings_file.is_file():
            raise AllskyError(f"'{self.home}' is not a configured Allsky installation")

        variables = {}
        if (self.home / "variables.json").is_file():
            variables = self._read_json(self.home / "variables.json")
        module_location = Path(variables.get("ALLSKY_MODULE_LOCATION", "/opt/allsky"))
        self.logs = {
            "allsky": Path(variables.get("ALLSKY_LOG", "/var/log/allsky.log")),
            "periodic": Path(variables.get("ALLSKY_PERIODIC_LOG", "/var/log/allskyperiodic.log")),
        }
        # Same search order as flow-runner.py.
        self.module_paths = (
            (self.config / "myFiles" / "modules", "user"),
            (module_location / "modules", "user"),
            (self.home / "scripts" / "modules", "system"),
        )

    # ---------------------------------------------------------------- files

    @staticmethod
    def _read_json(path):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise AllskyError(f"'{path}' does not exist") from None
        except (OSError, ValueError) as error:
            raise AllskyError(f"Unable to read '{path}': {error}") from None

    @contextlib.contextmanager
    def _lock(self):
        """Keep multiple MCP servers from changing files at the same time."""
        self.backup_dir.mkdir(mode=0o700, exist_ok=True)
        with open(self.backup_dir / ".lock", "w", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    @staticmethod
    def _share_with_webui(path):
        with contextlib.suppress(OSError, KeyError):
            os.chown(path, -1, grp.getgrnam(WEB_GROUP).gr_gid)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o664)

    def _write(self, path, content):
        """Write a file without breaking hard links or what the WebUI can access."""
        # settings.json is a hard link to the camera-specific settings file,
        # and replacing it would silently separate the two.
        if path.exists() and path.stat().st_nlink > 1:
            with open(path, "r+", encoding="utf-8") as file:
                file.write(content)
                file.truncate()
                file.flush()
                os.fsync(file.fileno())
            return

        handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            self._share_with_webui(temp_name)
            os.replace(temp_name, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name)
            raise

    def _backup(self, path):
        name = f"{datetime.now():%Y%m%d-%H%M%S-%f}__{path.name}"
        shutil.copyfile(path, self.backup_dir / name)
        os.chmod(self.backup_dir / name, 0o600)
        for old in sorted(self.backup_dir.glob("*__*.json"))[:-MAX_BACKUPS]:
            old.unlink()
        return name

    # --------------------------------------------------------------- status

    def _pwm_outputs(self):
        outputs = []
        for channel in sorted(self.pwm_root.glob("pwmchip*/pwm[0-9]*")):
            try:
                enabled, period, duty = (
                    int((channel / name).read_text()) for name in ("enable", "period", "duty_cycle")
                )
            except (OSError, ValueError):
                continue
            percent = round(100 * duty / period, 1) if enabled and period else 0
            outputs.append({"output": f"{channel.parent.name}/{channel.name}", "duty_percent": percent})
        return outputs

    @staticmethod
    def _service_state(service):
        result = subprocess.run(
            ["systemctl", "is-active", f"{service}.service"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        return result.stdout.strip() or "unknown"

    def status(self):
        settings = self._read_json(self.settings_file)
        status_file = self.config / "status.json"
        version_file = self.home / "version"
        image = self.tmp / "current_images" / settings.get("filename", "image.jpg")
        latest = None
        if image.is_file():
            modified = image.stat().st_mtime
            latest = {
                "path": str(image),
                "taken": datetime.fromtimestamp(modified).isoformat(timespec="seconds"),
                "age_seconds": round(time.time() - modified),
            }
        return {
            "version": version_file.read_text().split("\n")[0] if version_file.is_file() else None,
            "allsky": self._read_json(status_file) if status_file.is_file() else None,
            "services": {service: self._service_state(service) for service in SERVICES},
            "camera": settings.get("camera"),
            "computer": settings.get("computer"),
            "latest_image": latest,
            "pwm_outputs": self._pwm_outputs(),
            "hardware_changes_allowed": self.allow_hardware,
        }

    def read_log(self, log="allsky", lines=100, contains=""):
        if log not in self.logs:
            raise AllskyError(f"Unknown log '{log}'; use one of: {', '.join(self.logs)}")
        lines = max(1, min(int(lines), 1000))
        try:
            with open(self.logs[log], encoding="utf-8", errors="replace") as file:
                wanted = (line.rstrip("\n") for line in file if contains.lower() in line.lower())
                return list(deque(wanted, maxlen=lines))
        except OSError as error:
            raise AllskyError(f"Unable to read the {log} log: {error}") from None

    def sensor_data(self, name=""):
        files = {path.stem: path for path in sorted((self.tmp / "extra").glob("*.json"))}
        if name:
            key = name.removesuffix(".json")
            if key not in files:
                raise AllskyError(f"No data named '{name}'; available: {', '.join(files) or 'none'}")
            files = {key: files[key]}

        result = {}
        for key, path in files.items():
            try:
                data = self._read_json(path)
                updated = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
            except (AllskyError, OSError) as error:
                result[key] = {"error": str(error)}
                continue
            if isinstance(data, dict):
                data = {k: v["value"] if isinstance(v, dict) and "value" in v else v for k, v in data.items()}
            result[key] = {"updated": updated, "values": data}
        return result

    # ------------------------------------------------------------- settings

    def _options(self):
        return {
            option["name"]: option
            for option in self._read_json(self.options_file)
            if not option["type"].startswith("header") and option["name"] != "XX_END_XX"
        }

    @staticmethod
    def _setting_blocked(option):
        if option["name"] in BLOCKED_SETTINGS:
            return BLOCKED_SETTINGS[option["name"]]
        if option.get("source") or option["type"] == "password":
            return "it is stored with Allsky's credentials"
        if is_true(option.get("settingsonly", False)):
            return "it is managed by Allsky"
        return None

    @staticmethod
    def _label(option):
        return f"{option.get('label_prefix', '')} {option.get('label', '')}".strip()

    def list_settings(self, search=""):
        settings = self._read_json(self.settings_file)
        words = search.lower().split()
        result = []
        for name, option in self._options().items():
            description = plain_text(option.get("description", ""))
            text = f"{name} {self._label(option)} {description}".lower()
            if not all(word in text for word in words):
                continue
            item = {"name": name, "label": self._label(option), "type": option["type"]}
            blocked = self._setting_blocked(option)
            if option.get("source") or option["type"] == "password":
                item["value"] = "[hidden]"
            else:
                value = settings.get(name)
                item["value"] = html.unescape(value.replace("&#x27", "'")) if isinstance(value, str) else value
            if blocked:
                item["read_only"] = blocked
            if words:
                item["description"] = description
                for key in ("default", "minimum", "maximum", "options"):
                    if key in option:
                        item[key] = option[key]
            result.append(item)
        return result

    def _check_setting(self, option, value):
        """Return value as the type the WebUI would save, or raise AllskyError."""
        name, kind = option["name"], option["type"]
        if value is None:
            value = ""
        if not isinstance(value, (str, int, float, bool)):
            raise AllskyError(f"{name}: must be a single value")
        if isinstance(value, str):
            value = value.strip()

        if kind == "boolean":
            if str(value).lower() not in ("true", "false"):
                raise AllskyError(f"{name}: must be true or false")
            return is_true(value)

        if value == "":
            if not is_true(option.get("optional", False)):
                raise AllskyError(f"{name}: cannot be empty")
            return ""

        if "integer" in kind or kind in ("float", "percent"):
            if isinstance(value, bool):
                raise AllskyError(f"{name}: must be a number")
            try:
                number = float(value)
            except ValueError:
                raise AllskyError(f"{name}: must be a number") from None
            if not math.isfinite(number):
                raise AllskyError(f"{name}: must be a number")
            if "integer" in kind:
                if not number.is_integer():
                    raise AllskyError(f"{name}: must be a number without a fraction")
                number = int(number)
            for key, wrong in (("minimum", lambda limit: number < limit), ("maximum", lambda limit: number > limit)):
                limit = option.get(key)
                # Some defaults, such as 0 for the maximum gain, are deliberately outside the limits.
                if isinstance(limit, (int, float)) and wrong(limit) and number != option.get("default"):
                    raise AllskyError(f"{name}: {number} is outside the {key} of {limit}")
            value = number
        else:
            value = str(value)
            if UNSAFE_SETTING_TEXT.search(value):
                raise AllskyError(
                    f"{name}: contains characters that are not safe in Allsky's scripts; use the WebUI instead"
                )
            if kind == "color" and value.startswith("#") and not re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value):
                raise AllskyError(f"{name}: must have 3 or 6 characters after the '#'")

        if kind.startswith("select"):
            allowed = [choice["value"] for choice in option.get("options", [])]
            if str(value) not in [str(choice) for choice in allowed]:
                raise AllskyError(f"{name}: must be one of {allowed}")
        return value

    @staticmethod
    def _argument(value):
        """Format a value the way PHP does when the WebUI calls makeChanges.sh."""
        if value is None:
            return ""
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)

    def update_settings(self, changes, dry_run=True, restart=True):
        if not changes:
            raise AllskyError("No settings were given")
        with self._lock():
            return self._update_settings(changes, dry_run, restart)

    def _update_settings(self, changes, dry_run, restart, restoring=False):
        original = self.settings_file.read_text(encoding="utf-8")
        settings = self._read_json(self.settings_file)
        if not settings.get("lastchanged"):
            raise AllskyError("Allsky has not been configured yet; do that in the WebUI first")

        options = self._options()
        errors, changed, warnings = [], {}, []
        for name, value in changes.items():
            option = options.get(name)
            if option is None:
                errors.append(f"{name}: unknown setting")
                continue
            blocked = self._setting_blocked(option)
            if blocked:
                errors.append(f"{name}: cannot be changed here because {blocked}; use the WebUI")
                continue
            try:
                value = value if restoring else self._check_setting(option, value)
            except AllskyError as error:
                errors.append(str(error))
                continue
            if settings.get(name) != value:
                changed[name] = value
                if name in SETTING_WARNINGS:
                    warnings.append(f"{name}: {SETTING_WARNINGS[name]}")
        if errors:
            raise AllskyError("Nothing was changed. " + "; ".join(errors))

        actions = {options[name].get("action") for name in changed}
        needs_restart = bool(actions & {"restart", "reload"})
        needs_stop = "stop" in actions
        if needs_stop:
            warnings.append("Allsky must be restarted by hand for this to take effect.")
        result = {
            "applied": False,
            "changes": {name: {"from": settings.get(name), "to": value} for name, value in changed.items()},
            "needs_restart": needs_restart,
            "warnings": warnings,
        }
        if not changed:
            result["message"] = "The settings already have these values"
            return result
        if dry_run:
            result["message"] = "Preview only; call again with dry_run=false to apply"
            return result

        result["backup"] = self._backup(self.settings_file)
        arguments = []
        for name, value in changed.items():
            if is_true(options[name].get("checkchanges", False)):
                arguments += [
                    name, options[name].get("label", name),
                    self._argument(settings.get(name)), self._argument(value),
                ]
        settings.update(changed)
        settings["lastchanged"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
        self._write(self.settings_file, json.dumps(settings, indent=4))

        if arguments:
            # Must see the new settings, and may itself undo ones it doesn't like.
            try:
                process = subprocess.run(
                    [str(self.home / "scripts" / "makeChanges.sh"), "--from", "WebUI", *arguments],
                    capture_output=True, text=True, errors="replace", timeout=180, check=False,
                    stdin=subprocess.DEVNULL, cwd=self.home, env={**os.environ, "ALLSKY_HOME": str(self.home)},
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                self._write(self.settings_file, original)
                raise AllskyError(f"The previous settings were put back: {error}") from None
            messages = plain_text(process.stdout + process.stderr)
            if process.returncode not in MAKE_CHANGES_OK:
                self._write(self.settings_file, original)
                raise AllskyError(f"Allsky rejected the changes, so the previous settings were put back: {messages}")
            if messages:
                result["messages"] = messages

        saved = self._read_json(self.settings_file)
        rejected = [name for name, value in changed.items() if saved.get(name) != value]
        if rejected:
            result["rejected_by_allsky"] = {name: saved.get(name) for name in rejected}
        result["applied"] = len(rejected) < len(changed)

        if needs_restart and result["applied"]:
            if not restart:
                result["message"] = "Saved; Allsky must be restarted for the changes to take effect"
            elif self._service_state("allsky") != "active":
                result["message"] = "Saved; Allsky is not running so it was not restarted"
            else:
                self._systemctl("reload-or-restart")
                result["message"] = "Saved, and Allsky was told to use the new settings"
        return result

    # -------------------------------------------------------------- service

    @staticmethod
    def _systemctl(action):
        try:
            result = subprocess.run(
                ["sudo", "-n", "systemctl", action, "allsky.service"],
                capture_output=True, text=True, timeout=120, check=False, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AllskyError(f"Unable to {action} Allsky: {error}") from None
        if result.returncode != 0:
            raise AllskyError(f"Unable to {action} Allsky: {result.stderr.strip()}")

    def control(self, action, dry_run=True):
        if action not in ACTIONS:
            raise AllskyError(f"Unknown action '{action}'; use one of: {', '.join(ACTIONS)}")
        result = {"applied": False, "action": action, "warnings": []}
        if action == "stop":
            for event in EVENTS:
                for key, entry in self._read_flow(event, missing_ok=True).items():
                    if entry.get("enabled") and self._pins(key):
                        result["warnings"].append(self._pin_warning(key))
            result["warnings"] = sorted(set(result["warnings"]))
        if dry_run:
            result["message"] = "Preview only; call again with dry_run=false to apply"
            return result
        self._systemctl("reload-or-restart" if action == "reload" else action)
        result["applied"] = True
        result["services"] = {service: self._service_state(service) for service in SERVICES}
        return result

    # -------------------------------------------------------------- modules

    @staticmethod
    def _metadata(path):
        """Get a module's metadata without running its code."""
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return None
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in ("meta_data", "metaData") for target in node.targets
            ):
                with contextlib.suppress(ValueError, TypeError, SyntaxError):
                    metadata = ast.literal_eval(node.value)
                    if isinstance(metadata, dict):
                        return metadata
        return None

    def _installed(self):
        modules = {}
        for directory, kind in self.module_paths:
            for path in sorted(directory.glob("allsky_*.py")):
                key = path.stem.removeprefix("allsky_")
                if path.name in NOT_MODULES or key in modules:
                    continue
                metadata = self._metadata(path)
                if metadata is not None:
                    modules[key] = {"module": path.name, "metadata": metadata, "type": kind}
        return modules

    def _details(self, key):
        module = self._installed().get(key)
        return (module["metadata"].get("argumentdetails") or {}) if module else {}

    @staticmethod
    def _field_type(detail):
        kind = detail.get("type")
        return kind.get("fieldtype", "text") if isinstance(kind, dict) else "text"

    def _pins(self, key):
        return {name for name, detail in self._details(key).items() if self._field_type(detail) == "gpio"}

    def _pin_warning(self, key):
        running = [f"{pwm['output']} at {pwm['duty_percent']}%" for pwm in self._pwm_outputs() if pwm["duty_percent"]]
        warning = (
            f"'{key}' controls GPIO pins. Once it stops running, its outputs stay at their last level "
            "and any safety checks it does, such as a temperature cutoff, stop too."
        )
        if running:
            warning += f" PWM outputs on right now: {', '.join(running)}."
        return warning

    def _flow_file(self, event):
        if event not in EVENTS:
            raise AllskyError(f"Unknown flow '{event}'; use one of: {', '.join(EVENTS)}")
        return self.modules_dir / f"postprocessing_{event}.json"

    def _read_flow(self, event, missing_ok=False):
        path = self._flow_file(event)
        if missing_ok and not path.exists():
            return {}
        flow = self._read_json(path)
        if flow == []:      # how PHP can save an empty flow
            return {}
        if not isinstance(flow, dict):
            raise AllskyError(f"The {event} flow is not valid; fix it in the WebUI")
        return flow

    def _visible_arguments(self, arguments, details):
        if not isinstance(arguments, dict):
            return {}
        return {
            name: "[hidden]" if "secret" in details.get(name, {}) else value
            for name, value in arguments.items()
        }

    def list_modules(self, event):
        installed = self._installed()
        flow = self._read_flow(event)
        debug_file = self.modules_dir / f"postprocessing_{event}-debug.json"
        try:
            last_runs = self._read_json(debug_file)
        except AllskyError:
            last_runs = {}

        selected = []
        for key, entry in flow.items():
            details = (installed.get(key, {}).get("metadata", {}).get("argumentdetails")) or {}
            selected.append({
                "module": key,
                "enabled": bool(entry.get("enabled")),
                "installed": key in installed,
                "arguments": self._visible_arguments(entry.get("metadata", {}).get("arguments"), details),
                "last_run": last_runs.get(key),
            })
        available = [
            {"module": key, "description": module["metadata"].get("description", "")}
            for key, module in installed.items()
            if key not in flow and event in module["metadata"].get("events", [])
        ]
        return {"flow": event, "modules_in_run_order": selected, "available": available}

    def describe_module(self, key):
        module = self._installed().get(key)
        if module is None:
            raise AllskyError(f"Module '{key}' is not installed")
        metadata = module["metadata"]
        defaults = metadata.get("arguments") or {}
        arguments = {}
        for name, detail in (metadata.get("argumentdetails") or {}).items():
            if self._field_type(detail) == "graph":
                continue
            info = {"default": defaults.get(name), "description": detail.get("description", ""),
                    "help": plain_text(str(detail.get("help", "")))}
            info["type"] = detail.get("type", {"fieldtype": "text"})
            reason = self._argument_blocked(key, name, detail)
            if reason:
                info["read_only"] = reason
            arguments[name] = info
        return {
            "module": key,
            "name": metadata.get("name"),
            "description": metadata.get("description"),
            "version": metadata.get("version"),
            "flows": metadata.get("events", []),
            "arguments": arguments,
        }

    def _argument_blocked(self, key, name, detail):
        if key in SCRIPT_MODULES:
            return "this module runs programs"
        if "secret" in detail:
            return "it is stored with Allsky's credentials"
        if self._field_type(detail) == "gpio" and not self.allow_hardware:
            return "hardware pin changes are turned off (see ALLSKY_MCP_ALLOW_HARDWARE)"
        return None

    def _check_argument(self, key, name, detail, value, current):
        blocked = self._argument_blocked(key, name, detail)
        if blocked:
            raise AllskyError(f"{name}: cannot be changed here because {blocked}")
        if not isinstance(value, (str, int, float, bool)):
            raise AllskyError(f"{name}: must be a single value")

        kind = self._field_type(detail)
        limits = detail["type"] if isinstance(detail.get("type"), dict) else {}
        if kind == "checkbox":
            if str(value).lower() not in ("true", "false"):
                raise AllskyError(f"{name}: must be true or false")
            return is_true(value)
        if value == "" and is_true(detail.get("required", False)):
            raise AllskyError(f"{name}: cannot be empty")
        if kind in ("spinner", "gpio") and value != "":
            try:
                number = float(value)
            except ValueError:
                number = math.nan
            if isinstance(value, bool) or not math.isfinite(number):
                raise AllskyError(f"{name}: must be a number")
            if "min" in limits and number < float(limits["min"]):
                raise AllskyError(f"{name}: must be at least {limits['min']}")
            if "max" in limits and number > float(limits["max"]):
                raise AllskyError(f"{name}: must be at most {limits['max']}")
            number = str(int(number) if number.is_integer() else number)
            return current if str(current) == number else number    # the WebUI saves strings
        if kind == "select" and limits.get("values"):
            choices = limits["values"].split(",") if isinstance(limits["values"], str) else limits["values"]
            choices = [str(choice).split("|")[0].strip() for choice in choices]
            if str(value) not in choices:
                raise AllskyError(f"{name}: must be one of {choices}")
        if isinstance(value, str) and UNSAFE_ARGUMENT_TEXT.search(value):
            raise AllskyError(f"{name}: contains characters that are not allowed here")
        return value

    def _set_arguments(self, key, entry, arguments):
        details = self._details(key)
        current = entry["metadata"].get("arguments")
        current = dict(current) if isinstance(current, dict) else {}
        errors, changes = [], {}
        for name, value in arguments.items():
            if name not in details:
                errors.append(f"{name}: '{key}' has no such argument")
                continue
            try:
                value = self._check_argument(key, name, details[name], value, current.get(name))
            except AllskyError as error:
                errors.append(str(error))
                continue
            if current.get(name) != value:
                changes[name] = {"from": current.get(name), "to": value}
                current[name] = value
        if errors:
            raise AllskyError("Nothing was changed. " + "; ".join(errors))
        entry["metadata"]["arguments"] = current
        return changes

    def _request_cleanup(self, modules):
        """Have flow-runner.py clean up modules that no longer run."""
        path = self.tmp / "disable"
        pending = {}
        if path.exists():
            with contextlib.suppress(AllskyError):
                pending = self._read_json(path)
        if not isinstance(pending, dict):
            pending = {}
        self._write(path, json.dumps({**pending, **modules}))

    def _save_flow(self, event, old, new, result, dry_run):
        stopped = {
            key: entry["module"] for key, entry in old.items()
            if entry.get("enabled") and not new.get(key, {}).get("enabled")
        }
        result["warnings"] = [self._pin_warning(key) for key in stopped if self._pins(key)]
        if json.dumps(old) == json.dumps(new):
            return {**result, "applied": False, "message": "Nothing needed to change"}
        if dry_run:
            return {**result, "applied": False, "message": "Preview only; call again with dry_run=false to apply"}

        path = self._flow_file(event)
        result["backup"] = self._backup(path)
        content = json.dumps(new, indent=4)
        self._write(path, content)
        self._write(path.with_name(path.name + "-last"), content)
        if stopped:
            self._request_cleanup(stopped)
        return {**result, "applied": True, "message": "Saved; used the next time this flow runs"}

    @staticmethod
    def _in_flow(flow, event, key):
        if key not in flow:
            raise AllskyError(f"Module '{key}' is not in the {event} flow")
        return flow[key]

    def update_module(self, event, key, enabled=None, arguments=None, dry_run=True):
        if enabled is None and not arguments:
            raise AllskyError("Give a value for enabled, arguments, or both")
        with self._lock():
            old = self._read_flow(event)
            new = json.loads(json.dumps(old))
            entry = self._in_flow(new, event, key)
            result = {"flow": event, "module": key, "changes": {}}
            if arguments:
                result["changes"].update(self._set_arguments(key, entry, arguments))
            if enabled is not None and bool(entry.get("enabled")) != enabled:
                if key in FIXED_MODULES:
                    raise AllskyError(f"'{key}' is required and cannot be disabled")
                result["changes"]["enabled"] = {"from": bool(entry.get("enabled")), "to": enabled}
                entry["enabled"] = enabled
            return self._save_flow(event, old, new, result, dry_run)

    def add_module(self, event, key, arguments=None, enabled=False, dry_run=True):
        with self._lock():
            old = self._read_flow(event)
            if key in old:
                raise AllskyError(f"Module '{key}' is already in the {event} flow; update it instead")
            module = self._installed().get(key)
            if module is None:
                raise AllskyError(f"Module '{key}' is not installed")
            if event not in module["metadata"].get("events", []):
                raise AllskyError(f"Module '{key}' cannot run in the {event} flow")
            if key in SCRIPT_MODULES:
                raise AllskyError(f"'{key}' runs programs, so it can only be added in the WebUI")
            if self._pins(key) and not self.allow_hardware:
                raise AllskyError(
                    f"'{key}' controls GPIO pins, and its default pins may not match your wiring; add it in the WebUI"
                )
            entry = {**json.loads(json.dumps(module)), "enabled": enabled}
            if arguments:
                self._set_arguments(key, entry, arguments)
            new = {name: value for name, value in old.items() if name != "saveimage"}
            new[key] = entry
            if "saveimage" in old:
                new["saveimage"] = old["saveimage"]
            details = module["metadata"].get("argumentdetails") or {}
            result = {
                "flow": event, "module": key, "enabled": enabled, "run_order": list(new),
                "arguments": self._visible_arguments(entry["metadata"].get("arguments"), details),
            }
            return self._save_flow(event, old, new, result, dry_run)

    def remove_module(self, event, key, dry_run=True):
        with self._lock():
            old = self._read_flow(event)
            self._in_flow(old, event, key)
            if key in FIXED_MODULES:
                raise AllskyError(f"'{key}' is required and cannot be removed")
            new = {name: entry for name, entry in old.items() if name != key}
            return self._save_flow(event, old, new, {"flow": event, "module": key, "run_order": list(new)}, dry_run)

    def reorder_modules(self, event, order, dry_run=True):
        with self._lock():
            old = self._read_flow(event)
            if sorted(order) != sorted(old):
                raise AllskyError(f"The order must list each of these exactly once: {', '.join(old)}")
            self._check_order(order)
            new = {key: old[key] for key in order}
            return self._save_flow(event, old, new, {"flow": event, "from": list(old), "to": order}, dry_run)

    @staticmethod
    def _check_order(order):
        if "loadimage" in order and order[0] != "loadimage":
            raise AllskyError("'loadimage' must be first")
        if "saveimage" in order and order[-1] != "saveimage":
            raise AllskyError("'saveimage' must be last")

    # -------------------------------------------------------------- backups

    def list_backups(self):
        return [
            {"backup": path.name, "file": path.name.split("__", 1)[1]}
            for path in sorted(self.backup_dir.glob("*__*.json"), reverse=True)
        ]

    def restore_backup(self, backup, dry_run=True, restart=True):
        if backup not in [item["backup"] for item in self.list_backups()]:
            raise AllskyError(f"There is no backup named '{backup}'")
        saved = self._read_json(self.backup_dir / backup)
        name = backup.split("__", 1)[1]

        if name == self.settings_file.name:
            current = self._read_json(self.settings_file)
            options = self._options()
            changes = {
                key: value for key, value in saved.items()
                if key in options and not self._setting_blocked(options[key]) and current.get(key) != value
            }
            if not changes:
                return {"applied": False, "message": "The settings already match this backup"}
            with self._lock():
                return self._update_settings(changes, dry_run, restart, restoring=True)

        event = name.removeprefix("postprocessing_").removesuffix(".json")
        with self._lock():
            old = self._read_flow(event)
            saved = saved or {}
            if not self.allow_hardware:
                for key in set(saved) & set(old):
                    before, after = (
                        flow[key].get("metadata", {}).get("arguments") or {} for flow in (old, saved)
                    )
                    if any(before.get(pin) != after.get(pin) for pin in self._pins(key)):
                        raise AllskyError(f"This backup has different hardware pins for '{key}'; use the WebUI instead")
            result = {"flow": event, "from": list(old), "to": list(saved)}
            return self._save_flow(event, old, saved, result, dry_run)
