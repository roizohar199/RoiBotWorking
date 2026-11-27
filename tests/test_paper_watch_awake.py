import unittest
from unittest.mock import call, patch

from paper_watch_awake import keep_paper_watch_awake


class PaperWatchAwakeTests(unittest.TestCase):
    @patch("paper_watch_awake.ctypes.WinDLL", create=True)
    def test_power_request_is_scoped_and_restores_on_interrupt(self, kernel32):
        set_state = kernel32.return_value.SetThreadExecutionState
        set_state.side_effect = [0x80000001, 0x80000003]

        with self.assertRaises(KeyboardInterrupt):
            with keep_paper_watch_awake():
                set_state.assert_called_once_with(0x80000003)
                raise KeyboardInterrupt

        self.assertEqual(set_state.call_args_list, [call(0x80000003), call(0x80000001)])

    @patch("paper_watch_awake.ctypes.WinDLL", create=True)
    def test_refused_request_does_not_enter_the_watch(self, kernel32):
        set_state = kernel32.return_value.SetThreadExecutionState
        set_state.return_value = 0

        with self.assertRaisesRegex(OSError, "Windows did not grant"):
            with keep_paper_watch_awake():
                self.fail("Windows did not accept the power request")

        set_state.assert_called_once_with(0x80000003)
