#!/usr/bin/env python3
"""DroidLab versioned JSON Lines backend. stdout is protocol-only; diagnostics use stderr."""
from __future__ import annotations
import json, logging, math, os, re, shlex, shutil, signal, subprocess, sys, tempfile, threading, time
from pathlib import Path
from typing import Any
from droidlab.core.command_guards import (
    explicit_device_selector, is_adb_target_connected, is_fastboot_target_connected,
    is_destructive_adb, is_destructive_fastboot, is_valid_partition_name,
    validate_device_selector,
)
from droidlab.core.process_runner import run_streaming, ProcessCancelledError
from droidlab.core.device_metadata import (
    first_property, parse_battery_level, parse_fastboot_getvar, parse_getprop_output,
)
from droidlab.core.fastboot_command import strip_adb_executable, strip_fastboot_executable
from droidlab.core import payload_dumper
from droidlab.core.debloat_catalog import lookup_guidance, load_catalog
from droidlab.core.tool_resolver import resolve_tool_path
from droidlab.core.windows_volumes import list_removable_drives
from droidlab.core.platform_tools_installer import (
    PLATFORM_TOOLS_VERSION, install_platform_tools,
)
from droidlab.core.file_transfer import (
    ensure_pull_target_is_new, publish_file_no_replace, validate_android_path,
    validate_pull_directory, validate_push_source,
)

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 1024 * 1024
MAX_RETAINED_OUTPUT = 64 * 1024
MAX_PROTOCOL_OUTPUT_CHARS = 64 * 1024
MAX_ACTIVE_REQUESTS = 8
_WRITE_LOCK = threading.Lock()
_ACTIVE_LOCK = threading.Lock()
_ACTIVE: dict[str, threading.Event] = {}
_WORKER_SLOTS = threading.BoundedSemaphore(MAX_ACTIVE_REQUESTS)
_DEVICE_LOCKS: dict[str, threading.Lock] = {}
_DEVICE_LOCKS_LOCK = threading.Lock()


class _AdbServerLock:
    """Coordinate normal ADB work with commands that restart or alter its server."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def acquire_shared(
        self,
        timeout: float,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._writer or self._waiting_writers:
                if cancel_event is not None and cancel_event.is_set():
                    raise ProcessCancelledError("Cancelled while waiting for the ADB server.")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(min(remaining, 0.1))
            if cancel_event is not None and cancel_event.is_set():
                raise ProcessCancelledError("Cancelled before acquiring the ADB server.")
            self._readers += 1
            return True

    def release_shared(self) -> None:
        with self._condition:
            if self._readers <= 0:
                raise RuntimeError("ADB shared lock released without ownership.")
            self._readers -= 1
            if self._readers == 0:
                self._condition.notify_all()

    def acquire_exclusive(
        self,
        timeout: float,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers:
                    if cancel_event is not None and cancel_event.is_set():
                        raise ProcessCancelledError("Cancelled while waiting for the ADB server.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(min(remaining, 0.1))
                if cancel_event is not None and cancel_event.is_set():
                    raise ProcessCancelledError("Cancelled before acquiring the ADB server.")
                self._writer = True
                return True
            finally:
                self._waiting_writers -= 1
                self._condition.notify_all()

    def release_exclusive(self) -> None:
        with self._condition:
            if not self._writer:
                raise RuntimeError("ADB exclusive lock released without ownership.")
            self._writer = False
            self._condition.notify_all()


_ADB_SERVER_LOCK = _AdbServerLock()
_ADB_SERVER_LOCK_TIMEOUT = 5.0
_MUTATING = {"apps.install", "apps.backup", "apps.restore", "adb.shell", "adb.reboot", "adb.sideload", "adb.transfer", "fastboot.flash", "fastboot.erase", "fastboot.reboot", "fastboot.wipe", "fastboot.set_active", "debloat.package.apply"}

def emit(message: dict[str, Any]) -> None:
    envelope = {"version": PROTOCOL_VERSION, "timestamp": time.time(), **message}
    encoded = json.dumps(envelope, separators=(",", ":"), ensure_ascii=False)
    with _WRITE_LOCK:
        sys.stdout.write(encoded + "\n")
        sys.stdout.flush()

def _bound_protocol_result(value: Any) -> Any:
    """Bound user-visible command output without truncating internal parsing."""
    if isinstance(value, dict):
        bounded = {}
        for key, item in value.items():
            if key == "output" and isinstance(item, str) and len(item) > MAX_PROTOCOL_OUTPUT_CHARS:
                omitted = len(item) - MAX_PROTOCOL_OUTPUT_CHARS
                bounded[key] = (
                    item[:MAX_PROTOCOL_OUTPUT_CHARS]
                    + f"\n[DroidLab: output truncated; {omitted} additional characters omitted]"
                )
            else:
                bounded[key] = _bound_protocol_result(item)
        return bounded
    if isinstance(value, list):
        return [_bound_protocol_result(item) for item in value]
    return value


def response(request_id: str, kind: str, **kwargs: Any) -> None:
    if kind == "completed" and isinstance(kwargs.get("result"), dict):
        kwargs["result"] = _bound_protocol_result(kwargs["result"])
    emit({"id": request_id, "type": kind, **kwargs})

tool_path = resolve_tool_path

def _require_complete_output(result: subprocess.CompletedProcess[str], purpose: str) -> None:
    """Reject truncated output when callers need a complete machine-readable listing."""
    if re.search(
        r"(?m)^\[DroidLab: \d+ additional output chunk\(s\) omitted\]$",
        result.stdout or "",
    ):
        raise RuntimeError(
            f"{purpose} output was truncated; no partial inventory was used. Refresh and retry."
        )


def run_capture(command: list[str], timeout: float = 10,
                cancel_event: threading.Event | None = None) -> subprocess.CompletedProcess[str]:
    return run_streaming(
        command,
        timeout=timeout,
        cancel_event=cancel_event,
        max_output_chars=MAX_RETAINED_OUTPUT,
    )

def bounded_timeout(value: Any, default: float, maximum: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result) or result <= 0:
        return default
    return min(result, maximum)

def adb_scan(cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    result = run_capture([tool_path("adb"), "devices", "-l"], 10, cancel_event)
    if result.returncode:
        raise RuntimeError(f"ADB scan failed: {result.stdout.strip() or result.returncode}")
    devices = []
    for line in result.stdout.splitlines()[1:]:
        fields = line.split()
        if len(fields) >= 2 and fields[1] in {"device", "recovery", "sideload", "unauthorized", "offline"}:
            details = {}
            for item in fields[2:]:
                if ":" in item:
                    key, value = item.split(":", 1)
                    details[key] = value
            devices.append({"serial": fields[0], "transport": "adb", "state": fields[1], "details": details})
    return devices

def fastboot_scan(cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    result = run_capture([tool_path("fastboot"), "devices", "-l"], 8, cancel_event)
    if result.returncode:
        raise RuntimeError(f"Fastboot scan failed: {result.stdout.strip() or result.returncode}")
    devices = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1].lower() in {"fastboot", "fastbootd"}:
            serial = fields[0]
            details = {}
            for item in fields[2:]:
                if ":" in item:
                    key, value = item.split(":", 1)
                    details[key] = value
            # The devices command reports both bootloader Fastboot and Fastbootd
            # as the same transport. Query the standard userspace flag so the UI
            # can distinguish the two without relying on a user-triggered info read.
            mode = "unknown"
            try:
                mode_result = run_capture(
                    [tool_path("fastboot"), "-s", serial, "getvar", "is-userspace"],
                    5,
                    cancel_event,
                )
                mode_output = (mode_result.stdout or "") + "\n" + (mode_result.stderr or "")
                userspace = parse_fastboot_getvar(mode_output, "is-userspace").lower()
                mode = {"yes": "fastbootd", "no": "bootloader"}.get(userspace, "unknown")
            except ProcessCancelledError:
                raise
            except Exception:
                # Older or vendor-specific Fastboot implementations may not
                # expose is-userspace. Keep the device usable, but mark unknown.
                mode = "unknown"
            devices.append({
                "serial": serial,
                "transport": "fastboot",
                "state": "fastboot",
                "mode": mode,
                "details": details,
            })
    return devices

def require_adb(serial: Any, states: tuple[str, ...] = ("device",), cancel_event: threading.Event | None = None) -> None:
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("An explicit device serial is required.")
    result = run_capture([tool_path("adb"), "devices", "-l"], 10, cancel_event)
    if not is_adb_target_connected(serial, result.stdout, result.returncode, states):
        state = None
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                fields = line.split()
                if len(fields) >= 2 and fields[0] == serial:
                    state = fields[1]
                    break
        if state == "unauthorized":
            raise RuntimeError(
                f"ADB device {serial!r} is unauthorized. Unlock the Android device, accept the "
                "“Allow USB debugging?” RSA fingerprint prompt, then press Refresh devices. "
                "If no prompt appears, revoke USB debugging authorizations in Developer options, "
                "unplug/reconnect USB, and accept the prompt again. No command was dispatched."
            )
        if state == "offline":
            raise RuntimeError(
                f"ADB device {serial!r} is offline. Reconnect USB or restart the ADB server, "
                "then refresh devices. No command was dispatched."
            )
        if result.returncode:
            raise RuntimeError(f"ADB device scan failed: {result.stdout.strip() or result.returncode}")
        raise RuntimeError(
            f"ADB target {serial!r} is not present in an allowed state ({', '.join(states)}). "
            "Refresh devices and select an online, authorized device. No command was dispatched."
        )

def require_fastboot(serial: Any, cancel_event: threading.Event | None = None) -> None:
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("An explicit Fastboot serial is required.")
    result = run_capture([tool_path("fastboot"), "devices", "-l"], 8, cancel_event)
    if not is_fastboot_target_connected(serial, result.stdout, result.returncode):
        raise RuntimeError(f"Fastboot target {serial!r} is not present in a fresh scan. No command was dispatched.")

def split_command_text(value: str) -> list[str]:
    """Parse a command field into argv, preserving Windows path separators."""
    tokens = shlex.split(value, posix=(os.name != "nt"))
    if os.name == "nt":
        # shlex's non-POSIX mode preserves the quote delimiters. Remove only
        # matching outer delimiters after tokenization; backslashes remain intact.
        tokens = [
            token[1:-1]
            if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}
            else token
            for token in tokens
        ]
    return tokens


def string_list(value: Any, name: str, maximum: int = 128) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > maximum:
        raise ValueError(f"{name} must be an array containing 1 to {maximum} strings.")
    if any(not isinstance(item, str) or not item or "\x00" in item for item in value):
        raise ValueError(f"{name} contains an invalid string.")
    return value

def require_confirmation(args: dict[str, Any], operation: str,
                         intent: dict[str, Any] | None = None) -> None:
    if args.get("confirmed") is not True:
        raise PermissionError(f"{operation} requires explicit confirmation in the desktop UI.")
    if intent is not None and args.get("confirmation") != intent:
        raise PermissionError(f"{operation} confirmation is missing, stale, or does not match the dispatched target and arguments.")

def execute(request_id: str, operation: str, args: dict[str, Any], cancel: threading.Event) -> dict[str, Any]:
    if operation == "system.ping":
        return {"status": "ok", "backend": "droidlab-python", "protocol_version": PROTOCOL_VERSION, "python": sys.version.split()[0]}
    if operation == "system.tools":
        tools = {}
        for name in ("adb", "fastboot", "payload-dumper-go"):
            try:
                tools[name] = {"available": True, "path": tool_path(name)}
            except Exception as exc:
                tools[name] = {"available": False, "error": str(exc)}
        return {"tools": tools}
    if operation == "system.platform_tools.install":
        intent = {
            "operation": "system.platform_tools.install",
            "version": PLATFORM_TOOLS_VERSION,
            "license_accepted": True,
        }
        require_confirmation(args, "Android Platform-Tools installation", intent)
        return install_platform_tools(license_accepted=True)
    if operation == "devices.list":
        devices, warnings = [], []
        for scanner, label in ((lambda: adb_scan(cancel), "adb"), (lambda: fastboot_scan(cancel), "fastboot")):
            try:
                devices.extend(scanner())
            except ProcessCancelledError:
                raise
            except Exception as exc:
                warnings.append({"transport": label, "message": str(exc)})
        return {"devices": devices, "warnings": warnings}
    if operation == "adb.shell":
        serial = args.get("serial")
        command_text = args.get("command_text")
        if command_text is not None:
            if not isinstance(command_text, str) or not command_text.strip() or "\x00" in command_text:
                raise ValueError("A non-empty Android shell command is required.")
            command = split_command_text(command_text)
            confirmation = {"operation": "adb.shell", "serial": serial, "command_text": command_text}
        else:
            command = string_list(args.get("command"), "command")
            confirmation = {"operation": "adb.shell", "serial": serial, "command": command}
        if not command:
            raise ValueError("A non-empty Android shell command is required.")
        require_adb(serial, cancel_event=cancel)
        require_confirmation(args, "ADB shell command", confirmation)
        cmd = [tool_path("adb"), "-s", serial, "shell", *command]
        response(request_id, "preflight", target=serial, command=cmd,
            destructive=is_destructive_adb(["shell", *command]))
        result = run_streaming(cmd, timeout=bounded_timeout(args.get("timeout_seconds"), 60, 900),
            cancel_event=cancel, on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"ADB shell exited with status {result.returncode}: {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        return {"exit_code": result.returncode, "output": result.stdout}

    if operation == "adb.command":
        serial = args.get("serial")
        command_text = args.get("command_text")
        if not isinstance(command_text, str) or not command_text.strip() or "\x00" in command_text:
            raise ValueError("A non-empty host ADB command is required.")
        command_args = strip_adb_executable(split_command_text(command_text))
        if not command_args:
            raise ValueError("A non-empty host ADB command is required.")
        command_args = string_list(command_args, "arguments")
        explicit_serial = explicit_device_selector(command_args, "adb")
        validate_device_selector(command_args, "adb", serial)
        values = list(command_args)
        index = 0
        takes_value = {"-s", "-t", "-H", "-P", "-L"}
        no_value = {"-d", "-e"}
        alternate_target_selector = False
        while index < len(values):
            token = values[index]
            if token in {"-t", "-d", "-e", "-H", "-P", "-L"}:
                alternate_target_selector = True
            if token in takes_value:
                index += 2
            elif token in no_value:
                index += 1
            elif token.startswith("-s="):
                index += 1
            elif token.startswith("-"):
                index += 1
            else:
                break
        verb = values[index].lower() if index < len(values) else ""
        discovery = verb in {"devices", "version", "help", "start-server", "kill-server", "connect", "disconnect"}
        if not discovery:
            if alternate_target_selector:
                raise ValueError(
                    "Targeted ADB commands must use the selected device serial; "
                    "transport and remote-server selectors are not allowed."
                )
            if not serial:
                raise ValueError("Select an authorized ADB device for this host command.")
            require_adb(serial, cancel_event=cancel)
            if explicit_serial is None:
                command_args = ["-s", serial, *command_args]
        if verb in {"reboot", "sideload"}:
            raise ValueError(f"Use the dedicated DroidLab {verb} workflow so transport state and confirmation are validated.")
        intent = {
            "operation": "adb.command",
            "serial": serial,
            "command_text": command_text,
        }
        require_confirmation(args, "Advanced host ADB command", intent)
        command = [tool_path("adb"), *command_args]
        response(request_id, "preflight", target=serial or "host",
            command=command, destructive=is_destructive_adb(["adb", *command_args]))
        result = run_streaming(command,
            timeout=bounded_timeout(args.get("timeout_seconds"), 180, 1800),
            cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(
                f"ADB host command exited with status {result.returncode}: "
                f"{result.stdout[-MAX_RETAINED_OUTPUT:]}"
            )
        return {"exit_code": result.returncode, "output": result.stdout, "serial": serial}
    if operation == "adb.reboot":
        serial, mode = args.get("serial"), args.get("mode", "system")
        if mode not in {"system", "bootloader", "recovery", "fastboot"}:
            raise ValueError("Unsupported reboot mode.")
        require_confirmation(args, "Device reboot", {
            "operation": "adb.reboot", "serial": serial, "mode": mode,
        })
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("An explicit device serial is required.")

        adb_result = run_capture([tool_path("adb"), "devices", "-l"], 10, cancel)
        adb_state = None
        if adb_result.returncode == 0:
            for line in adb_result.stdout.splitlines()[1:]:
                fields = line.split()
                if len(fields) >= 2 and fields[0] == serial:
                    adb_state = fields[1]
                    break

        if adb_state in {"device", "recovery"}:
            transport = "adb"
            command = [tool_path("adb"), "-s", serial, "reboot"] + ([] if mode == "system" else [mode])
        elif adb_state == "sideload":
            transport = "adb"
            command = [tool_path("adb"), "-s", serial, "reboot"] + ([] if mode == "system" else [mode])
        elif adb_state in {"unauthorized", "offline"}:
            require_adb(serial, cancel_event=cancel)
            raise RuntimeError("ADB device is not in a command-ready state.")
        else:
            # USB may already have transitioned to bootloader after a previous request.
            require_fastboot(serial, cancel_event=cancel)
            if mode == "bootloader":
                return {
                    "exit_code": 0,
                    "transport": "fastboot",
                    "message": "Device is already in Fastboot/bootloader mode.",
                }
            transport = "fastboot"
            command = [tool_path("fastboot"), "-s", serial, "reboot"]
            if mode == "recovery":
                command.append("recovery")
            elif mode == "fastboot":
                command.append("fastboot")

        response(request_id, "preflight", target=serial, command=command, destructive=False)
        result = run_streaming(
            command,
            timeout=35,
            cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream=transport, line=line),
        )
        if result.returncode:
            raise RuntimeError(f"{transport.upper()} reboot failed ({result.returncode}): {result.stdout}")
        return {
            "exit_code": 0,
            "transport": transport,
            "message": f"{transport.upper()} accepted reboot request to {mode}; USB mode transition is not verified.",
        }
    if operation == "adb.transfer":
        serial = args.get("serial")
        direction = args.get("direction")
        require_adb(serial, cancel_event=cancel)
        if direction == "push":
            source = validate_push_source(args.get("source_path"))
            destination = validate_android_path(args.get("destination_path"), "destination_path")
            intent = {
                "operation": "adb.transfer", "serial": serial, "direction": "push",
                "source_path": args.get("source_path"), "destination_path": args.get("destination_path"),
            }
            require_confirmation(args, "ADB push", intent)
            command = [tool_path("adb"), "-s", serial, "push", str(source), destination]
        elif direction == "pull":
            source = validate_android_path(args.get("source_path"), "source_path")
            destination = validate_pull_directory(args.get("destination_path"))
            ensure_pull_target_is_new(source, destination)
            intent = {
                "operation": "adb.transfer", "serial": serial, "direction": "pull",
                "source_path": args.get("source_path"), "destination_path": args.get("destination_path"),
            }
            require_confirmation(args, "ADB pull", intent)
            command = [tool_path("adb"), "-s", serial, "pull", source, str(destination)]
        else:
            raise ValueError("direction must be 'push' or 'pull'.")
        response(request_id, "preflight", target=serial, command=command, destructive=direction == "push")
        if direction == "pull":
            # Pull into a private sibling directory, then publish with an atomic
            # hard-link. This closes the check/use race and never overwrites a
            # file created by another process while the transfer is running.
            with tempfile.TemporaryDirectory(prefix=".droidlab-pull-", dir=destination) as staging:
                staged_command = [tool_path("adb"), "-s", serial, "pull", source, staging]
                result = run_streaming(
                    staged_command,
                    timeout=bounded_timeout(args.get("timeout_seconds"), 600, 3600),
                    cancel_event=cancel,
                    on_line=lambda line: response(request_id, "output", stream="stdout", line=line),
                )
                if result.returncode:
                    raise RuntimeError(
                        f"ADB pull failed ({result.returncode}); verify the device state before retrying. "
                        f"{result.stdout[-MAX_RETAINED_OUTPUT:]}"
                    )
                staged_file = Path(staging) / Path(source).name
                if staged_file.is_symlink() or not staged_file.is_file():
                    raise RuntimeError("ADB pull did not produce the expected regular file.")
                published = destination / staged_file.name
                try:
                    publish_file_no_replace(staged_file, published)
                except FileExistsError:
                    raise FileExistsError(f"Refusing to overwrite existing pull destination: {published}")
                return {
                    "exit_code": 0, "direction": direction,
                    "path": str(published), "output": result.stdout,
                }

        result = run_streaming(
            command, timeout=bounded_timeout(args.get("timeout_seconds"), 600, 3600),
            cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line),
        )
        if result.returncode:
            raise RuntimeError(
                f"ADB push failed ({result.returncode}); verify the destination before retrying. "
                f"{result.stdout[-MAX_RETAINED_OUTPUT:]}"
            )
        return {"exit_code": 0, "direction": direction, "output": result.stdout}

    if operation == "adb.sideload":
        serial, package = args.get("serial"), args.get("package_path")
        require_confirmation(args, "ADB recovery sideload", {
            "operation": "adb.sideload", "serial": serial, "package_path": package,
        })
        if not isinstance(package, str) or Path(package).suffix.lower() != ".zip" or not Path(package).expanduser().is_file():
            raise ValueError("Choose an existing OTA .zip package.")
        require_adb(serial, ("sideload", "recovery", "device"), cancel_event=cancel)
        command = [tool_path("adb"), "-s", serial, "sideload", str(Path(package).expanduser().resolve())]
        response(request_id, "preflight", target=serial, command=command, destructive=True)
        result = run_streaming(command, timeout=1800, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Sideload outcome uncertain (exit {result.returncode}). Check recovery state and output before retrying. {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        return {"exit_code": 0, "message": "ADB reported sideload command completion; update acceptance and boot are not verified."}
    if operation == "adb.bugreport":
        serial, output = args.get("serial"), args.get("output_path")
        require_adb(serial, cancel_event=cancel)
        if not isinstance(output, str) or not output.strip():
            raise ValueError("output_path is required.")
        destination = Path(output).expanduser().resolve()
        if destination.exists() or destination.is_symlink():
            raise ValueError("Bugreport destination exists; refusing to overwrite.")
        destination.parent.mkdir(parents=True, exist_ok=True)
        result = run_streaming([tool_path("adb"), "-s", serial, "bugreport", str(destination)],
            timeout=900, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Bugreport failed ({result.returncode}): {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        return {"path": str(destination), "exit_code": 0}
    if operation == "device.info":
        serial = args.get("serial")
        if not isinstance(serial, str) or not serial.strip():
            raise ValueError("An explicit device serial is required.")
        scan = execute(request_id, "devices.list", {}, cancel)
        device = next((item for item in scan["devices"] if item.get("serial") == serial), None)
        if device is None:
            raise RuntimeError(f"Device {serial!r} is no longer connected. Refresh devices and retry.")
        values = {
            "Brand / Manufacturer": "",
            "Device name / Model": serial,
            "Model code": "",
            "Codename": "",
            "Active slot": "",
            "Bootloader": "",
            "Android Version": "",
            "Android SDK": "",
            "Battery": "",
            "Mode": device.get("transport", "unknown"),
        }
        if device.get("transport") == "adb":
            if device.get("state") != "device":
                raise RuntimeError(f"ADB device is {device.get('state')}; authorize and reconnect before reading metadata.")
            result = run_streaming([tool_path("adb"), "-s", serial, "shell", "getprop"],
                timeout=30, cancel_event=cancel)
            if result.returncode:
                raise RuntimeError(f"ADB getprop failed: {result.stdout[-MAX_RETAINED_OUTPUT:]}")
            properties = parse_getprop_output(result.stdout)
            values.update({
                "Brand / Manufacturer": first_property(properties, "ro.product.manufacturer", "ro.product.brand"),
                "Device name / Model": first_property(properties, "ro.product.marketname", "ro.product.model") or serial,
                "Model code": first_property(properties, "ro.product.name", "ro.product.model"),
                "Codename": first_property(properties, "ro.product.device", "ro.build.product"),
                "Active slot": first_property(properties, "ro.boot.slot_suffix", "ro.boot.slot"),
                "Android Version": first_property(properties, "ro.build.version.release"),
                "Android SDK": first_property(properties, "ro.build.version.sdk"),
            })
            battery = run_streaming([tool_path("adb"), "-s", serial, "shell", "dumpsys", "battery"],
                timeout=15, cancel_event=cancel)
            battery_level = parse_battery_level(battery.stdout)
            if battery_level is not None:
                values["Battery"] = f"{battery_level}%"
        elif device.get("transport") == "fastboot":
            binary = tool_path("fastboot")
            def getvar(key: str) -> str:
                result = run_streaming([binary, "-s", serial, "getvar", key],
                    timeout=10, cancel_event=cancel)
                output = (result.stdout or "") + "\n" + (result.stderr or "")
                return parse_fastboot_getvar(output, key)
            userspace = getvar("is-userspace").lower()
            if userspace == "yes":
                fastboot_mode = "Fastbootd (userspace Fastboot)"
            elif userspace == "no":
                fastboot_mode = "Bootloader Fastboot"
            else:
                fastboot_mode = "Fastboot (submode unknown)"
            values.update({
                "Model code": getvar("product"),
                "Codename": getvar("product"),
                "Brand / Manufacturer": getvar("manufacturer"),
                "Active slot": getvar("current-slot"),
                "Bootloader": {"yes": "Unlocked", "no": "Locked"}.get(getvar("unlocked").lower(), "Unknown"),
                "Mode": fastboot_mode,
            })
        else:
            raise RuntimeError("Unsupported device transport.")
        return {"serial": serial, "transport": device.get("transport"), "state": device.get("state"), "metadata": values}
    if operation == "apps.install":
        serial, apk_path = args.get("serial"), args.get("apk_path")
        replace_existing = args.get("replace", True)
        if not isinstance(apk_path, str) or not apk_path.strip() or "\x00" in apk_path:
            raise ValueError("Choose an existing APK file.")
        if not isinstance(replace_existing, bool):
            raise ValueError("replace must be a boolean.")
        apk_file = Path(apk_path).expanduser().resolve()
        if apk_file.suffix.lower() != ".apk" or not apk_file.is_file():
            raise ValueError("Choose an existing Android .apk file.")
        require_adb(serial, cancel_event=cancel)
        intent = {"operation": "apps.install", "serial": serial,
                  "apk_path": apk_path, "replace": replace_existing}
        require_confirmation(args, "Android APK installation", intent)
        command = [tool_path("adb"), "-s", serial, "install"]
        if replace_existing:
            command.append("-r")
        command.append(str(apk_file))
        response(request_id, "preflight", target=serial, command=command, destructive=False)
        result = run_streaming(command, timeout=300, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"APK installation failed ({result.returncode}): {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        output = result.stdout.strip()
        if "success" not in output.casefold():
            raise RuntimeError(f"ADB did not confirm APK installation: {output or 'empty response'}")
        return {"serial": serial, "apk_path": str(apk_file), "output": output}

    if operation == "apps.backup":
        serial, package, backup_dir = args.get("serial"), args.get("package"), args.get("backup_dir")
        if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
            raise ValueError("Invalid Android package name.")
        if not isinstance(backup_dir, str) or not backup_dir.strip() or "\x00" in backup_dir:
            raise ValueError("Choose a backup destination folder.")
        destination = Path(backup_dir).expanduser().resolve()
        intent = {"operation": "apps.backup", "serial": serial, "package": package, "backup_dir": backup_dir}
        require_confirmation(args, "APK backup", intent)
        require_adb(serial, cancel_event=cancel)
        paths_result = run_capture([tool_path("adb"), "-s", serial, "shell", "pm", "path", package], 45, cancel)
        if paths_result.returncode:
            raise RuntimeError(f"Could not locate APK files for {package}: {paths_result.stdout[-MAX_RETAINED_OUTPUT:]}")
        remote_paths = []
        for line in paths_result.stdout.splitlines():
            value = line.strip()
            if not value.startswith("package:"):
                continue
            remote = value[len("package:"):]
            if not remote.startswith("/") or "\x00" in remote or ".." in Path(remote).parts:
                raise RuntimeError("Android returned an invalid APK path; backup was stopped.")
            if remote not in remote_paths:
                remote_paths.append(remote)
        if not remote_paths:
            raise RuntimeError(f"No installed APK paths were returned for {package}.")
        destination.mkdir(parents=True, exist_ok=True)
        package_dir = destination / package
        if package_dir.exists() or package_dir.is_symlink():
            raise FileExistsError(f"Refusing to overwrite existing APK backup: {package_dir}")
        stage_dir = Path(tempfile.mkdtemp(prefix=f".{package}.backup-", dir=destination))
        published = False
        try:
            staged_files = []
            for index, remote in enumerate(remote_paths):
                filename = "base.apk" if index == 0 else f"split_{index}.apk"
                local = stage_dir / filename
                command = [tool_path("adb"), "-s", serial, "pull", remote, str(local)]
                response(request_id, "preflight", target=serial, command=command, destructive=False)
                pulled = run_streaming(command, timeout=180, cancel_event=cancel,
                    on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
                if pulled.returncode or not local.is_file() or local.stat().st_size <= 0:
                    raise RuntimeError(f"APK backup failed for {filename}: {pulled.stdout[-MAX_RETAINED_OUTPUT:]}")
                staged_files.append(filename)

            # Reserve the final path exclusively; never replace an earlier backup.
            package_dir.mkdir()
            published = True
            for filename in staged_files:
                publish_file_no_replace(stage_dir / filename, package_dir / filename)

            manifest = {"schema_version": 1, "package": package, "files": staged_files,
                        "backup_type": "apk_files_only"}
            manifest_path = package_dir / "manifest.json"
            temporary_manifest = package_dir / "manifest.json.tmp"
            temporary_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            temporary_manifest.replace(manifest_path)
            return {"serial": serial, "package": package, "backup_dir": str(package_dir),
                    "files": staged_files, "output": f"Saved {len(staged_files)} APK file(s). App data is not included."}
        except Exception:
            if published:
                shutil.rmtree(package_dir, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

    if operation == "apps.restore":
        serial, backup_dir = args.get("serial"), args.get("backup_dir")
        if not isinstance(backup_dir, str) or not backup_dir.strip() or "\x00" in backup_dir:
            raise ValueError("Choose an application APK backup folder.")
        source = Path(backup_dir).expanduser().resolve()
        manifest_path = source / "manifest.json"
        if not manifest_path.is_file():
            raise ValueError("The selected folder does not contain a DroidLab APK backup manifest.")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("The APK backup manifest is unreadable.") from exc
        if not isinstance(manifest, dict):
            raise ValueError("The APK backup manifest must be a JSON object.")
        package = manifest.get("package")
        files = manifest.get("files")
        if manifest.get("schema_version") != 1 or not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
            raise ValueError("The APK backup manifest is invalid or unsupported.")
        if (
            not isinstance(files, list)
            or not files
            or len(files) > 64
            or any(
                not isinstance(name, str)
                or name != Path(name).name
                or Path(name).suffix.lower() != ".apk"
                for name in files
            )
            or len(set(files)) != len(files)
        ):
            raise ValueError("The APK backup manifest contains invalid or duplicate file names.")
        apk_files = [source / name for name in files]
        if any(
            item.is_symlink()
            or not item.is_file()
            or item.stat().st_size <= 0
            or item.resolve().parent != source
            for item in apk_files
        ):
            raise ValueError("One or more APK files are missing, empty, or unsafe in this backup.")
        apk_files = [item.resolve(strict=True) for item in apk_files]
        intent = {"operation": "apps.restore", "serial": serial, "backup_dir": backup_dir}
        require_confirmation(args, "APK backup restore", intent)
        require_adb(serial, cancel_event=cancel)
        command = [tool_path("adb"), "-s", serial, "install-multiple", "-r", *[str(item) for item in apk_files]]
        response(request_id, "preflight", target=serial, command=command, destructive=False)
        restored = run_streaming(command, timeout=300, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if restored.returncode:
            raise RuntimeError(f"APK restore failed ({restored.returncode}): {restored.stdout[-MAX_RETAINED_OUTPUT:]}")
        output = restored.stdout.strip()
        if "success" not in output.casefold():
            raise RuntimeError(f"ADB did not confirm APK restore: {output or 'empty response'}")
        return {"serial": serial, "package": package, "output": output}

    if operation == "debloat.catalog.list":
        entries, recommendations = load_catalog()
        return {
            "schema_version": 1,
            "source": "nightx24/ADB-App-Manager",
            "entries": [entries[key].to_dict() for key in sorted(entries, key=str.casefold)],
            "recommendations": [
                {"package": package, "risk": value[0], "impact": value[1]}
                for package, value in sorted(recommendations.items(), key=lambda item: item[0].casefold())
            ],
        }
    if operation == "debloat.package.guidance":
        package = args.get("package")
        if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
            raise ValueError("Invalid Android package name.")
        return lookup_guidance(package)
    if operation in {"debloat.packages.list", "apps.packages.list"}:
        serial = args.get("serial")
        user_id = args.get("user_id", 0)
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id < 0 or user_id > 2147483647:
            raise ValueError("user_id must be a non-negative Android user ID.")
        require_adb(serial, cancel_event=cancel)
        binary = tool_path("adb")
        base = [binary, "-s", serial, "shell", "pm", "list", "packages"]
        result = run_streaming([*base, "-u", "-f", "--user", str(user_id)], timeout=60, cancel_event=cancel)
        if result.returncode:
            raise RuntimeError(f"Package inventory failed ({result.returncode}): {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        _require_complete_output(result, "Package inventory")
        installed_result = run_streaming([*base, "-f", "--user", str(user_id)], timeout=45, cancel_event=cancel)
        if installed_result.returncode:
            raise RuntimeError(f"Could not inspect installed packages ({installed_result.returncode}): {installed_result.stdout[-MAX_RETAINED_OUTPUT:]}")
        _require_complete_output(installed_result, "Installed-package inventory")
        disabled_result = run_streaming([*base, "-d", "--user", str(user_id)], timeout=30, cancel_event=cancel)
        if disabled_result.returncode:
            raise RuntimeError(f"Could not inspect disabled packages ({disabled_result.returncode}): {disabled_result.stdout[-MAX_RETAINED_OUTPUT:]}")
        _require_complete_output(disabled_result, "Disabled-package inventory")
        system_result = run_streaming([*base, "-s", "-u", "--user", str(user_id)], timeout=30, cancel_event=cancel)
        if system_result.returncode:
            raise RuntimeError(f"Could not classify system packages ({system_result.returncode}): {system_result.stdout[-MAX_RETAINED_OUTPUT:]}")
        _require_complete_output(system_result, "System-package classification")
        def package_lines(output: str) -> set[str]:
            packages: set[str] = set()
            for line in output.splitlines():
                value = line.strip()
                if not value.startswith("package:"):
                    continue
                package_entry = value[len("package:"):]
                # With -f, PackageManager emits package:<apk-path>=<package-id>.
                # Without -f, it emits package:<package-id>.
                path, separator, package = package_entry.rpartition("=")
                packages.add(package if separator else package_entry)
            return packages
        installed = package_lines(installed_result.stdout)
        disabled = package_lines(disabled_result.stdout)
        system_packages = package_lines(system_result.stdout)
        system_prefixes = (
            "/system/", "/system_ext/", "/product/", "/vendor/", "/odm/",
            "/apex/", "/oem/", "/system_dlkm/", "/vendor_dlkm/", "/odm_dlkm/",
        )
        packages = {}
        for line in result.stdout.splitlines():
            value = line.strip()
            if not value.startswith("package:"):
                continue
            body = value[len("package:"):]
            path, separator, package = body.rpartition("=")
            package = package if separator else body
            if not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
                continue
            if package not in packages:
                packages[package] = {
                    "package": package, "apk_path": path if separator else "",
                    "system": package in system_packages or path.startswith(system_prefixes),
                    "installed": package in installed, "disabled": package in disabled,
                }
        return {"serial": serial, "user_id": user_id, "packages": [packages[key] for key in sorted(packages, key=str.casefold)]}
    if operation == "debloat.package.state":
        serial, package = args.get("serial"), args.get("package")
        user_id = args.get("user_id", 0)
        if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
            raise ValueError("Invalid Android package name.")
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id < 0 or user_id > 2147483647:
            raise ValueError("user_id must be a non-negative Android user ID.")
        require_adb(serial, cancel_event=cancel)
        result = run_streaming([tool_path("adb"), "-s", serial, "shell", "pm", "list", "packages", "-d", "--user", str(user_id)],
            timeout=30, cancel_event=cancel)
        if result.returncode:
            raise RuntimeError(f"Could not inspect disabled packages: {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        disabled = any(line.strip() == "package:" + package for line in result.stdout.splitlines())
        return {"serial": serial, "package": package, "user_id": user_id, "state": "disabled" if disabled else "enabled"}
    if operation == "debloat.package.apply":
        serial, package, action = args.get("serial"), args.get("package"), args.get("action")
        user_id = args.get("user_id", 0)
        if not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+", package):
            raise ValueError("Invalid Android package name.")
        if action not in {"disable", "uninstall", "enable", "restore"}:
            raise ValueError("Unsupported package action.")
        if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id < 0 or user_id > 2147483647:
            raise ValueError("user_id must be a non-negative Android user ID.")
        intent = {"operation": "debloat.package.apply", "serial": serial, "package": package, "action": action, "user_id": user_id}
        require_confirmation(args, "Android package state change", intent)
        require_adb(serial, cancel_event=cancel)
        inventory_args = ["-u"] if action == "restore" else []
        inventory = run_capture(
            [tool_path("adb"), "-s", serial, "shell", "pm", "list", "packages", *inventory_args, "--user", str(user_id)],
            30, cancel,
        )
        if inventory.returncode or not any(line.strip() == "package:" + package for line in inventory.stdout.splitlines()):
            message = ("The package is not known to this Android system image; it cannot be restored with install-existing."
                       if action == "restore" else
                       "The selected package is not installed for this user. Refresh the package list; no change was applied.")
            raise RuntimeError(message)
        if action == "restore":
            installed = run_capture(
                [tool_path("adb"), "-s", serial, "shell", "pm", "list", "packages", "--user", str(user_id)],
                30, cancel,
            )
            if installed.returncode:
                raise RuntimeError("Could not verify package installation state; no change was applied.")
            if any(line.strip() == "package:" + package for line in installed.stdout.splitlines()):
                raise RuntimeError("The package is already installed for this user; use Enable if it is disabled.")
        commands = {
            "disable": ["shell", "pm", "disable-user", "--user", str(user_id), package],
            "uninstall": ["shell", "pm", "uninstall", "--user", str(user_id), package],
            "enable": ["shell", "pm", "enable", "--user", str(user_id), package],
            "restore": ["shell", "cmd", "package", "install-existing", "--user", str(user_id), package],
        }
        command = [tool_path("adb"), "-s", serial, *commands[action]]
        response(request_id, "preflight", target=serial, command=command, destructive=action in {"disable", "uninstall"})
        result = run_streaming(command, timeout=90, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Package {action} failed ({result.returncode}): {result.stdout[-MAX_RETAINED_OUTPUT:]}")
        output = result.stdout.strip()
        accepted = (
            (action == "uninstall" and "success" in output.casefold()) or
            (action in {"disable", "enable"} and ("new state:" in output.casefold() or "enabled" in output.casefold() or "disabled" in output.casefold())) or
            (action == "restore" and ("success" in output.casefold() or "installed" in output.casefold()))
        )
        if not accepted:
            raise RuntimeError(f"Package manager did not confirm {action}: {output or 'empty response'}")
        return {"serial": serial, "package": package, "action": action, "user_id": user_id, "output": output}
    if operation == "adb.logcat.start":
        serial, filters = args.get("serial"), args.get("filters", [])
        require_adb(serial, cancel_event=cancel)
        if not isinstance(filters, list) or any(not isinstance(item, str) or "\x00" in item for item in filters):
            raise ValueError("filters must be strings.")
        command = [tool_path("adb"), "-s", serial, "logcat", *filters]
        duration = bounded_timeout(args.get("timeout_seconds"), 24 * 3600, 24 * 3600)
        try:
            result = run_streaming(command, timeout=duration, cancel_event=cancel,
                on_line=lambda line: response(request_id, "output", stream="logcat", line=line),
                max_output_chars=1024)
            return {"exit_code": result.returncode, "cancelled": cancel.is_set()}
        except subprocess.TimeoutExpired:
            # A configured capture window ending is a successful stop, not an error.
            return {
                "exit_code": 0,
                "cancelled": False,
                "duration_limit_reached": True,
                "duration_seconds": int(duration),
            }
    if operation == "fastboot.command":
        serial, raw_command = args.get("serial"), args.get("command")
        if not isinstance(raw_command, str) or not raw_command.strip() or "\x00" in raw_command:
            raise ValueError("A non-empty Fastboot command is required.")
        tokens = strip_fastboot_executable(split_command_text(raw_command))
        if not tokens:
            raise ValueError("A non-empty Fastboot command is required.")
        explicit_serial = explicit_device_selector(tokens, "fastboot")
        validate_device_selector(tokens, "fastboot", serial)
        # Discovery/help/version commands are useful without a connected device.
        discovery_verbs = {"devices", "help", "--help", "--version", "version"}
        verb_index = 0
        while verb_index < len(tokens) and tokens[verb_index].startswith("-"):
            token = tokens[verb_index]
            if token in {"-i", "-p", "-c", "--slot"} and verb_index + 1 < len(tokens):
                verb_index += 2
            else:
                verb_index += 1
        verb = tokens[verb_index].lower() if verb_index < len(tokens) else ""
        # A command carrying an explicit -s selector or Fastboot's -w wipe
        # option is device-targeted even when its verb normally looks host-side.
        # Never let a destructive global option downgrade a command to discovery.
        has_destructive_global_option = any(
            token.lower() == "-w" for token in tokens[:verb_index]
        )
        discovery = (
            verb in discovery_verbs
            and explicit_serial is None
            and not has_destructive_global_option
        )
        if not discovery and not serial:
            raise ValueError("Select a Fastboot device for this command.")
        if discovery and serial:
            serial = None
        intent = {"operation": "fastboot.command", "serial": serial, "command": raw_command}
        require_confirmation(args, "Advanced Fastboot command", intent)
        if not discovery:
            require_fastboot(serial, cancel_event=cancel)
            if explicit_serial is None:
                tokens = ["-s", serial, *tokens]
        command = [tool_path("fastboot"), *tokens]
        response(request_id, "preflight", target=serial or "host", command=command,
            destructive=False if discovery else is_destructive_fastboot(["fastboot", *tokens]))
        result = run_streaming(command, timeout=bounded_timeout(args.get("timeout_seconds"), 900, 1800),
            cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(
                f"Advanced Fastboot command failed ({result.returncode}); inspect device state before retrying."
            )
        return {"exit_code": 0, "command": tokens, "output": result.stdout, "serial": serial}
    if operation == "fastboot.flash":
        serial, partition, image = args.get("serial"), args.get("partition"), args.get("image_path")
        if not is_valid_partition_name(partition):
            raise ValueError("Invalid partition name.")
        if not isinstance(image, str) or not Path(image).expanduser().is_file():
            raise ValueError("Image file does not exist.")
        require_confirmation(args, "Fastboot flash", {
            "operation": "fastboot.flash", "serial": serial,
            "partition": partition, "image_path": image,
        })
        require_fastboot(serial, cancel_event=cancel)
        command = [tool_path("fastboot"), "-s", serial, "flash", partition, str(Path(image).expanduser().resolve())]
        response(request_id, "preflight", target=serial, command=command, destructive=True)
        result = run_streaming(command, timeout=bounded_timeout(args.get("timeout_seconds"), 900, 3600),
            cancel_event=cancel, on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Fastboot flash failed ({result.returncode}); device state may be uncertain. Inspect before retrying.")
        return {"exit_code": 0, "message": "Fastboot reported flash completion; bootability is not verified."}
    if operation == "fastboot.erase":
        serial, partition = args.get("serial"), args.get("partition")
        if not is_valid_partition_name(partition):
            raise ValueError("Invalid partition name.")
        require_confirmation(args, "Fastboot erase", {
            "operation": "fastboot.erase", "serial": serial, "partition": partition,
        })
        require_fastboot(serial, cancel_event=cancel)
        command = [tool_path("fastboot"), "-s", serial, "erase", partition]
        response(request_id, "preflight", target=serial, command=command, destructive=True)
        result = run_streaming(command, timeout=180, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Fastboot erase failed ({result.returncode}); inspect device state before retrying.")
        return {"exit_code": 0, "message": "Fastboot reported erase completion."}
    if operation == "fastboot.partitions":
        serial = args.get("serial")
        require_fastboot(serial, cancel_event=cancel)
        binary = tool_path("fastboot")
        result = run_streaming([binary, "-s", serial, "getvar", "all"], timeout=30, cancel_event=cancel)
        output = (result.stdout or "") + "\n" + (result.stderr or "")
        if result.returncode and not output.strip():
            raise RuntimeError("Fastboot partition discovery failed.")
        partitions: dict[str, dict[str, str]] = {}
        pattern = re.compile(r"(?im)^\s*(?:\(bootloader\)\s*)?(partition-size|partition-type|has-slot|is-logical):([A-Za-z0-9_.-]+)\s*:\s*(.*?)\s*$")
        for match in pattern.finditer(output):
            field, name, value = match.groups()
            entry = partitions.setdefault(name, {"name": name})
            entry[{"partition-size": "size", "partition-type": "type", "has-slot": "has_slot", "is-logical": "is_logical"}[field.lower()]] = value
        if not partitions:
            raise RuntimeError("The bootloader did not expose partition metadata. Some devices restrict getvar all; use partition names from the firmware package.")
        return {"serial": serial, "partitions": [partitions[name] for name in sorted(partitions, key=str.casefold)], "source": "fastboot getvar all"}

    if operation == "fastboot.set_active":
        serial, slot = args.get("serial"), str(args.get("slot", "")).lower()
        if slot not in {"a", "b", "other"}:
            raise ValueError("Active slot must be a, b, or other.")
        require_confirmation(args, "Fastboot active-slot change", {
            "operation": "fastboot.set_active", "serial": serial, "slot": slot,
        })
        require_fastboot(serial, cancel_event=cancel)
        binary = tool_path("fastboot")
        attempts = (
            [[binary, "-s", serial, "set_active", "other"]]
            if slot == "other" else
            [[binary, "-s", serial, "--set-active=" + slot],
             [binary, "-s", serial, "set_active", slot]]
        )
        output = ""
        for index, command in enumerate(attempts):
            response(request_id, "preflight", target=serial, command=command, destructive=True)
            result = run_streaming(command, timeout=20, cancel_event=cancel,
                on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
            output = result.stdout
            if result.returncode == 0:
                return {"exit_code": 0, "serial": serial, "slot": slot, "output": output}
            if index == 0:
                continue
        raise RuntimeError("Fastboot could not change active slot. Device state was not verified; inspect current-slot before retrying. " + output[-MAX_RETAINED_OUTPUT:])
    if operation == "fastboot.reboot":
        serial, mode = args.get("serial"), args.get("mode", "system")
        if mode not in {"system", "recovery", "bootloader", "fastbootd"}:
            raise ValueError("Unsupported Fastboot reboot mode.")
        require_confirmation(args, "Fastboot reboot", {
            "operation": "fastboot.reboot", "serial": serial, "mode": mode,
        })
        require_fastboot(serial, cancel_event=cancel)
        command = [tool_path("fastboot"), "-s", serial]
        command += (["reboot"] if mode == "system" else
                    ["reboot", "recovery"] if mode == "recovery" else
                    ["reboot", "fastboot"] if mode == "fastbootd" else
                    ["reboot", "bootloader"])
        result = run_streaming(command, timeout=45, cancel_event=cancel)
        if result.returncode:
            raise RuntimeError(f"Fastboot reboot failed: {result.stdout}")
        return {"exit_code": 0, "message": f"Fastboot accepted reboot request to {mode}; transition is not verified."}
    if operation == "fastboot.wipe":
        serial = args.get("serial")
        require_confirmation(args, "Fastboot wipe userdata", {
            "operation": "fastboot.wipe", "serial": serial, "mode": "wipe-userdata",
        })
        require_fastboot(serial, cancel_event=cancel)
        command = [tool_path("fastboot"), "-s", serial, "-w"]
        response(request_id, "preflight", target=serial, command=command, destructive=True)
        result = run_streaming(command, timeout=600, cancel_event=cancel,
            on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
        if result.returncode:
            raise RuntimeError(f"Fastboot wipe failed ({result.returncode}); device state may be uncertain.")
        return {"exit_code": 0, "message": "Fastboot reported userdata/cache wipe completion."}
    if operation == "storage.removable_drives":
        return {"drives": list_removable_drives()}
    if operation == "payload.inspect":
        parts = payload_dumper.inspect_source(args.get("source_path"),
            progress=lambda line: response(request_id, "output", stream="payload", line=line), cancel_event=cancel)
        return {"partitions": parts}
    if operation == "payload.extract":
        selected = args.get("partitions") or None
        if selected is not None and (not isinstance(selected, list) or any(not is_valid_partition_name(p) for p in selected)):
            raise ValueError("Invalid partition list.")
        files = payload_dumper.extract(args.get("source_path"), args.get("output_dir"), selected,
            progress=lambda line: response(request_id, "output", stream="payload", line=line),
            cancel_event=cancel, fingerprint=bool(args.get("sha256", False)))
        return {"files": files}
    raise ValueError(f"Unknown operation: {operation}")

def _operation_uses_adb(operation: str) -> bool:
    return (
        operation.startswith("adb.")
        or operation.startswith("debloat.")
        or operation in {"devices.list", "device.info"}
    )


def _adb_server_control_requires_exclusive(args: dict[str, Any]) -> bool:
    raw = args.get("command_text", "")
    try:
        tokens = strip_adb_executable(split_command_text(raw))
    except (TypeError, ValueError):
        return True
    index = 0
    takes_value = {"-s", "-t", "-H", "-P", "-L"}
    flags = {"-d", "-e"}
    while index < len(tokens):
        token = tokens[index]
        if token in takes_value:
            index += 2
        elif token in flags or token.startswith("-s="):
            index += 1
        elif token.startswith("-"):
            index += 1
        else:
            break
    verb = tokens[index].lower() if index < len(tokens) else ""
    return verb in {
        "start-server", "kill-server", "connect", "disconnect",
        "nodaemon", "server",
    }


def _device_command_requires_lock(operation: str, args: dict[str, Any]) -> bool:
    """Return whether an advanced command may mutate the selected device.

    Read-only allowlists are intentionally narrow. Unknown commands are treated
    as mutations so new ADB/Fastboot verbs do not bypass per-device serialization.
    """
    if operation == "adb.command":
        raw = args.get("command_text", "")
        try:
            tokens = strip_adb_executable(split_command_text(raw))
        except (TypeError, ValueError):
            return True
        index = 0
        takes_value = {"-s", "-t", "-H", "-P", "-L"}
        flags = {"-d", "-e"}
        while index < len(tokens):
            token = tokens[index]
            if token in takes_value:
                index += 2
            elif token in flags:
                index += 1
            elif token.startswith("-s="):
                index += 1
            elif token.startswith("-"):
                # Do not guess whether an unknown option consumes a value.
                index += 1
            else:
                break
        verb = tokens[index].lower() if index < len(tokens) else ""
        host_only = {
            "devices", "version", "help", "start-server", "kill-server",
            "connect", "disconnect",
        }
        read_only = {
            "pull", "logcat", "get-state", "get-serialno", "get-devpath",
            "wait-for-device", "features", "jdwp",
        }
        return verb not in host_only and verb not in read_only

    if operation == "fastboot.command":
        raw = args.get("command", "")
        try:
            tokens = strip_fastboot_executable(split_command_text(raw))
        except (TypeError, ValueError):
            return True
        index = 0
        takes_value = {"-i", "-p", "-c", "--slot"}
        while index < len(tokens):
            token = tokens[index]
            if token in takes_value and index + 1 < len(tokens):
                index += 2
            elif token.startswith("-"):
                index += 1
            else:
                break
        # Fastboot's -w global option requests a userdata/cache wipe. Never
        # classify a command carrying it as read-only, even if its verb looks
        # like discovery; keep it serialized and require a selected device.
        if any(token.lower() == "-w" for token in tokens[:index]):
            return True
        verb = tokens[index].lower() if index < len(tokens) else ""
        if verb in {"devices", "help", "--help", "--version", "version", "getvar"}:
            return False
        # Fastboot's flashing get_unlock_ability is a read-only capability query.
        if tokens[index:index + 2] and [part.lower() for part in tokens[index:index + 2]] == [
            "flashing", "get_unlock_ability"
        ]:
            return False
        return True

    return operation in _MUTATING


def handle(
    message: dict[str, Any],
    cancel: threading.Event,
    release_worker_slot: bool = False,
) -> None:
    request_id, operation, args = message["id"], message["operation"], message["args"]
    lock = None
    lock_acquired = False
    adb_lock_mode = None
    try:
        response(request_id, "accepted", operation=operation)
        if _operation_uses_adb(operation):
            exclusive = (
                operation == "adb.command"
                and _adb_server_control_requires_exclusive(args)
            )
            acquired = (
                _ADB_SERVER_LOCK.acquire_exclusive(_ADB_SERVER_LOCK_TIMEOUT, cancel)
                if exclusive else
                _ADB_SERVER_LOCK.acquire_shared(_ADB_SERVER_LOCK_TIMEOUT, cancel)
            )
            if not acquired:
                raise RuntimeError(
                    "ADB is busy with another device operation. Stop the active operation "
                    "and retry this ADB server or device command."
                )
            adb_lock_mode = "exclusive" if exclusive else "shared"

        if _device_command_requires_lock(operation, args):
            serial = args.get("serial")
            if not isinstance(serial, str) or not serial:
                raise ValueError("An explicit target serial is required.")
            with _DEVICE_LOCKS_LOCK:
                lock = _DEVICE_LOCKS.setdefault(serial, threading.Lock())
            if not lock.acquire(timeout=0.1):
                lock = None
                raise RuntimeError(
                    f"Another mutating operation is already active for device {serial}."
                )
            lock_acquired = True

        result = execute(request_id, operation, args, cancel)
        response(request_id, "completed", result=result, cancelled=cancel.is_set())
    except ProcessCancelledError:
        response(
            request_id,
            "cancelled",
            message=(
                "Host process cancelled. This does not roll back changes "
                "already accepted by device firmware."
            ),
        )
    except Exception as exc:
        logging.exception("Operation %s failed", operation)
        response(
            request_id,
            "failed",
            error={"code": type(exc).__name__, "message": str(exc)},
        )
    finally:
        if lock is not None and lock_acquired:
            lock.release()
        if adb_lock_mode == "exclusive":
            _ADB_SERVER_LOCK.release_exclusive()
        elif adb_lock_mode == "shared":
            _ADB_SERVER_LOCK.release_shared()
        with _ACTIVE_LOCK:
            _ACTIVE.pop(request_id, None)
        if release_worker_slot:
            _WORKER_SLOTS.release()

def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=os.environ.get("DROIDLAB_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(message)s")
    workers: list[threading.Thread] = []

    def request_shutdown(signum: int, _frame: Any) -> None:
        logging.info("Received shutdown signal %s; cancelling active child operations.", signum)
        with _ACTIVE_LOCK:
            active_events = list(_ACTIVE.values())
        for event in active_events:
            event.set()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)
    try:
      while True:
        raw = sys.stdin.buffer.readline(MAX_LINE_BYTES + 1)
        if not raw:
            break
        if len(raw) > MAX_LINE_BYTES:
            logging.error("Rejected oversized protocol line.")
            while raw and not raw.endswith(b"\n"):
                raw = sys.stdin.buffer.readline(MAX_LINE_BYTES + 1)
            continue
        try:
            message = json.loads(raw.decode("utf-8"))
            if not isinstance(message, dict) or message.get("version") != PROTOCOL_VERSION:
                raise ValueError("Unsupported protocol version.")
            request_id, operation, args = message.get("id"), message.get("operation"), message.get("args", {})
            if (
                not isinstance(request_id, str)
                or not request_id.strip()
                or not isinstance(operation, str)
                or not operation.strip()
                or not isinstance(args, dict)
            ):
                raise ValueError("Invalid request envelope.")
            if operation == "system.cancel":
                target = args.get("request_id")
                if not isinstance(target, str) or not target.strip():
                    emit({
                        "id": request_id,
                        "type": "failed",
                        "error": {
                            "code": "InvalidRequest",
                            "message": "system.cancel requires a non-empty request_id.",
                        },
                    })
                    continue
                with _ACTIVE_LOCK:
                    event = _ACTIVE.get(target)
                if event is not None:
                    event.set()
                emit({"id": request_id, "type": "completed",
                    "result": {"cancel_requested": event is not None, "target": target}})
                continue
            if len(json.dumps(message).encode("utf-8")) > MAX_LINE_BYTES:
                raise ValueError("Request exceeds maximum size.")
            cancel = threading.Event()
            with _ACTIVE_LOCK:
                if request_id in _ACTIVE:
                    emit({
                        "id": request_id,
                        "type": "failed",
                        "error": {"code": "DuplicateRequestId", "message": "Request ID is already active."},
                    })
                    continue
                if not _WORKER_SLOTS.acquire(blocking=False):
                    emit({
                        "id": request_id,
                        "type": "failed",
                        "error": {"code": "BackendBusy", "message": "Backend is at its active request limit. Retry after an operation finishes."},
                    })
                    continue
                _ACTIVE[request_id] = cancel
            worker = threading.Thread(target=handle, args=(message, cancel, True), daemon=False)
            try:
                worker.start()
            except BaseException:
                with _ACTIVE_LOCK:
                    _ACTIVE.pop(request_id, None)
                _WORKER_SLOTS.release()
                raise
            workers.append(worker)
            workers = [thread for thread in workers if thread.is_alive()]
        except Exception as exc:
            logging.warning("Rejected protocol input: %s", exc)
    finally:
        # EOF and process signals both cancel children and wait for process-tree cleanup.
        with _ACTIVE_LOCK:
            active_events = list(_ACTIVE.values())
        for event in active_events:
            event.set()
        for worker in workers:
            worker.join()

if __name__ == "__main__":
    main()
