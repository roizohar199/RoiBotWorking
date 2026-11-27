import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import bot_launcher


PAPER_CONFIG = {
    "page": "https://www.tradingview.com/chart/LocalQ24L/",
    "layout": "Q24L Paper Fixture",
    "account": "Paper simulator fixture",
    "contract": "NQZ2026",
    "paper_clock_offset": "+02:00",
}


class Q24LLauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.config = self.directory / "q24l_paper_config.json"

    def write_config(self, value=PAPER_CONFIG):
        self.config.write_text(json.dumps(value), encoding="utf-8")

    def test_modes_route_to_explicit_paper_worker_and_exact_bound_account(self):
        self.write_config()
        expectations = {
            "q24l-run": ("execute", ["--continuous", "--native-gtd", "--close-at-source-cutoff"]),
            "q24l-test": ("observe", ["--seconds", "30"]),
            "q24l-recover": ("recover", []),
        }
        for action, (mode, extras) in expectations.items():
            with self.subTest(action=action):
                args = bot_launcher.q24l_args(action, config_path=self.config)
                self.assertEqual(args[:2], ["--q24l-paper", mode])
                options = args[2:]
                for key, value in PAPER_CONFIG.items():
                    option = "--" + key.replace("_", "-")
                    self.assertEqual(options.count(option), 1)
                    position = options.index(option)
                    self.assertEqual(options[position:position + 2], [option, value])
                    del options[position:position + 2]
                if action == "q24l-run":
                    self.assertCountEqual(options, extras)
                else:
                    self.assertEqual(options, extras)

    def test_missing_json_missing_fields_and_invalid_shapes_are_rejected(self):
        for action in ("q24l-run", "q24l-test", "q24l-recover"):
            with self.subTest(missing_file=action):
                with self.assertRaises((OSError, ValueError)):
                    bot_launcher.q24l_args(action, config_path=self.config)
        self.config.write_text("{not JSON", encoding="utf-8")
        with self.assertRaises(ValueError):
            bot_launcher.q24l_args("q24l-run", config_path=self.config)
        for missing in PAPER_CONFIG:
            with self.subTest(missing_key=missing):
                self.write_config({k: v for k, v in PAPER_CONFIG.items() if k != missing})
                with self.assertRaises(ValueError):
                    bot_launcher.q24l_args("q24l-run", config_path=self.config)
        invalid = [
            [],
            {**PAPER_CONFIG, "account": "  "},
            {**PAPER_CONFIG, "layout": 5},
            {**PAPER_CONFIG, "broker": "unexpected"},
        ]
        for config in invalid:
            with self.subTest(invalid_config=config):
                self.write_config(config)
                with self.assertRaises(ValueError):
                    bot_launcher.q24l_args("q24l-run", config_path=self.config)
        self.write_config()
        with self.assertRaises(ValueError):
            bot_launcher.q24l_args("q24l-unknown", config_path=self.config)

    def test_private_worker_requires_q24l_opt_in_and_propagates_worker_status(self):
        self.write_config()
        launcher = self.directory / "bot_launcher.py"
        shutil.copyfile(bot_launcher.ROOT / "bot_launcher.py", launcher)
        for script, status in (("q24l_paper.py", 7), ("nq_triangle_bot.py", 0)):
            (self.directory / script).write_text(
                "import json\n"
                "from pathlib import Path\n"
                "import sys\n"
                "def main(argv=None):\n"
                "    print(json.dumps({'script': Path(__file__).name, "
                "'args': sys.argv[1:] if argv is None else argv}), flush=True)\n"
                f"    return {status}\n",
                encoding="utf-8",
            )
        paper = bot_launcher.q24l_args("q24l-test", config_path=self.config)
        triangle = bot_launcher.bot_args("run")
        for args, expected in (
            (paper, ("q24l_paper.py", paper[1:], 7)),
            (triangle, ("nq_triangle_bot.py", triangle, 0)),
        ):
            script, forwarded, status = expected
            with self.subTest(script=script):
                process = subprocess.Popen(
                    [sys.executable, "-u", str(launcher), "--worker", *args],
                    cwd=self.directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                try:
                    # The real launcher keeps the stop pipe open until the worker exits.
                    process.wait(timeout=10)
                    output, _ = process.communicate()
                    self.assertEqual(process.returncode, status, output)
                    self.assertEqual(json.loads(output), {"script": script, "args": forwarded})
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.communicate()


if __name__ == "__main__":
    unittest.main()
