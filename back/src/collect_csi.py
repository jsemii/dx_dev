#!/usr/bin/env python3
"""Collect ESP-CSI serial output into a session CSV and metadata JSON."""

from __future__ import annotations

import argparse
import csv
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ESP_CSI_ROOT = PROJECT_ROOT.parent / "firmware" / "esp-csi"
EXAMPLE_DIR = ESP_CSI_ROOT / "examples" / "get-started" / "csi_recv"
SDKCONFIG_PATH = EXAMPLE_DIR / "sdkconfig"
DEFAULT_PORT = "/dev/cu.usbserial-0001"
PROMPT_MARKER = b"please input ssid password:"
GOT_IPV4_MARKER = b"got ipv4 event:"
WIFI_FAILED_MARKERS = (b"wifi connect failed!", b"wifi connect failed ")
WIFI_DISCONNECTED_PATTERN = re.compile(rb"wi-fi disconnected\s+(-?\d+)\b")
MAX_LINE_BYTES = 64 * 1024
MAX_SSID_BYTES = 31
MAX_PASSWORD_BYTES = 63
PARSE_ERROR_REASONS = (
    "non_ascii",
    "invalid_csv",
    "wrong_field_count",
    "invalid_mac",
    "invalid_integer",
    "invalid_csi_json",
    "csi_length_mismatch",
    "truncated_or_oversized",
    "unknown_parse_error",
)
IGNORED_LINE_REASONS = (
    "empty",
    "normal_boot_or_status_log",
    "csi_fragment",
    "other",
)

# This is the ESP32-S3 branch's header in main/app_main.c. Keep the names and
# order aligned with the firmware output, including its rx_format label.
CSI_FIELDS = (
    "type",
    "id",
    "mac",
    "rssi",
    "rate",
    "sig_mode",
    "mcs",
    "bandwidth",
    "smoothing",
    "not_sounding",
    "aggregation",
    "stbc",
    "fec_coding",
    "sgi",
    "noise_floor",
    "ampdu_cnt",
    "channel",
    "secondary_channel",
    "local_timestamp",
    "ant",
    "sig_len",
    "rx_format",
    "len",
    "first_word",
    "data",
)
INTEGER_FIELDS = tuple(
    field for field in CSI_FIELDS if field not in {"type", "mac", "data"}
)
OUTPUT_FIELDS = ("received_at", "site_id", "session_id", "label") + CSI_FIELDS
DOOR_EVENT_FIELDS = (
    "received_at",
    "site_id",
    "session_id",
    "label",
    "device_timestamp",
    "door_raw",
    "door_state",
)
DOOR_STATE_BY_RAW = {0: "CLOSED", 1: "OPEN"}
SAFE_SITE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAC_ADDRESS = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


class CSIParseError(ValueError):
    """Raised when a CSI_DATA line does not match the firmware schema."""

    def __init__(self, reason: str):
        self.reason = (
            reason if reason in PARSE_ERROR_REASONS else "unknown_parse_error"
        )
        super().__init__(self.reason)


class CredentialPromptDetected(RuntimeError):
    """Raised when the firmware asks for Wi-Fi credentials."""


class ProvisioningError(RuntimeError):
    """Raised when interactive provisioning cannot safely continue."""


class WiFiConnectionFailed(RuntimeError):
    """Raised when firmware reports that Wi-Fi connection failed."""


@dataclass(frozen=True)
class LineResult:
    outcome: str
    reason: str | None = None
    csi_id: int | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def parse_csi_line(line: str) -> dict[str, Any]:
    """Parse and validate one complete ESP32-S3 CSI_DATA CSV line."""
    line = line.rstrip("\r\n")
    if not line.startswith("CSI_DATA,"):
        raise CSIParseError("unknown_parse_error")

    try:
        rows = list(csv.reader([line], strict=True))
    except csv.Error as exc:
        raise CSIParseError("invalid_csv") from exc

    if len(rows) != 1 or len(rows[0]) != len(CSI_FIELDS):
        raise CSIParseError("wrong_field_count")

    parsed: dict[str, Any] = dict(zip(CSI_FIELDS, rows[0], strict=True))
    if parsed["type"] != "CSI_DATA":
        raise CSIParseError("unknown_parse_error")
    if not MAC_ADDRESS.fullmatch(parsed["mac"]):
        raise CSIParseError("invalid_mac")

    for field in INTEGER_FIELDS:
        try:
            parsed[field] = int(parsed[field], 10)
        except (TypeError, ValueError) as exc:
            raise CSIParseError("invalid_integer") from exc

    if parsed["len"] < 0:
        raise CSIParseError("invalid_integer")

    try:
        csi_values = json.loads(parsed["data"])
    except (json.JSONDecodeError, TypeError) as exc:
        raise CSIParseError("invalid_csi_json") from exc

    if not isinstance(csi_values, list):
        raise CSIParseError("invalid_csi_json")
    if any(type(value) is not int for value in csi_values):
        raise CSIParseError("invalid_csi_json")
    if len(csi_values) != parsed["len"]:
        raise CSIParseError("csi_length_mismatch")

    # Canonical JSON plus csv.writer guarantees that the array remains one cell.
    parsed["data"] = json.dumps(csi_values, separators=(",", ":"))
    return parsed


def read_firmware_info() -> dict[str, Any]:
    """Read build identity without invoking idf.py or touching the build."""
    try:
        config_text = SDKCONFIG_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"cannot read {SDKCONFIG_PATH}") from exc

    def required(pattern: str, name: str) -> str:
        match = re.search(pattern, config_text, flags=re.MULTILINE)
        if not match:
            raise RuntimeError(f"cannot determine {name} from sdkconfig")
        return match.group(1)

    baud_rate = int(
        required(r"^CONFIG_ESPTOOLPY_MONITOR_BAUD=(\d+)$", "monitor baud rate")
    )
    target_chip = required(r'^CONFIG_IDF_TARGET="([^"]+)"$', "target chip")
    esp_idf_version = required(
        r"^# Espressif IoT Development Framework \(ESP-IDF\) "
        r"([^ ]+) Project Configuration$",
        "ESP-IDF version",
    )

    if target_chip != "esp32s3":
        raise RuntimeError(
            f"this parser is tied to the ESP32-S3 schema, but sdkconfig targets {target_chip}"
        )

    try:
        firmware_git_commit = subprocess.run(
            ["git", "-C", str(ESP_CSI_ROOT), "rev-parse", "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("cannot determine the ESP-CSI Git commit") from exc

    if not re.fullmatch(r"[0-9a-fA-F]{40}", firmware_git_commit):
        raise RuntimeError("ESP-CSI Git commit is not a full commit hash")

    return {
        "baud_rate": baud_rate,
        "target_chip": target_chip,
        "esp_idf_version": esp_idf_version,
        "firmware_git_commit": firmware_git_commit.lower(),
    }


def validate_site_id(value: str) -> str:
    if not SAFE_SITE_ID.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "use 1-64 ASCII letters, digits, '.', '_' or '-' (first must be alphanumeric)"
        )
    return value


def positive_duration(value: str) -> float:
    try:
        duration = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("duration must be a number") from exc
    if not (duration > 0.0) or duration == float("inf"):
        raise argparse.ArgumentTypeError("duration must be a finite positive number")
    return duration


def make_session_id() -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    return f"{timestamp}-{secrets.token_hex(4)}"


def write_metadata(path: Path, metadata: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(".json.tmp")
    with temporary_path.open("w", encoding="utf-8") as output:
        json.dump(metadata, output, ensure_ascii=False, indent=2)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary_path, path)


def write_csi_row(
    writer: csv.DictWriter,
    parsed: dict[str, Any],
    *,
    site_id: str,
    session_id: str,
    label: str,
    received_at: str | None = None,
) -> None:
    row = {
        "received_at": received_at or utc_now_iso(),
        "site_id": site_id,
        "session_id": session_id,
        "label": label,
        **parsed,
    }
    writer.writerow(row)

def parse_door_event_line(line: str) -> dict[str, Any]:
    """Parse DOOR_EVENT,<device_timestamp>,<door_raw>."""
    fields = line.rstrip("\r\n").split(",")

    if len(fields) != 3 or fields[0] != "DOOR_EVENT":
        raise ValueError("invalid door event format")

    try:
        device_timestamp = int(fields[1], 10)
        door_raw = int(fields[2], 10)
    except ValueError as exc:
        raise ValueError("invalid door event integer") from exc

    if door_raw not in DOOR_STATE_BY_RAW:
        raise ValueError("door_raw must be 0 or 1")

    return {
        "device_timestamp": device_timestamp,
        "door_raw": door_raw,
        "door_state": DOOR_STATE_BY_RAW[door_raw],
    }

def classify_ignored_line(raw_line: bytes) -> str:
    """Classify an ignored line without retaining or returning its content."""
    if not raw_line:
        return "empty"

    lowered = raw_line.lower()
    if b"csi_data" in lowered or lowered.startswith((b"csi_", b"data,")):
        return "csi_fragment"

    status_prefixes = (
        b"esp-rom:",
        b"rst:",
        b"saved pc:",
        b"mode:",
        b"load:",
        b"entry ",
        b"type,",
    )
    if (
        re.match(rb"^[iwevd] \(\d+\)", lowered)
        or lowered.startswith(status_prefixes)
        or PROMPT_MARKER in lowered
    ):
        return "normal_boot_or_status_log"
    return "other"


def process_serial_line(
    raw_line: bytes,
    writer: csv.DictWriter,
    *,
    site_id: str,
    session_id: str,
    label: str,
    received_at: str | None = None,
) -> LineResult:
    """Process a line and return only a safe outcome, reason, and CSI id."""
    if PROMPT_MARKER in raw_line.lower():
        raise CredentialPromptDetected
    if not raw_line.startswith(b"CSI_DATA,"):
        return LineResult("ignored", classify_ignored_line(raw_line))
    try:
        decoded = raw_line.decode("ascii", errors="strict")
    except UnicodeDecodeError:
        return LineResult("parse_failed", "non_ascii")
    try:
        parsed = parse_csi_line(decoded)
    except CSIParseError as exc:
        return LineResult("parse_failed", exc.reason)
    except Exception:
        return LineResult("parse_failed", "unknown_parse_error")
    write_csi_row(
        writer,
        parsed,
        site_id=site_id,
        session_id=session_id,
        label=label,
        received_at=received_at,
    )
    return LineResult("valid", csi_id=parsed["id"])


def provision_over_serial(serial_port: Any) -> None:
    """Read credentials from a TTY and send them directly to the firmware."""
    if not sys.stdin.isatty():
        raise ProvisioningError(
            "Interactive provisioning requires a local TTY; no credentials were read."
        )

    try:
        ssid = input("SSID: ")
        with warnings.catch_warnings():
            # getpass otherwise falls back to echoed input when secure terminal
            # control is unavailable, which is not acceptable for credentials.
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Password: ")
    except EOFError as exc:
        raise ProvisioningError(
            "Interactive provisioning input ended before credentials were complete."
        ) from exc
    except getpass.GetPassWarning as exc:
        raise ProvisioningError(
            "Secure password input is unavailable; no credentials were sent."
        ) from exc

    if (
        not ssid
        or not password
        or any(character.isspace() for character in ssid)
        or any(character.isspace() for character in password)
    ):
        raise ProvisioningError(
            "Provisioning stopped: use a 2.4 GHz network whose SSID and password "
            "are non-empty and contain no whitespace."
        )

    ssid_bytes = ssid.encode("utf-8")
    password_bytes = password.encode("utf-8")
    if len(ssid_bytes) > MAX_SSID_BYTES or len(password_bytes) > MAX_PASSWORD_BYTES:
        raise ProvisioningError(
            "Provisioning stopped: the SSID or password exceeds the firmware's "
            "supported byte length."
        )

    payload = ssid_bytes + b" " + password_bytes + b"\r"
    # Discard boot output and a stale prompt that may have accumulated while the
    # user was entering credentials. This does not write or expose their values.
    serial_port.reset_input_buffer()
    bytes_written = serial_port.write(payload)
    if bytes_written != len(payload):
        raise ProvisioningError("Provisioning transmission was incomplete.")
    serial_port.flush()


def collect(args: argparse.Namespace, firmware_info: dict[str, Any]) -> int:
    # Import here so parser tests do not need to open or emulate a serial device.
    import serial

    session_id = make_session_id()
    local_date = datetime.now().astimezone().date().isoformat()
    csv_path = (
        PROJECT_ROOT
        / "data"
        / "raw"
        / args.site_id
        / local_date
        / f"{session_id}.csv"
    )
    metadata_path = PROJECT_ROOT / "data" / "metadata" / f"{session_id}.json"
    door_csv_path = csv_path.with_name(f"{session_id}.door.csv")
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    started_at = utc_now_iso()
    valid_rows = 0
    door_event_rows = 0
    door_parse_failed_rows = 0 
    ignored_rows = 0
    parse_failed_rows = 0
    parse_error_counts = {reason: 0 for reason in PARSE_ERROR_REASONS}
    ignored_line_counts = {reason: 0 for reason in IGNORED_LINE_REASONS}
    total_received_bytes = 0
    completed_line_count = 0
    max_in_waiting = 0
    max_pending_buffer_bytes = 0
    min_parseable_csi_id = None
    max_parseable_csi_id = None
    capture_started_at = None
    capture_ended_at = None
    capture_started_monotonic = None
    capture_deadline = None
    connection_wait_started_monotonic = None
    connection_wait_seconds = None
    connection_events: list[dict[str, Any]] = []
    credentials_sent = False
    termination_reason = "startup_error"
    exit_code = 1
    serial_port = None
    csv_file: TextIO | None = None
    door_csv_file: TextIO | None = None
    door_writer: csv.DictWriter | None = None
    pending = bytearray()

    try:
        csv_file = csv_path.open("x", encoding="utf-8", newline="")
        writer = csv.DictWriter(csv_file, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()

        door_csv_file = door_csv_path.open("x", encoding="utf-8", newline="")
        door_writer = csv.DictWriter(
            door_csv_file,
            fieldnames=DOOR_EVENT_FIELDS,
        )
        door_writer.writeheader()

        # Configure control-line state before opening. Some USB-UART bridges can
        # reset an ESP board when DTR/RTS change. These settings are best-effort;
        # serial writes occur only during explicitly requested provisioning.
        serial_port = serial.Serial()
        serial_port.port = args.port
        serial_port.baudrate = firmware_info["baud_rate"]
        serial_port.timeout = 0.2
        serial_port.write_timeout = 0.2
        serial_port.exclusive = True
        serial_port.xonxoff = False
        serial_port.rtscts = False
        serial_port.dsrdtr = False
        serial_port.dtr = False
        serial_port.rts = False
        serial_port.open()

        termination_reason = "completed"

        def record_connection_event(status: str, reason_code: int | None = None) -> None:
            event: dict[str, Any] = {"status": status, "at": utc_now_iso()}
            if reason_code is not None:
                event["reason_code"] = reason_code
                if reason_code == 205:
                    event["description"] = "connection_fail"
            connection_events.append(event)

            if status == "credentials_sent":
                print("Wi-Fi status: credentials_sent; waiting for connection.")
            elif status == "got_ipv4":
                print("Wi-Fi status: got_ipv4.")
            elif status == "disconnected":
                description = ": connection_fail" if reason_code == 205 else ""
                print(
                    f"Wi-Fi status: disconnected (reason code {reason_code}"
                    f"{description})."
                )
            elif status == "connect_failed":
                print("Wi-Fi status: connect_failed.", file=sys.stderr)
            elif status == "no_csi_timeout":
                print("Wi-Fi status: no_csi_timeout.", file=sys.stderr)

        def perform_provisioning() -> None:
            nonlocal credentials_sent
            nonlocal connection_wait_seconds
            nonlocal connection_wait_started_monotonic

            if credentials_sent:
                return

            prompt_seen_at = time.monotonic()
            if connection_wait_started_monotonic is not None:
                connection_wait_seconds = max(
                    0.0, prompt_seen_at - connection_wait_started_monotonic
                )
            connection_wait_started_monotonic = None
            pending.clear()
            provision_over_serial(serial_port)
            # Credential entry time is outside both the connection wait and the
            # capture duration. Start a fresh CSI wait after transmission.
            credentials_sent = True
            connection_wait_seconds = None
            connection_wait_started_monotonic = time.monotonic()
            record_connection_event("credentials_sent")

        def count_ignored(raw_line: bytes) -> None:
            nonlocal ignored_rows
            reason = classify_ignored_line(raw_line)
            ignored_rows += 1
            ignored_line_counts[reason] += 1

        def count_parse_failure(reason: str | None) -> None:
            nonlocal parse_failed_rows
            safe_reason = (
                reason if reason in parse_error_counts else "unknown_parse_error"
            )
            parse_failed_rows += 1
            parse_error_counts[safe_reason] += 1

        if args.provision_now:
            # Give the USB-UART device and restarted firmware a short preparation
            # window before presenting the local credential prompts.
            time.sleep(1.0)
            perform_provisioning()
        else:
            connection_wait_started_monotonic = time.monotonic()

        while True:
            now_monotonic = time.monotonic()
            if capture_started_monotonic is None:
                if connection_wait_started_monotonic is not None:
                    connection_wait_seconds = max(
                        0.0, now_monotonic - connection_wait_started_monotonic
                    )
                    if connection_wait_seconds >= args.connection_timeout:
                        termination_reason = "no_csi_timeout"
                        record_connection_event("no_csi_timeout")
                        break
                    remaining_seconds = (
                        args.connection_timeout - connection_wait_seconds
                    )
                else:
                    remaining_seconds = 0.2
            elif capture_deadline is not None:
                remaining_seconds = capture_deadline - now_monotonic
                if remaining_seconds <= 0.0:
                    termination_reason = "duration_elapsed"
                    break
            else:
                remaining_seconds = 0.2

            # Avoid letting a blocking read materially overshoot either deadline.
            serial_port.timeout = max(0.001, min(0.2, remaining_seconds))
            observed_in_waiting = serial_port.in_waiting
            max_in_waiting = max(max_in_waiting, observed_in_waiting)
            chunk = serial_port.read(observed_in_waiting or 1)
            if not chunk:
                continue
            total_received_bytes += len(chunk)
            completed_line_count += chunk.count(b"\n")
            pending.extend(chunk)
            max_pending_buffer_bytes = max(max_pending_buffer_bytes, len(pending))

            while b"\n" in pending:
                raw_line, _, remainder = pending.partition(b"\n")
                pending = bytearray(remainder)
                raw_line = raw_line.rstrip(b"\r")
                lowered_line = raw_line.lower()

                if len(raw_line) > MAX_LINE_BYTES:
                    if raw_line.startswith(b"CSI_DATA,"):
                        count_parse_failure("truncated_or_oversized")
                    else:
                        count_ignored(raw_line)
                    continue
                if raw_line.startswith(b"DOOR_EVENT,"):
                    door_received_at = utc_now_iso()

                    try:
                        decoded_door_event = raw_line.decode(
                            "ascii", errors="strict"
                        )
                        parsed_door_event = parse_door_event_line(
                            decoded_door_event
                        )
                    except (UnicodeDecodeError, ValueError):
                        door_parse_failed_rows += 1
                    else:
                        assert door_writer is not None
                        door_writer.writerow(
                            {
                                "received_at": door_received_at,
                                "site_id": args.site_id,
                                "session_id": session_id,
                                "label": args.label,
                                **parsed_door_event,
                            }
                        )
                        door_event_rows += 1
                        print(
                            "Door event: "
                            f"{parsed_door_event['door_state']} "
                            f"(raw={parsed_door_event['door_raw']})"
                        )
                    continue

                if PROMPT_MARKER in lowered_line:
                    count_ignored(raw_line)
                    if not (args.provision_if_needed or args.provision_now):
                        pending.clear()
                        raise CredentialPromptDetected
                    if credentials_sent:
                        continue
                    perform_provisioning()
                    continue

                disconnected_match = WIFI_DISCONNECTED_PATTERN.search(lowered_line)
                if disconnected_match:
                    count_ignored(raw_line)
                    record_connection_event(
                        "disconnected", int(disconnected_match.group(1), 10)
                    )
                    continue
                if any(marker in lowered_line for marker in WIFI_FAILED_MARKERS):
                    count_ignored(raw_line)
                    record_connection_event("connect_failed")
                    raise WiFiConnectionFailed
                if GOT_IPV4_MARKER in lowered_line:
                    count_ignored(raw_line)
                    record_connection_event("got_ipv4")
                    continue

                line_received_monotonic = time.monotonic()
                line_received_at = utc_now_iso()
                outcome = process_serial_line(
                    raw_line,
                    writer,
                    site_id=args.site_id,
                    session_id=session_id,
                    label=args.label,
                    received_at=line_received_at,
                )
                if outcome.outcome == "valid":
                    valid_rows += 1
                    if outcome.csi_id is not None:
                        min_parseable_csi_id = (
                            outcome.csi_id
                            if min_parseable_csi_id is None
                            else min(min_parseable_csi_id, outcome.csi_id)
                        )
                        max_parseable_csi_id = (
                            outcome.csi_id
                            if max_parseable_csi_id is None
                            else max(max_parseable_csi_id, outcome.csi_id)
                        )
                    if capture_started_monotonic is None:
                        capture_started_monotonic = line_received_monotonic
                        capture_started_at = line_received_at
                        if connection_wait_started_monotonic is not None:
                            connection_wait_seconds = max(
                                0.0,
                                capture_started_monotonic
                                - connection_wait_started_monotonic,
                            )
                        if args.duration is not None:
                            capture_deadline = (
                                capture_started_monotonic + args.duration
                            )
                elif outcome.outcome == "ignored":
                    count_ignored(raw_line)
                else:
                    count_parse_failure(outcome.reason)

            if PROMPT_MARKER in pending.lower():
                count_ignored(bytes(pending))
                pending.clear()
                if not (args.provision_if_needed or args.provision_now):
                    raise CredentialPromptDetected
                if not credentials_sent:
                    perform_provisioning()
            if len(pending) > MAX_LINE_BYTES:
                if pending.startswith(b"CSI_DATA,"):
                    count_parse_failure("truncated_or_oversized")
                else:
                    count_ignored(bytes(pending))
                pending.clear()

        if termination_reason == "no_csi_timeout":
            exit_code = 2
        else:
            exit_code = 0
    except KeyboardInterrupt:
        termination_reason = "keyboard_interrupt"
        exit_code = 130
    except CredentialPromptDetected:
        termination_reason = "credential_prompt_detected"
        exit_code = 2
        print(
            "Wi-Fi credential prompt detected. Collection stopped without sending input. "
            "Handle provisioning yourself in a local terminal, then rerun the collector.",
            file=sys.stderr,
        )
    except ProvisioningError as exc:
        termination_reason = "provisioning_stopped"
        exit_code = 2
        print(str(exc), file=sys.stderr)
    except WiFiConnectionFailed:
        termination_reason = "connect_failed"
        exit_code = 2
    except (serial.SerialException, OSError) as exc:
        termination_reason = "serial_or_file_error"
        exit_code = 1
        print(f"Collection stopped: {type(exc).__name__}.", file=sys.stderr)
    finally:
        if pending:
            if pending.startswith(b"CSI_DATA,"):
                parse_failed_rows += 1
                parse_error_counts["truncated_or_oversized"] += 1
            else:
                ignored_rows += 1
                ignored_line_counts[classify_ignored_line(bytes(pending))] += 1
            pending.clear()
        ended_at = utc_now_iso()
        ended_monotonic = time.monotonic()
        if capture_started_monotonic is not None:
            capture_ended_at = ended_at
        if connection_wait_seconds is None:
            if connection_wait_started_monotonic is not None:
                connection_wait_seconds = max(
                    0.0, ended_monotonic - connection_wait_started_monotonic
                )
            else:
                connection_wait_seconds = 0.0
        if serial_port is not None and serial_port.is_open:
            serial_port.close()
        if csv_file is not None:
            csv_file.flush()
            os.fsync(csv_file.fileno())
            csv_file.close()
             
        if door_csv_file is not None:
            door_csv_file.flush()
            os.fsync(door_csv_file.fileno())
            door_csv_file.close()

        metadata = {
            "site_id": args.site_id,
            "session_id": session_id,
            "label": args.label,
            "door_events_csv": str(door_csv_path),
            "door_event_rows": door_event_rows,
            "door_parse_failed_rows": door_parse_failed_rows,
            "door_raw_mapping": {
                "0": "CLOSED",
                "1": "OPEN",
            },
            "started_at": started_at,
            "ended_at": ended_at,
            "capture_started_at": capture_started_at,
            "capture_ended_at": capture_ended_at,
            "connection_wait_seconds": round(connection_wait_seconds, 6),
            "connection_events": connection_events,
            "diagnostics": {
                "parse_error_counts": parse_error_counts,
                "ignored_line_counts": ignored_line_counts,
                "serial_stats": {
                    "total_received_bytes": total_received_bytes,
                    "completed_line_count": completed_line_count,
                    "max_in_waiting": max_in_waiting,
                    "max_pending_buffer_bytes": max_pending_buffer_bytes,
                    "min_parseable_csi_id": min_parseable_csi_id,
                    "max_parseable_csi_id": max_parseable_csi_id,
                },
            },
            "serial_port": args.port,
            "baud_rate": firmware_info["baud_rate"],
            "valid_rows": valid_rows,
            "ignored_or_parse_failed_rows": ignored_rows + parse_failed_rows,
            "ignored_rows": ignored_rows,
            "parse_failed_rows": parse_failed_rows,
            "firmware_git_commit": firmware_info["firmware_git_commit"],
            "esp_idf_version": firmware_info["esp_idf_version"],
            "target_chip": firmware_info["target_chip"],
            "termination_reason": termination_reason,
        }
        write_metadata(metadata_path, metadata)

    print(f"CSV: {csv_path}")
    print(f"Metadata: {metadata_path}")
    print(f"Door CSV: {door_csv_path}")
    print(
        f"Door events: {door_event_rows}; "
        f"door parse failures: {door_parse_failed_rows}"
    )
    print(
        f"Valid rows: {valid_rows}; ignored/parse-failed rows: "
        f"{ignored_rows + parse_failed_rows}"
    )
    print(
        "Parse errors: "
        + ", ".join(f"{reason}={count}" for reason, count in parse_error_counts.items())
    )
    print(
        "Ignored lines: "
        + ", ".join(
            f"{reason}={count}" for reason, count in ignored_line_counts.items()
        )
    )
    print(
        "Serial stats: "
        f"total_received_bytes={total_received_bytes}, "
        f"completed_line_count={completed_line_count}, "
        f"max_in_waiting={max_in_waiting}, "
        f"max_pending_buffer_bytes={max_pending_buffer_bytes}, "
        f"min_parseable_csi_id={min_parseable_csi_id}, "
        f"max_parseable_csi_id={max_parseable_csi_id}"
    )
    return exit_code


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect validated ESP32-S3 ESP-CSI rows from a serial port."
    )
    parser.add_argument(
        "--site-id",
        required=True,
        type=validate_site_id,
        help="anonymous site identifier used in records and the output path",
    )
    parser.add_argument("--label", required=True, help="activity/class label")
    parser.add_argument(
        "--port",
        default=DEFAULT_PORT,
        help=f"serial device (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--duration",
        type=positive_duration,
        default=None,
        help="collection time in seconds; omit for unlimited collection",
    )
    parser.add_argument(
        "--provision-if-needed",
        action="store_true",
        help="interactively provision only if the firmware requests credentials",
    )
    parser.add_argument(
        "--provision-now",
        action="store_true",
        help="provision immediately after opening the serial port without waiting for a prompt",
    )
    parser.add_argument(
        "--connection-timeout",
        type=positive_duration,
        default=60.0,
        help="seconds to wait for the first valid CSI row (default: 60)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_argument_parser().parse_args(argv)
    try:
        firmware_info = read_firmware_info()
    except RuntimeError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    return collect(args, firmware_info)


if __name__ == "__main__":
    raise SystemExit(main())
