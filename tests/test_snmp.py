"""Exercise the direct UPS-MIB backend with synthetic readings."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "usvwatch/usvwatch.py"
SPEC = importlib.util.spec_from_file_location("usvwatch_snmp_app", SOURCE)
app = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(app)


class SnmpTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (directory / "snmp.conf").touch()
        stack.enter_context(patch.dict("os.environ", {
            "UPS_SOURCE": "snmp", "SNMP_HOST": "ups.example.test",
            "SNMP_CONFIG_DIR": str(directory), "STATE_DIR": str(directory),
            "SMTP_HOST": "mail.example.test", "MAIL_FROM": "test@example.test",
            "MAIL_TO": "test@example.test", "USVWATCH_LANG": "en"
        }, clear=True))
        stack.enter_context(patch.object(app, "load_env_file"))
        self.run = stack.enter_context(patch.object(app.subprocess, "run"))
        self.nut = stack.enter_context(patch.object(app, "nut_select_ups", side_effect=AssertionError("Unexpected NUT request")))
        self.mail = stack.enter_context(patch.object(app, "send_mail"))

    def respond(self, source, status, minutes="18", charge="42"):
        lines = [f"{oid} = {value}" for oid, value in zip(app.SNMP_FIELDS, (source, status, minutes, charge))]
        self.run.return_value = subprocess.CompletedProcess([], 0, stdout="\n".join(lines), stderr="")

    def test_status_uses_only_read_commands_and_converts_minutes_to_seconds(self):
        self.respond("5", "3")
        with patch("sys.argv", ["usvwatch.py", "--print-status"]), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(app.main(), 0)
        self.assertEqual(json.loads(output.getvalue())["vars"], {
            "ups.status": "OB LB", "battery.runtime": "1080", "battery.charge": "42",
        })
        command = self.run.call_args.args[0]
        self.assertEqual(command[0], "snmpget")
        self.assertEqual(command[1:5], ["-v", "3", "-l", "authPriv"])
        self.assertNotIn("-A", command)
        self.assertNotIn("-X", command)
        self.nut.assert_not_called()
        self.mail.assert_not_called()

    def test_partial_readings_are_not_fabricated(self):
        self.respond("3", "No Such Object available on this agent at this OID", minutes="-1", charge="255")
        with patch.dict("os.environ", {"SNMP_VERSION": "2c"}):
            self.assertEqual(app.snmp_get_vars("127.0.0.1"), {"ups.status": "OL"})
        self.assertEqual(self.run.call_args.args[0][1:3], ["-v", "2c"])

    def test_unknown_output_source_keeps_status_unavailable(self):
        self.respond("1", "2")
        with self.assertRaisesRegex(RuntimeError, "missing or unknown"):
            app.snmp_get_vars("ups.example.test")

    def test_failure_does_not_expose_client_output(self):
        self.run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="SECRET")
        with patch("sys.argv", ["usvwatch.py", "--print-status"]), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(app.main(), 1)
        self.assertIn("SNMP GET failed", output.getvalue())
        self.assertNotIn("SECRET", output.getvalue())

    def test_no_instant_commands_in_snmp_mode(self):
        for arguments in (["--run-cmd", "beeper.mute"], ["--list-commands"]):
            with self.subTest(arguments=arguments), patch("sys.argv", ["usvwatch.py", *arguments]), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as result:
                    app.main()
            self.assertEqual(result.exception.code, 2)
        self.run.assert_not_called()
        self.mail.assert_not_called()
        self.nut.assert_not_called()

    def test_outage_only_clears_after_mains_return(self):
        with patch("sys.argv", ["usvwatch.py"]):
            for source in ("5", "2", "4", "3"):
                self.respond(source, "2", minutes="200", charge="100")
                self.assertEqual(app.main(), 0)
        self.assertEqual([call.kwargs["subject"] for call in self.mail.call_args_list], [
            app.I18N["en"]["on_battery_subject"], app.I18N["en"]["back_online_subject"],
        ])
