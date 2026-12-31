"""python test_real_desktop.py（不會啟動任何程式）"""
import sys
import unittest
import winreg
from unittest import mock

import real_desktop as r


class RealDesktop(unittest.TestCase):
    def leftovers(self):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r._KEY) as key:
            return winreg.QueryInfoKey(key)[1]

    def test_private_when_the_outside_cannot_see_it(self):
        for seen in (True, False):
            with mock.patch.object(r, "_read_from_outside", return_value=seen):
                self.assertEqual(r.registry_is_private(), not seen)
            self.assertEqual(self.leftovers(), 0)

    def test_unknown_counts_as_normal(self):
        with mock.patch.object(r, "_read_from_outside", side_effect=OSError):
            self.assertFalse(r.registry_is_private())
        self.assertEqual(self.leftovers(), 0)

    def test_relaunch(self):
        import app
        for private, launched, leaves in ((True, True, True), (True, False, False), (False, True, False)):
            with mock.patch.object(r, "registry_is_private", return_value=private), mock.patch.object(r, "launch", return_value=launched) as go, \
                    mock.patch.object(sys, "argv", ["app.py", "--minimized"]):
                if leaves:
                    self.assertRaises(SystemExit, app.leave_app_container, False)
                    self.assertEqual((go.call_args[0][1][1:], go.call_args[0][3]), (["--minimized", "--relaunched"], "runas"))
                else:
                    app.leave_app_container(False)


if __name__ == "__main__":
    unittest.main()
