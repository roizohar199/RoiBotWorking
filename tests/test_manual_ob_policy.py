"""Manual OB policy must apply before account reads or trading actions."""
import unittest
from unittest.mock import patch

import nq_triangle_bot as bot


class ManualObPolicyTests(unittest.TestCase):
    def test_ob_run_refused_before_loading(self):
        with bot.indicator_profile("ob-circles"), patch.object(bot, "load") as load:
            with self.assertRaisesRegex(ValueError, "automatic entries are disabled"):
                bot.run()
            load.assert_not_called()

    def test_combined_run_loads_only_triangle_profile(self):
        seen = []

        def stop_at_load():
            seen.append(bot.INDICATOR)
            raise RuntimeError("stop before desktop access")

        with bot.indicator_profile("both"), patch.object(bot, "load", side_effect=stop_at_load):
            with self.assertRaisesRegex(RuntimeError, "stop before desktop access"):
                bot.run()
            self.assertEqual(bot.INDICATOR, "both")
        self.assertEqual(seen, ["triangles"])

    def test_ob_test_remains_available(self):
        with bot.indicator_profile("ob-circles"), patch.object(
            bot, "load", side_effect=RuntimeError("diagnostic load")
        ):
            with self.assertRaisesRegex(RuntimeError, "diagnostic load"):
                bot.run(dry=True)
