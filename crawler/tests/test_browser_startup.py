"""Session reuse, stale endpoint rejection and failure cleanup regressions."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import browser_session as module
from net import DownloadError


class BrowserStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT / '.runtime_tmp').mkdir(exist_ok=True)

    def test_rejects_port_reused_by_another_browser(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.runtime_tmp') as directory:
            profile = Path(directory)
            (profile / 'DevToolsActivePort').write_text('12345\n/devtools/browser/original\n')
            local = MagicMock()
            local.get.return_value.ok = True
            local.get.return_value.json.return_value = {
                'Browser': 'Chrome/154.0',
                'webSocketDebuggerUrl': 'ws://127.0.0.1:12345/devtools/browser/unrelated'}
            with patch.object(module.requests, 'Session') as session:
                session.return_value.__enter__.return_value = local
                self.assertIsNone(module.profile_debug_port(profile))
                local.get.return_value.json.return_value['webSocketDebuggerUrl'] = 'ws://127.0.0.1:12345/devtools/browser/original'
                self.assertEqual(module.profile_debug_port(profile), 12345)
                self.assertFalse(local.trust_env)
                # Chrome can briefly expose an empty file while publishing its port.
                (profile / 'DevToolsActivePort').write_text('')
                self.assertIsNone(module.profile_debug_port(profile))
                (profile / 'DevToolsActivePort').write_text('12345\n\n')
                self.assertIsNone(module.profile_debug_port(profile))

    def test_reuses_session_without_starting_another_chrome(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.runtime_tmp') as directory:
            with patch.object(module, 'profile_debug_port', return_value=12345), \
                 patch.object(module, 'launch_chrome') as launch, \
                 patch.object(module.webdriver, 'Chrome') as driver:
                browser = module.BrowserSession(profile=directory, keep_browser=True)
                self.assertEqual(browser.startup_mode, 'reused')
                launch.assert_not_called()
                options = driver.call_args.kwargs['options']
                self.assertEqual(options.debugger_address, '127.0.0.1:12345')
                self.assertFalse((Path(directory) / '.browser.start.lock').exists())
                browser.close()
                driver.return_value.service.stop.assert_called_once()

    def test_startup_error_is_actionable_and_releases_own_lock(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.runtime_tmp') as directory:
            root = Path(directory)
            profile = root / 'profile'
            with patch.object(module, 'ROOT', root), \
                 patch.object(module, 'profile_debug_port', return_value=12345), \
                 patch.object(module.webdriver, 'Chrome', side_effect=RuntimeError('driver version mismatch')):
                with self.assertRaisesRegex(DownloadError, 'driver version mismatch'):
                    module.BrowserSession(profile=profile)
            self.assertFalse((profile / '.browser.start.lock').exists())
            report = json.loads((root / 'verification/browser_startup_error.json').read_text(encoding='utf-8'))
            self.assertEqual(report['reason'], 'driver version mismatch')
            self.assertEqual(report['profile'], str(profile))

    def test_active_lock_is_preserved_on_failed_start(self):
        with tempfile.TemporaryDirectory(dir=ROOT / '.runtime_tmp') as directory:
            root = Path(directory)
            profile = root / 'profile'
            profile.mkdir()
            lock = profile / '.browser.start.lock'
            lock.write_text(str(os.getpid()))
            with patch.object(module, 'ROOT', root):
                with self.assertRaises(DownloadError):
                    module.BrowserSession(profile=profile)
            self.assertEqual(lock.read_text(), str(os.getpid()))


if __name__ == '__main__':
    unittest.main()
