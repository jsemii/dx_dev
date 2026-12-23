import csv
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "back" / "src"))

import collect_csi  # noqa: E402


VALID_LINE = (
    'CSI_DATA,7,aa:bb:cc:dd:ee:ff,-31,11,1,7,1,0,1,0,1,0,0,-93,'
    '0,13,2,2810526,0,67,1,4,0,"[1,-2,3,-4]"'
)


class ParseCSILineTests(unittest.TestCase):
    def test_parses_esp32s3_schema_and_validates_array(self):
        row = collect_csi.parse_csi_line(VALID_LINE)

        self.assertEqual(row["type"], "CSI_DATA")
        self.assertEqual(row["id"], 7)
        self.assertEqual(row["local_timestamp"], 2810526)
        self.assertEqual(row["len"], 4)
        self.assertEqual(json.loads(row["data"]), [1, -2, 3, -4])

    def test_real_readme_sample_matches_parser(self):
        readme = (
            PROJECT_ROOT
            / "firmware"
            / "esp-csi"
            / "examples"
            / "get-started"
            / "csi_recv_router"
            / "README.md"
        ).read_text(encoding="utf-8")
        sample = next(line for line in readme.splitlines() if line.startswith("CSI_DATA,"))

        row = collect_csi.parse_csi_line(sample)

        self.assertEqual(row["len"], len(json.loads(row["data"])))
        self.assertEqual(row["mac"], "aa:bb:cc:dd:ee:ff")

    def test_rejects_boot_log(self):
        with self.assertRaises(collect_csi.CSIParseError):
            collect_csi.parse_csi_line("I (123) boot: ESP-IDF startup")

    def test_rejects_wrong_field_count(self):
        with self.assertRaises(collect_csi.CSIParseError):
            collect_csi.parse_csi_line("CSI_DATA,1,2")

    def test_rejects_non_integer_csi_value(self):
        bad = VALID_LINE.replace("[1,-2,3,-4]", "[1,-2,3.5,-4]")
        with self.assertRaises(collect_csi.CSIParseError):
            collect_csi.parse_csi_line(bad)

    def test_rejects_csi_length_mismatch(self):
        bad = VALID_LINE.replace(',1,4,0,"[', ',1,3,0,"[')
        with self.assertRaises(collect_csi.CSIParseError):
            collect_csi.parse_csi_line(bad)

    def test_csv_writer_keeps_json_array_in_one_cell(self):
        row = collect_csi.parse_csi_line(VALID_LINE)
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=collect_csi.CSI_FIELDS)
        writer.writeheader()
        writer.writerow(row)

        output.seek(0)
        saved = next(csv.DictReader(output))
        self.assertEqual(json.loads(saved["data"]), [1, -2, 3, -4])
        self.assertEqual(len(saved), len(collect_csi.CSI_FIELDS))

    def test_credential_prompt_is_detected_without_logging_content(self):
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=collect_csi.OUTPUT_FIELDS)
        with self.assertRaises(collect_csi.CredentialPromptDetected):
            collect_csi.process_serial_line(
                b"Please input ssid password:",
                writer,
                site_id="site-01",
                session_id="session-01",
                label="empty",
            )

    def test_parse_errors_have_safe_reason_codes(self):
        cases = (
            ('CSI_DATA,"unterminated', "invalid_csv"),
            ("CSI_DATA,1,2", "wrong_field_count"),
            (
                VALID_LINE.replace("aa:bb:cc:dd:ee:ff", "not-a-mac"),
                "invalid_mac",
            ),
            (VALID_LINE.replace("CSI_DATA,7,", "CSI_DATA,nope,"), "invalid_integer"),
            (
                VALID_LINE.replace("[1,-2,3,-4]", "[1,-2,false,-4]"),
                "invalid_csi_json",
            ),
            (
                VALID_LINE.replace(',1,4,0,"[', ',1,3,0,"['),
                "csi_length_mismatch",
            ),
        )

        for line, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                with self.assertRaises(collect_csi.CSIParseError) as raised:
                    collect_csi.parse_csi_line(line)
                self.assertEqual(raised.exception.reason, expected_reason)

    def test_non_ascii_and_unknown_parse_errors_are_classified(self):
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=collect_csi.OUTPUT_FIELDS)
        common = {
            "site_id": "site-01",
            "session_id": "session-01",
            "label": "empty",
        }

        non_ascii = collect_csi.process_serial_line(
            VALID_LINE.encode("ascii") + b"\xff", writer, **common
        )
        with mock.patch.object(
            collect_csi, "parse_csi_line", side_effect=RuntimeError("internal")
        ):
            unknown = collect_csi.process_serial_line(
                VALID_LINE.encode("ascii"), writer, **common
            )

        self.assertEqual(non_ascii.reason, "non_ascii")
        self.assertEqual(unknown.reason, "unknown_parse_error")

    def test_ignored_lines_have_safe_reason_codes(self):
        cases = (
            (b"", "empty"),
            (b"I (123) boot: startup", "normal_boot_or_status_log"),
            (b"noise-before-CSI_DATA,partial", "csi_fragment"),
            (b"unrecognized serial text", "other"),
        )
        for raw_line, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                self.assertEqual(
                    collect_csi.classify_ignored_line(raw_line), expected_reason
                )


class CollectionLifecycleTests(unittest.TestCase):
    @staticmethod
    def fake_serial_module(chunks):
        class FakeSerialException(Exception):
            pass

        class FakeSerial:
            last_instance = None

            def __init__(self):
                self.is_open = False
                self.chunks = list(chunks)
                self.writes = []
                self.reset_input_calls = 0
                self.operations = []
                FakeSerial.last_instance = self

            @property
            def in_waiting(self):
                if self.chunks and isinstance(self.chunks[0], bytes):
                    return len(self.chunks[0])
                return 0

            def open(self):
                self.is_open = True

            def read(self, _size):
                if not self.chunks:
                    raise KeyboardInterrupt
                item = self.chunks.pop(0)
                if isinstance(item, BaseException):
                    raise item
                if callable(item):
                    return item()
                return item

            def write(self, value):
                self.operations.append("write")
                self.writes.append(value)
                return len(value)

            def reset_input_buffer(self):
                self.operations.append("reset_input_buffer")
                self.reset_input_calls += 1

            def flush(self):
                pass

            def close(self):
                self.is_open = False

        module = types.SimpleNamespace(
            Serial=FakeSerial,
            SerialException=FakeSerialException,
        )
        return module, FakeSerial

    @staticmethod
    def args(
        *,
        provision_if_needed=False,
        provision_now=False,
        duration=None,
        connection_timeout=60.0,
    ):
        return types.SimpleNamespace(
            site_id="site-01",
            label="empty",
            port="/dev/fake-csi",
            duration=duration,
            provision_if_needed=provision_if_needed,
            provision_now=provision_now,
            connection_timeout=connection_timeout,
        )

    @staticmethod
    def firmware_info():
        return {
            "baud_rate": 460800,
            "target_chip": "esp32s3",
            "esp_idf_version": "5.4.4",
            "firmware_git_commit": "a" * 40,
        }

    def test_keyboard_interrupt_closes_csv_and_writes_metadata(self):
        fake_serial_module, fake_serial = self.fake_serial_module([])

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                redirect_stdout(io.StringIO()),
            ):
                exit_code = collect_csi.collect(self.args(), self.firmware_info())

            csv_path = next((root / "data" / "raw").rglob("session-01.csv"))
            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

            self.assertEqual(exit_code, 130)
            self.assertFalse(fake_serial.last_instance.is_open)
            self.assertEqual(csv_path.read_text(encoding="utf-8").count("\n"), 1)
            self.assertEqual(metadata["termination_reason"], "keyboard_interrupt")
            self.assertEqual(metadata["valid_rows"], 0)

    def test_prompt_without_option_stops_without_reading_or_writing_credentials(self):
        prompt = b"I (100) example_connect: Please input ssid password:\n"
        fake_serial_module, fake_serial = self.fake_serial_module([prompt])

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch("builtins.input", side_effect=AssertionError("input called")),
                mock.patch.object(
                    collect_csi.getpass,
                    "getpass",
                    side_effect=AssertionError("getpass called"),
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = collect_csi.collect(self.args(), self.firmware_info())

            metadata_text = (
                root / "data" / "metadata" / "session-01.json"
            ).read_text(encoding="utf-8")

            self.assertEqual(exit_code, 2)
            self.assertEqual(fake_serial.last_instance.writes, [])
            self.assertIn("stopped without sending input", stderr.getvalue())
            self.assertIn('"termination_reason": "credential_prompt_detected"', metadata_text)

    def test_option_sends_virtual_input_and_continues_collecting_without_leak(self):
        prompt = b"I (100) example_connect: Please input ssid password:\n"
        connected = b'I (200) example_connect: Got IPv4 event: Interface "sta"\n'
        csi = VALID_LINE.encode("ascii") + b"\n"
        fake_serial_module, fake_serial = self.fake_serial_module(
            [prompt, connected + csi]
        )
        ssid = "lab-24g"
        password = "test-" + "credential"

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stdout = io.StringIO()
            stderr = io.StringIO()
            tty_input = mock.Mock()
            tty_input.isatty.return_value = True
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch.object(sys, "stdin", tty_input),
                mock.patch("builtins.input", return_value=ssid),
                mock.patch.object(collect_csi.getpass, "getpass", return_value=password),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = collect_csi.collect(
                    self.args(provision_if_needed=True), self.firmware_info()
                )

            csv_path = next((root / "data" / "raw").rglob("session-01.csv"))
            metadata_path = root / "data" / "metadata" / "session-01.json"
            csv_text = csv_path.read_text(encoding="utf-8")
            metadata_text = metadata_path.read_text(encoding="utf-8")
            visible_output = stdout.getvalue() + stderr.getvalue()

            self.assertEqual(exit_code, 130)
            self.assertEqual(
                fake_serial.last_instance.writes,
                [(ssid + " " + password).encode("utf-8") + b"\r"],
            )
            self.assertIn("got_ipv4", visible_output)
            metadata = json.loads(metadata_text)
            self.assertEqual(metadata["valid_rows"], 1)
            self.assertEqual(
                [event["status"] for event in metadata["connection_events"]],
                ["credentials_sent", "got_ipv4"],
            )
            self.assertNotIn(ssid, visible_output)
            self.assertNotIn(ssid, csv_text)
            self.assertNotIn(ssid, metadata_text)
            self.assertNotIn(password, visible_output)
            self.assertNotIn(password, csv_text)
            self.assertNotIn(password, metadata_text)

    def test_whitespace_in_ssid_or_password_is_rejected_without_serial_write(self):
        class SinkSerial:
            def __init__(self):
                self.writes = []

            def write(self, value):
                self.writes.append(value)
                return len(value)

            def flush(self):
                pass

        tty_input = mock.Mock()
        tty_input.isatty.return_value = True
        for ssid, password in (
            ("lab network", "credential"),
            ("lab-24g", "two words"),
        ):
            with self.subTest(ssid_has_space=" " in ssid):
                serial_port = SinkSerial()
                with (
                    mock.patch.object(sys, "stdin", tty_input),
                    mock.patch("builtins.input", return_value=ssid),
                    mock.patch.object(
                        collect_csi.getpass, "getpass", return_value=password
                    ),
                ):
                    with self.assertRaises(collect_csi.ProvisioningError) as raised:
                        collect_csi.provision_over_serial(serial_port)

                self.assertEqual(serial_port.writes, [])
                self.assertIn("2.4 GHz", str(raised.exception))

    def test_non_tty_rejects_before_reading_credentials(self):
        serial_port = mock.Mock()
        non_tty_input = mock.Mock()
        non_tty_input.isatty.return_value = False

        with (
            mock.patch.object(sys, "stdin", non_tty_input),
            mock.patch("builtins.input", side_effect=AssertionError("input called")),
            mock.patch.object(
                collect_csi.getpass,
                "getpass",
                side_effect=AssertionError("getpass called"),
            ),
        ):
            with self.assertRaises(collect_csi.ProvisioningError) as raised:
                collect_csi.provision_over_serial(serial_port)

        serial_port.write.assert_not_called()
        self.assertIn("local TTY", str(raised.exception))

    def test_credential_entry_over_30_seconds_does_not_consume_capture_duration(self):
        class FakeClock:
            def __init__(self):
                self.value = 0.0

            def monotonic(self):
                return self.value

            def advance(self, seconds):
                self.value += seconds

        clock = FakeClock()

        def advance_and_return(seconds, result):
            def callback():
                clock.advance(seconds)
                return result

            return callback

        prompt = b"I (100) example_connect: Please input ssid password:\n"
        csi = VALID_LINE.encode("ascii") + b"\n"
        fake_serial_module, _ = self.fake_serial_module(
            [
                prompt,
                csi,
                advance_and_return(29.0, b""),
                advance_and_return(1.1, b""),
            ]
        )
        tty_input = mock.Mock()
        tty_input.isatty.return_value = True

        def delayed_ssid(_prompt):
            clock.advance(31.0)
            return "lab-24g"

        def delayed_password(_prompt):
            clock.advance(5.0)
            return "test-credential"

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch.object(sys, "stdin", tty_input),
                mock.patch("builtins.input", side_effect=delayed_ssid),
                mock.patch.object(
                    collect_csi.getpass, "getpass", side_effect=delayed_password
                ),
                mock.patch.object(collect_csi.time, "monotonic", clock.monotonic),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                exit_code = collect_csi.collect(
                    self.args(provision_if_needed=True, duration=30.0),
                    self.firmware_info(),
                )

            csv_path = next((root / "data" / "raw").rglob("session-01.csv"))
            metadata_path = root / "data" / "metadata" / "session-01.json"
            with csv_path.open(encoding="utf-8", newline="") as csv_file:
                saved_row = next(csv.DictReader(csv_file))
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

            self.assertEqual(exit_code, 0)
            self.assertGreaterEqual(clock.value, 66.0)
            self.assertEqual(metadata["termination_reason"], "duration_elapsed")
            self.assertEqual(metadata["valid_rows"], 1)
            self.assertEqual(metadata["capture_started_at"], saved_row["received_at"])
            self.assertIsNotNone(metadata["capture_ended_at"])
            self.assertEqual(metadata["connection_wait_seconds"], 0.0)

    def test_no_csi_uses_connection_timeout_reason_and_null_capture_times(self):
        class FakeClock:
            def __init__(self):
                self.value = 0.0

            def monotonic(self):
                return self.value

            def wait_past_deadline(self):
                self.value = 60.1
                return b""

        clock = FakeClock()
        fake_serial_module, _ = self.fake_serial_module([clock.wait_past_deadline])

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch.object(collect_csi.time, "monotonic", clock.monotonic),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                exit_code = collect_csi.collect(
                    self.args(duration=30.0, connection_timeout=60.0),
                    self.firmware_info(),
                )

            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

            self.assertEqual(exit_code, 2)
            self.assertEqual(metadata["termination_reason"], "no_csi_timeout")
            self.assertEqual(metadata["valid_rows"], 0)
            self.assertIsNone(metadata["capture_started_at"])
            self.assertIsNone(metadata["capture_ended_at"])
            self.assertGreaterEqual(metadata["connection_wait_seconds"], 60.0)
            self.assertEqual(
                metadata["connection_events"][-1]["status"], "no_csi_timeout"
            )

    def test_provision_now_prompts_without_firmware_prompt_and_sends_once(self):
        csi = VALID_LINE.encode("ascii") + b"\n"
        fake_serial_module, fake_serial = self.fake_serial_module([csi])
        tty_input = mock.Mock()
        tty_input.isatty.return_value = True
        ssid = "lab-24g"
        password = "test-credential"

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch.object(sys, "stdin", tty_input),
                mock.patch("builtins.input", return_value=ssid) as input_mock,
                mock.patch.object(
                    collect_csi.getpass, "getpass", return_value=password
                ) as getpass_mock,
                mock.patch.object(collect_csi.time, "sleep") as sleep_mock,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = collect_csi.collect(
                    self.args(provision_now=True), self.firmware_info()
                )

            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata_text = metadata_path.read_text(encoding="utf-8")
            visible_output = stdout.getvalue() + stderr.getvalue()
            serial_instance = fake_serial.last_instance
            expected_payload = (ssid + " " + password).encode("utf-8") + b"\r"

            self.assertEqual(exit_code, 130)
            sleep_mock.assert_called_once_with(1.0)
            input_mock.assert_called_once_with("SSID: ")
            getpass_mock.assert_called_once_with("Password: ")
            self.assertEqual(serial_instance.writes, [expected_payload])
            self.assertTrue(serial_instance.writes[0].endswith(b"\r"))
            self.assertFalse(serial_instance.writes[0].endswith(b"\r\n"))
            self.assertEqual(
                serial_instance.operations, ["reset_input_buffer", "write"]
            )
            self.assertEqual(
                json.loads(metadata_text)["connection_events"][0]["status"],
                "credentials_sent",
            )
            self.assertNotIn(ssid, visible_output + metadata_text)
            self.assertNotIn(password, visible_output + metadata_text)

    def test_connection_statuses_and_disconnect_reason_are_recorded(self):
        status_lines = (
            b'I (200) example_connect: Got IPv4 event: Interface "sta"\n'
            b"I (300) example_connect: Wi-Fi disconnected 205, trying to reconnect...\n"
            b"I (400) example_connect: WiFi Connect failed 6 times, stop reconnect.\n"
        )
        fake_serial_module, _ = self.fake_serial_module([status_lines])

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = collect_csi.collect(self.args(), self.firmware_info())

            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            visible_output = stdout.getvalue() + stderr.getvalue()

            self.assertEqual(exit_code, 2)
            self.assertEqual(metadata["termination_reason"], "connect_failed")
            self.assertEqual(
                [event["status"] for event in metadata["connection_events"]],
                ["got_ipv4", "disconnected", "connect_failed"],
            )
            self.assertEqual(metadata["connection_events"][1]["reason_code"], 205)
            self.assertEqual(
                metadata["connection_events"][1]["description"], "connection_fail"
            )
            self.assertIn("got_ipv4", visible_output)
            self.assertIn(
                "disconnected (reason code 205: connection_fail)", visible_output
            )
            self.assertIn("connect_failed", visible_output)

    def test_provision_now_does_not_resend_for_a_stale_prompt(self):
        stale_prompt = b"I (100) example_connect: Please input ssid password:\n"
        csi = VALID_LINE.encode("ascii") + b"\n"
        fake_serial_module, fake_serial = self.fake_serial_module(
            [stale_prompt + csi]
        )
        tty_input = mock.Mock()
        tty_input.isatty.return_value = True

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                mock.patch.object(sys, "stdin", tty_input),
                mock.patch("builtins.input", return_value="lab-24g") as input_mock,
                mock.patch.object(
                    collect_csi.getpass,
                    "getpass",
                    return_value="test-credential",
                ) as getpass_mock,
                mock.patch.object(collect_csi.time, "sleep"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                exit_code = collect_csi.collect(
                    self.args(provision_now=True), self.firmware_info()
                )

            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

            self.assertEqual(exit_code, 130)
            input_mock.assert_called_once_with("SSID: ")
            getpass_mock.assert_called_once_with("Password: ")
            self.assertEqual(len(fake_serial.last_instance.writes), 1)
            self.assertEqual(metadata["valid_rows"], 1)
            self.assertEqual(
                [event["status"] for event in metadata["connection_events"]],
                ["credentials_sent"],
            )

    def test_diagnostics_count_reasons_and_serial_statistics_without_raw_lines(self):
        second_valid_line = VALID_LINE.replace("CSI_DATA,7,", "CSI_DATA,9,")
        complete_data = b"".join(
            (
                VALID_LINE.encode("ascii") + b"\n",
                second_valid_line.encode("ascii") + b"\n",
                b"CSI_DATA,1,2\n",
                b"CSI_DATA,broken-\xff\n",
                b"\n",
                b"I (123) boot: diagnostic-sentinel\n",
                b"noise-before-CSI_DATA,fragment-sentinel\n",
                b"other-sentinel\n",
            )
        )
        partial_data = b"CSI_DATA,partial-sentinel"
        received_data = complete_data + partial_data
        fake_serial_module, _ = self.fake_serial_module([received_data])

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                mock.patch.object(collect_csi, "PROJECT_ROOT", root),
                mock.patch.object(collect_csi, "make_session_id", return_value="session-01"),
                mock.patch.dict(sys.modules, {"serial": fake_serial_module}),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                exit_code = collect_csi.collect(self.args(), self.firmware_info())

            metadata_path = root / "data" / "metadata" / "session-01.json"
            metadata_text = metadata_path.read_text(encoding="utf-8")
            metadata = json.loads(metadata_text)
            diagnostics = metadata["diagnostics"]
            parse_counts = diagnostics["parse_error_counts"]
            ignored_counts = diagnostics["ignored_line_counts"]
            serial_stats = diagnostics["serial_stats"]
            visible_output = stdout.getvalue() + stderr.getvalue()

            self.assertEqual(exit_code, 130)
            self.assertEqual(parse_counts["wrong_field_count"], 1)
            self.assertEqual(parse_counts["non_ascii"], 1)
            self.assertEqual(parse_counts["truncated_or_oversized"], 1)
            self.assertEqual(ignored_counts["empty"], 1)
            self.assertEqual(ignored_counts["normal_boot_or_status_log"], 1)
            self.assertEqual(ignored_counts["csi_fragment"], 1)
            self.assertEqual(ignored_counts["other"], 1)
            self.assertEqual(serial_stats["total_received_bytes"], len(received_data))
            self.assertEqual(serial_stats["completed_line_count"], 8)
            self.assertEqual(serial_stats["max_in_waiting"], len(received_data))
            self.assertEqual(
                serial_stats["max_pending_buffer_bytes"], len(received_data)
            )
            self.assertEqual(serial_stats["min_parseable_csi_id"], 7)
            self.assertEqual(serial_stats["max_parseable_csi_id"], 9)
            for sentinel in (
                "diagnostic-sentinel",
                "fragment-sentinel",
                "other-sentinel",
                "partial-sentinel",
            ):
                self.assertNotIn(sentinel, metadata_text)
                self.assertNotIn(sentinel, visible_output)


if __name__ == "__main__":
    unittest.main()
