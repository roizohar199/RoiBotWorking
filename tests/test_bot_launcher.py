import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from bot_launcher import ROOT, bot_args


class LauncherTests(unittest.TestCase):
    def test_account_restart_uses_verified_reset(self):
        self.assertEqual(bot_args("restart"), [
            "run", "--indicator", "triangles", "--signal-mode", "live-panel",
            "--reset-position-lock"])
        self.assertEqual(bot_args("reset-position-lock"), ["reset-position-lock"])

    def test_test_is_bounded_and_run_does_not_reset_implicitly(self):
        self.assertEqual(bot_args("test")[-2:], ["--test-seconds", "30"])
        self.assertNotIn("--reset-position-lock", bot_args("run"))
        with self.assertRaises(ValueError):
            bot_args("unknown")

    def test_ib3c_observation_buttons_use_the_all_day_feed_in_test(self):
        for instrument in ("NQ", "MNQ"):
            args = bot_args(f"ib3c-{instrument.lower()}-test")
            self.assertEqual(args[0], "test")
            self.assertEqual(args[args.index("--selected-scalping") + 1], instrument)
            self.assertEqual(args[args.index("--scalping-strategy") + 1], "ib3c")
            self.assertEqual(args[args.index("--test-seconds") + 1], "30")
            self.assertIn("--ib3c-forward-all-day", args)

    def test_stop_pipe_unwinds_worker_and_releases_resources(self):
        # Use a harmless stand-in, never import or run the trading bot.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            shutil.copy(ROOT / "bot_launcher.py", path)
            (path / "nq_triangle_bot.py").write_text(
                "import time\ndef main():\n try:\n  print('READY', flush=True)\n"
                "  while True: time.sleep(.02)\n"
                " finally:\n  print('CLEANED', flush=True)\n",
                encoding="utf-8")
            process = subprocess.Popen(
                [sys.executable, "-u", str(path / "bot_launcher.py"), "--worker", "run"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                self.assertEqual(process.stdout.readline().strip(), "READY")
                output, _ = process.communicate("stop\n", timeout=10)
                self.assertIn("CLEANED", output)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()
