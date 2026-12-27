import io
import plistlib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from freshenmac.boot import RebootState
from freshenmac.softwareupdate import SoftwareUpdate
from freshenmac.util import RunCMD, parse_version


def make_cmd(stdout: str = "", stderr: str = "", errno: int = 0) -> RunCMD:
    """Creates a mock RunCMD result without executing a subprocess."""
    cmd = RunCMD.__new__(RunCMD)
    cmd.stdout = stdout
    cmd.stderr = stderr
    cmd.returncode = errno
    cmd.debug = False
    return cmd


class TestSoftwareUpdate(unittest.TestCase):
    """
    Unit tests for the SoftwareUpdate class in freshenmac.softwareupdate.

    Covers two-stage macOS updates (download staging then installation), Apple Silicon
    Volume Owner authentication handoffs via System Settings & AppleScript dialogs,
    and inspection of staged update plists in /Library/Updates.
    """

    def setUp(self):
        """Initializes a dry-run SoftwareUpdate instance with a clean RebootState."""
        self.reboot = RebootState()
        self._prefs_patcher = patch('freshenmac.plist.load_preferences', return_value={})
        self._prefs_patcher.start()
        self.addCleanup(self._prefs_patcher.stop)
        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd:
            mock_cmd.return_value = make_cmd(stdout='15.0\n')
            self.swu = SoftwareUpdate(dry_run=True, reboot=self.reboot)

    def test_arm64_stdinpass_flags(self):
        """Verifies Apple Silicon CLI invocation includes --stdinpass and --user credentials."""
        # Arrange: SoftwareUpdate configured for Apple Silicon with credentials
        swu = SoftwareUpdate(
            arm_installed=True,
            console_user='testuser',
            user_password='secretpassword',
        )

        # Act & Assert: install_label should inject password via stdin and pass user flag
        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd:
            swu.install_label('macOS Sequoia 15.8.1-24H32', force_restart_now=True)
            mock_cmd.assert_called_once_with(
                [
                    'softwareupdate', '--install', 'macOS Sequoia 15.8.1-24H32', '--restart', '--stdinpass',
                    '--user', 'testuser',
                ],
                to_input='secretpassword\n',
                need_root=True,
                cancelable=True,
                debug=0,
                debug_limit=0,
                taskpolicy=None,
                timeout=1800,
            )

    def test_calculate_timeout_caps_rate_at_max_mbps(self):
        """Verifies calculate_timeout caps assumed throughput at Download Speed Max Mbps (200 Mbps / 25 MB/s)."""
        fixture_path = Path(__file__).resolve().parent / 'fixtures/softwareupdate/__list/20261103-0742/stdout.txt'
        content = fixture_path.read_text(encoding='utf-8')
        swu = SoftwareUpdate(download_speed_mbps=1000.0)
        swu.softwareupdate_list = make_cmd(stdout=content)
        # 1041.740234375 MB capped at 25.0 MB/s with 25% buffer: 52.087s + 1800s = 1852s
        self.assertEqual(swu.calculate_timeout('macOS Sequoia 15.8.2-24H232'), 1852)

    def test_calculate_timeout_dynamic(self):
        """Verifies calculate_timeout scales timeout based on size, buffer, and speed."""
        fixture_path = Path(__file__).resolve().parent / 'fixtures/softwareupdate/__list/20261103-0742/stdout.txt'
        content = fixture_path.read_text(encoding='utf-8')
        swu = SoftwareUpdate(download_speed_mbps=100.0)
        swu.softwareupdate_list = make_cmd(stdout=content)
        # Size: 1066742KiB = 1041.740234375 MB
        # Rate: 100.0 / 8.0 = 12.5 MB/s
        # Time: (1041.740234375 / 12.5) * 1.25 = 104.1740234375 s
        # macOS Total: 1800 (OS Base Overhead) + 104 = 1904 s
        self.assertEqual(swu.calculate_timeout('macOS Sequoia 15.8.2-24H232'), 1904)

    def test_calculate_timeout_fallback_to_defaults(self):
        """Verifies calculate_timeout falls back to default preferences when download_speed_mbps is 0."""
        fixture_path = Path(__file__).resolve().parent / 'fixtures/softwareupdate/__list/20261103-0742/stdout.txt'
        content = fixture_path.read_text(encoding='utf-8')
        swu = SoftwareUpdate(download_speed_mbps=0.0)
        swu.softwareupdate_list = make_cmd(stdout=content)
        with patch('freshenmac.plist.load_preferences', return_value={}):
            # Default speed: 5.0 Mbps -> Rate: 0.625 MB/s
            # Time: (1041.740234375 / 0.625) * 1.25 = 2083.48046875 s
            # macOS Total: 1800 (OS Base Overhead) + 2083 = 3883 s
            self.assertEqual(swu.calculate_timeout('macOS Sequoia 15.8.2-24H232'), 3883)

    def test_calculate_timeout_macos_unknown_size_floors_at_os_overhead(self):
        """Verifies unknown-size macOS updates floor at max(self.timeout, OS Base Overhead)."""
        swu = SoftwareUpdate(download_speed_mbps=100.0, timeout=600)
        self.assertEqual(swu.calculate_timeout('macOS Sequoia 15.8.5-24H350'), 1800)

    def test_calculate_timeout_unknown_size_returns_default_timeout(self):
        """Verifies calculate_timeout returns default timeout when update size cannot be determined."""
        swu = SoftwareUpdate(download_speed_mbps=50.0, timeout=1800)
        self.assertEqual(swu.calculate_timeout('NonExistentUpdate'), 1800)

    def test_check_staged_reboot(self):
        """Verifies detection of staged macOS updates waiting for logout/reboot in /Library/Updates/index.plist."""
        # Arrange: mock index.plist with verified payload directory
        raw_bytes = plistlib.dumps({'InstallLater': ['001-12345']})
        with patch.object(
            Path, 'is_file', autospec=True, return_value=True,
        ), patch(
            'freshenmac.softwareupdate.open', side_effect=lambda *args, **kwargs: io.BytesIO(raw_bytes),
        ), patch.object(
            Path, 'is_dir', autospec=True, side_effect=lambda p: p == Path('/Library/Updates/001-12345'),
        ):
            res = self.swu.check_staged_reboot()

            # Assert: Returns count 1 without mutating self.reboot.required (pure query)
            self.assertEqual(res, 1)
            self.assertEqual(self.reboot.required, [])

    def test_check_staged_reboot_multiple_payloads(self):
        """Verifies check_staged_reboot returns exact count when multiple distinct payloads exist."""
        payload_pkg2 = Path('/Library/Updates/002-67890.pkg')
        raw_bytes = plistlib.dumps({
            'InstallLater': ['001-12345'],
            'ProductPaths': {'002-67890': str(payload_pkg2)},
        })
        with patch.object(
            Path, 'is_file', autospec=True, return_value=True,
        ), patch(
            'freshenmac.softwareupdate.open', side_effect=lambda *args, **kwargs: io.BytesIO(raw_bytes),
        ), patch.object(
            Path, 'exists', autospec=True, side_effect=lambda p: p == payload_pkg2,
        ), patch.object(
            Path, 'is_dir', autospec=True, side_effect=lambda p: p == Path('/Library/Updates/001-12345'),
        ):
            res = self.swu.check_staged_reboot()

            self.assertEqual(res, 2)
            self.assertEqual(self.reboot.required, [])

    def test_check_staged_reboot_orphaned_key_ignored(self):
        """Verifies orphaned product keys in InstallLater without payloads on disk return 0."""
        raw_bytes = plistlib.dumps({
            'InstallAtLogout': [],
            'InstallLater': ['142-23583'],
            'ProductPaths': {},
        })
        with patch.object(
            Path, 'is_file', autospec=True, return_value=True,
        ), patch(
            'freshenmac.softwareupdate.open', side_effect=lambda *args, **kwargs: io.BytesIO(raw_bytes),
        ), patch.object(
            Path, 'is_dir', autospec=True, return_value=False,
        ):
            res = self.swu.check_staged_reboot()

            self.assertEqual(res, 0)
            self.assertEqual(self.reboot.required, [])

    def test_downloaded_ver_pattern(self):
        """Verifies PATTERN['Downloaded Ver'] matches Monterey through Tahoe across output formats."""
        from freshenmac.softwareupdate import PATTERN

        pattern = PATTERN['Downloaded Ver']
        # Monterey, Ventura, Sonoma, Sequoia, Tahoe
        self.assertEqual(pattern.search('Downloaded: macOS Sequoia 15.8.1').group('ver'), '15.8.1')
        self.assertEqual(pattern.search('Downloaded: 15.8.1').group('ver'), '15.8.1')
        self.assertEqual(pattern.search('Downloaded macOS Monterey 12.7.4').group('ver'), '12.7.4')
        self.assertEqual(pattern.search('Downloading macOS Big Sur 11.7.10').group('ver'), '11.7.10')
        self.assertEqual(pattern.search('Downloading macOS 15.8.2').group('ver'), '15.8.2')
        self.assertEqual(pattern.search('Downloading macOS Sonoma 14.7.1').group('ver'), '14.7.1')
        self.assertEqual(pattern.search('Downloading macOS Sequoia 15.8.2').group('ver'), '15.8.2')
        self.assertEqual(pattern.search('Downloading macOS Tahoe 16.0').group('ver'), '16.0')
        self.assertEqual(pattern.search('Downloaded: macOS Sequoia 15.8.2 (24H232)').group('ver'), '15.8.2')

        # Must not match progress percentages or single integer non-versions
        self.assertIsNone(pattern.search('Downloaded: 16'))
        self.assertIsNone(pattern.search('Downloading: 100.00%'))
        self.assertIsNone(pattern.search('Downloading: 0.10%'))
        self.assertIsNone(pattern.search('Downloading: 100%'))

    def test_full_installer_fallback_detects_newer_same_major(self):
        """Verifies empty --list with uptime > 1 day falls back to --list-full-installers and requests reboot."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.6')
        self.swu.uptime_days = 2.0
        full_output = (
            "Finding available software\n"
            "Software Update found the following full installers:\n"
            "* Title: macOS 27 Golden Gate, Version: 27.3.1, Size: 17587505KiB, Build: 26C91, Deferred: NO\n"
            "* Title: macOS Tahoe, Version: 26.8.0, Size: 17958692KiB, Build: 25G999, Deferred: YES\n"
            "* Title: macOS Tahoe, Version: 26.7.5, Size: 17958692KiB, Build: 25G450, Deferred: NO\n"
            "* Title: macOS Tahoe, Version: 26.7.4, Size: 17960155KiB, Build: 25G429, Deferred: NO\n"
            "* Title: macOS Tahoe, Version: 26.6.2, Size: 17953734KiB, Build: 25G83, Deferred: NO\n"
            "* Title: macOS Sequoia, Version: 15.8.5, Size: 15286452KiB, Build: 24H350, Deferred: NO\n"
        )

        def fake_runcmd(cmd, *args, **kwargs):
            if '--list' in cmd:
                return make_cmd(stdout='No new software available.\n')
            if '--list-full-installers' in cmd:
                return make_cmd(stdout=full_output)
            return make_cmd(stdout='')

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            self.swu, 'check_staged_reboot', return_value=0,
        ), patch.object(
            self.swu.log, 'print_store',
        ) as mock_log:
            self.assertFalse(self.swu.update())

        self.assertEqual(self.swu.summary['available'], ['macOS Tahoe 26.7.5'])
        self.assertEqual(self.swu.summary['downloaded'], [])
        self.assertEqual(self.reboot.required, ['macOS update: 26.6 ─▷ 26.7.5'])
        self.assertTrue(self.swu.needs_rerun_after_reboot)
        self.assertTrue(
            any("macOS Tahoe 26.7.5" in c.args[0] and "full installers" in c.args[0] for c in mock_log.call_args_list),
        )

    def test_full_installer_fallback_ignores_same_or_older_and_major_only(self):
        """Verifies full-installer fallback ignores current/older versions and major-only upgrades."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.7.5')
        self.swu.uptime_days = 5.0
        full_output = (
            "* Title: macOS 27 Golden Gate, Version: 27.3.1, Size: 17587505KiB, Build: 26C91, Deferred: NO\n"
            "* Title: macOS Tahoe, Version: 26.7.5, Size: 17958692KiB, Build: 25G450, Deferred: NO\n"
        )

        def fake_runcmd(cmd, *args, **kwargs):
            if '--list' in cmd:
                return make_cmd(stdout='No new software available.\n')
            if '--list-full-installers' in cmd:
                return make_cmd(stdout=full_output)
            return make_cmd(stdout='')

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            self.swu, 'check_staged_reboot', return_value=0,
        ):
            self.assertFalse(self.swu.update())

        self.assertEqual(self.reboot.required, [])
        self.assertEqual(self.swu.summary['available'], [])
        self.assertFalse(self.swu.needs_rerun_after_reboot)

    def test_full_installer_fallback_skipped_when_uptime_under_one_day(self):
        """Verifies full-installer fallback does not run when uptime is <= 1 day."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.6')
        self.swu.uptime_days = 0.5
        executed_cmds: list[list[str]] = []

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            return make_cmd(stdout='No new software available.\n')

        with patch('freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd):
            self.assertFalse(self.swu.update())

        self.assertEqual(executed_cmds, [['softwareupdate', '--list']])
        self.assertEqual(self.reboot.required, [])
        self.assertFalse(self.swu.needs_rerun_after_reboot)

    def test_get_update_size_mb_from_fixture(self):
        """Verifies get_update_size_mb extracts size in MB from softwareupdate --list output."""
        fixture_path = Path(__file__).resolve().parent / 'fixtures/softwareupdate/__list/20261103-0742/stdout.txt'
        content = fixture_path.read_text(encoding='utf-8')
        swu = SoftwareUpdate()
        swu.softwareupdate_list = make_cmd(stdout=content)
        size_mb = swu.get_update_size_mb('macOS Sequoia 15.8.2-24H232')
        self.assertAlmostEqual(size_mb, 1066742 / 1024.0, places=3)
        self.assertEqual(swu.get_update_size_mb('Nonexistent Label'), 0.0)

    def test_get_update_size_mb_units(self):
        """Verifies get_update_size_mb converts KiB, MB, GB, and bytes correctly."""
        output = (
            "* Label: Package-MB\n"
            "\tTitle: Package MB, Version: 1.0, Size: 500MB, Recommended: YES\n"
            "* Label: Package-GB\n"
            "\tTitle: Package GB, Version: 2.0, Size: 1.5GB, Recommended: YES\n"
            "* Label: Package-KB\n"
            "\tTitle: Package KB, Version: 3.0, Size: 1024K, Recommended: YES\n"
            "* Label: Package-NoSize\n"
            "\tTitle: Package NoSize, Version: 4.0\n"
        )
        swu = SoftwareUpdate()
        swu.softwareupdate_list = make_cmd(stdout=output)
        self.assertEqual(swu.get_update_size_mb('Package-MB'), 500.0)
        self.assertEqual(swu.get_update_size_mb('Package-GB'), 1536.0)
        self.assertEqual(swu.get_update_size_mb('Package-KB'), 1.0)
        self.assertEqual(swu.get_update_size_mb('Package-NoSize'), 0.0)

    def test_get_update_version_per_label(self):
        """Verifies get_update_version resolves the exact version for each label instead of the first macOS title."""
        output = (
            "* Label: Safari27.3.1TahoeAuto-27.3.1\n"
            "\tTitle: Safari, Version: 27.3.1, Size: 180000KiB, Recommended: YES\n"
            "* Label: macOS Tahoe 26.7.5-25G450\n"
            "\tTitle: macOS Tahoe 26.7.5, Version: 26.7.5, Size: 1500000KiB, Recommended: YES, Action: restart\n"
            "* Label: macOS 27.3.1-26C91\n"
            "\tTitle: macOS 27.3.1, Version: 27.3.1, Size: 14000000KiB, Recommended: YES, Action: restart\n"
        )
        self.swu.softwareupdate_list = make_cmd(stdout=output)
        self.assertEqual(self.swu.get_update_version('macOS Tahoe 26.7.5-25G450'), parse_version('26.7.5'))
        self.assertEqual(self.swu.get_update_version('macOS 27.3.1-26C91'), parse_version('27.3.1'))
        self.assertEqual(self.swu.get_update_version('macOS Sequoia 15.8.5-24H350'), parse_version('15.8.5'))

    def test_init_defaults(self):
        """Verifies default values upon initialization."""
        self.assertTrue(self.swu.dry_run)
        self.assertEqual(self.swu.timeout, 1800)
        self.assertEqual(self.swu.download_speed_mbps, 0.0)
        self.assertFalse(self.swu.updates_performed)
        self.assertEqual(self.swu.summary, {'available': [], 'downloaded': []})
        self.assertEqual(self.swu.reboot.required, [])

    def test_notify_manual_dry_run(self):
        """Verifies notify_manual in dry-run mode skips opening settings and dialogs."""
        swu = SoftwareUpdate(dry_run=True)
        with patch(
            'freshenmac.softwareupdate.util.RunCMD'
        ) as mock_cmd, patch(
            'freshenmac.softwareupdate.util.RunAppleScript.dialog'
        ) as mock_dialog:
            swu.notify_manual('macOS 27.0.1-26A434')
            mock_cmd.assert_not_called()
            mock_dialog.assert_not_called()

    def test_notify_manual_opens_settings_and_dialog(self):
        """Verifies notify_manual opens System Settings pane and launches AppleScript alert dialog."""
        swu = SoftwareUpdate(dry_run=False)
        with patch(
            'freshenmac.softwareupdate.util.RunCMD'
        ) as mock_cmd, patch(
            'freshenmac.softwareupdate.util.RunAppleScript.dialog'
        ) as mock_dialog, patch(
            'builtins.print'
        ):
            swu.notify_manual('macOS 27.0.1-26A434')

            # 1. Opens the Software Update preference extension
            mock_cmd.assert_called_once_with(
                ['open', 'x-apple.systempreferences:com.apple.Software-Update-Settings.extension'],
                **swu.debug_vars,
            )

            # 2. Spawns persistent non-blocking alert dialog prompting Volume Owner authentication
            mock_dialog.assert_called_once()
            args, kwargs = mock_dialog.call_args
            self.assertIn('macOS 27.0.1-26A434', args[0])
            self.assertIn('Volume Owner authentication is required', args[0])
            self.assertTrue(kwargs.get('background'))

    def test_software_update_restart_required(self):
        """Verifies packages with 'Action: restart' increment reboot.required counter."""
        self.swu.dry_run = False
        executed_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            mock = MagicMock()
            mock.returncode = 0
            mock.stderr = ''
            if '--list' in cmd:
                mock.std_all = "* Label: Safari18.0-24H123\n\tTitle: Safari, Action: restart\n"
            elif '-d' in cmd:
                mock.std_all = "Downloaded Safari"
            elif '--install' in cmd:
                mock.std_all = "Installing... Action: restart"
            return mock

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd
        ), patch.object(
            self.swu, 'check_staged_reboot'
        ):
            self.swu.update()
            self.assertTrue(self.reboot.required)
            self.assertTrue(self.swu.updates_performed)
            self.assertIn('Safari18.0-24H123', self.swu.summary['downloaded'])

    def test_two_stage_macos_update_download_and_reboot(self):
        """Verifies Stage 1 download stages the update and marks reboot required without immediate installation."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('15.0')
        executed_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            mock = MagicMock()
            mock.returncode = 0
            mock.stderr = ''
            if '--list' in cmd:
                mock.std_all = "* Label: macOS Sequoia 15.8.1-24H32\n\tTitle: macOS Sequoia 15.8.1, Version: 15.8.1"
            elif '-d' in cmd:
                mock.std_all = "Downloaded: macOS Sequoia 15.8.1\nDone."
            else:
                mock.std_all = "Success"
            return mock

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd
        ), patch.object(
            self.swu, 'check_staged_reboot'
        ):
            self.swu.update()
            self.assertTrue(self.reboot.required)
            self.assertTrue(self.swu.updates_performed)
            self.assertIn('macOS Sequoia 15.8.1-24H32', self.swu.summary['downloaded'])
            self.assertEqual(str(self.swu.os_ver['Downloaded']), '15.8.1')

    def test_update_macos_download_failure_logged(self):
        """Verifies non-zero exit during macOS download logs error and marks update available."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('15.8.3')
        self.swu.softwareupdate_list = make_cmd(
            stdout="* Label: macOS Sequoia 15.8.5-24H350\n\tTitle: macOS Sequoia 15.8.5, Version: 15.8.5\n",
        )
        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd, patch.object(
            self.swu.log, 'print_store',
        ) as mock_log:
            mock_cmd.return_value = make_cmd(stdout='', stderr='Network error', errno=1)
            self.swu._update_macos('macOS Sequoia 15.8.5-24H350')

        self.assertFalse(self.swu.updates_performed)
        self.assertNotIn('Downloaded', self.swu.os_ver)
        self.assertEqual(self.swu.summary['downloaded'], [])
        self.assertEqual(self.swu.summary['available'], ['macOS Sequoia 15.8.5-24H350'])
        self.assertEqual(self.reboot.required, [])
        self.assertTrue(
            any('Failed to download' in call.args[0] and 'Network error' in call.args[0] for call in mock_log.call_args_list),
        )

    def test_update_macos_timeout_logged_and_not_marked_downloaded(self):
        """Verifies timed-out macOS download logs timeout and ignores partial 'Downloading' output."""
        from freshenmac.util import RETURNCODE

        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('15.8.3')
        self.swu.softwareupdate_list = make_cmd(
            stdout="* Label: macOS Sequoia 15.8.5-24H350\n\tTitle: macOS Sequoia 15.8.5, Version: 15.8.5\n",
        )
        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd, patch.object(
            self.swu.log, 'print_store',
        ) as mock_log:
            mock_cmd.return_value = make_cmd(
                stdout='Downloading macOS Sequoia 15.8.5\n',
                stderr='Command timed out after 1800s',
                errno=RETURNCODE['Timeout'],
            )
            self.swu._update_macos('macOS Sequoia 15.8.5-24H350')

        self.assertFalse(self.swu.updates_performed)
        self.assertNotIn('Downloaded', self.swu.os_ver)
        self.assertEqual(self.swu.summary['downloaded'], [])
        self.assertEqual(self.swu.summary['available'], ['macOS Sequoia 15.8.5-24H350'])
        self.assertEqual(self.reboot.required, [])
        self.assertTrue(any('Timed out downloading' in call.args[0] for call in mock_log.call_args_list))

    def test_update_macos_uses_calculated_timeout(self):
        """Verifies _update_macos passes calculated dynamic timeout to RunCMD."""
        swu = SoftwareUpdate(download_speed_mbps=100.0, dry_run=False)
        output = "* Label: macOS Sequoia 15.8.2-24H232\n\tTitle: macOS Sequoia 15.8.2, Version: 15.8.2, Size: 1066742KiB\n"
        swu.softwareupdate_list = make_cmd(stdout=output)

        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd:
            mock_cmd.return_value = make_cmd(stdout="Downloaded: macOS Sequoia 15.8.2\n")
            swu._update_macos('macOS Sequoia 15.8.2-24H232')
            mock_cmd.assert_called_once_with(
                ['softwareupdate', '-d', 'macOS Sequoia 15.8.2-24H232'],
                cancelable=True,
                debug=0,
                debug_limit=0,
                spinner=False,
                taskpolicy=None,
                timeout=1904,
            )

    def test_update_os_failed_to_authenticate_notifies(self):
        """Verifies authentication failure during download triggers manual user notification."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('27.0')

        def fake_runcmd(cmd, *args, **kwargs):
            mock = MagicMock()
            mock.returncode = 0
            if '--list' in cmd:
                mock.std_all = "* Label: macOS 27.0.1-26A434\n\tTitle: macOS 27.0.1"
            elif '-d' in cmd:
                mock.std_all = "Downloaded: macOS 27.0.1\nFailed to authenticate"
            return mock

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd
        ), patch.object(
            self.swu, 'notify_manual'
        ) as mock_notify, patch.object(
            self.swu, 'check_staged_reboot'
        ):
            self.swu.update()
            mock_notify.assert_called_once_with('macOS 27.0.1-26A434')
            self.assertIn('macOS 27.0.1-26A434', self.swu.summary['available'])

    def test_update_prefers_smallest_same_major_and_skips_major_os_upgrade(self):
        """Verifies major macOS upgrades are skipped for manual install while same-major point updates stage cleanly."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.6')
        executed_cmds: list[list[str]] = []

        list_output = (
            "* Label: Safari27.3.1TahoeAuto-27.3.1\n"
            "\tTitle: Safari, Version: 27.3.1, Action: restart\n"
            "* Label: macOS Tahoe 26.7.5-25G450\n"
            "\tTitle: macOS Tahoe 26.7.5, Version: 26.7.5, Size: 1500000KiB, Action: restart\n"
            "* Label: macOS 27.3.1-26C91\n"
            "\tTitle: macOS 27.3.1, Version: 27.3.1, Size: 14000000KiB, Action: restart\n"
        )

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            if '--list' in cmd:
                return make_cmd(stdout=list_output)
            if cmd == ['softwareupdate', '-d', 'macOS Tahoe 26.7.5-25G450']:
                return make_cmd(stdout='Downloaded: macOS Tahoe 26.7.5\n')
            return make_cmd(stdout='Done.')

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            self.swu.log, 'print_store',
        ) as mock_log:
            self.assertTrue(self.swu.update())

        # Downloaded 26.7.5 and Safari, never attempted to download major upgrade 27.3.1
        self.assertIn(['softwareupdate', '-d', 'macOS Tahoe 26.7.5-25G450'], executed_cmds)
        self.assertNotIn(['softwareupdate', '-d', 'macOS 27.3.1-26C91'], executed_cmds)
        self.assertEqual(self.swu.os_ver.get('Label'), 'macOS Tahoe 26.7.5-25G450')
        self.assertEqual(self.swu.os_ver.get('Downloaded'), parse_version('26.7.5'))
        self.assertEqual(
            self.swu.summary['downloaded'],
            ['Safari27.3.1TahoeAuto-27.3.1', 'macOS Tahoe 26.7.5-25G450'],
        )
        self.assertEqual(self.swu.summary['available'], ['macOS 27.3.1-26C91'])
        self.assertEqual(self.reboot.required, ['Apple Software Updates', 'macOS update: 26.6 ─▷ 26.7.5'])
        self.assertTrue(
            any("Major macOS upgrade 'macOS 27.3.1-26C91'" in c.args[0] for c in mock_log.call_args_list),
        )

    def test_update_skips_multiple_major_upgrades_when_no_same_major(self):
        """Verifies when multiple major macOS upgrades are offered with no same-major update, all are skipped."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('15.8.5')
        executed_cmds: list[list[str]] = []

        list_output = (
            "* Label: Safari18.0-24H123\n"
            "\tTitle: Safari, Version: 18.0, Action: restart\n"
            "* Label: macOS Tahoe 26.7.5-25G450\n"
            "\tTitle: macOS Tahoe 26.7.5, Version: 26.7.5, Action: restart\n"
            "* Label: macOS 27.3.1-26C91\n"
            "\tTitle: macOS 27.3.1, Version: 27.3.1, Action: restart\n"
        )

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            if '--list' in cmd:
                return make_cmd(stdout=list_output)
            return make_cmd(stdout='Done.')

        with patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            self.swu.log, 'print_store',
        ) as mock_log:
            self.assertTrue(self.swu.update())

        self.assertNotIn(['softwareupdate', '-d', 'macOS Tahoe 26.7.5-25G450'], executed_cmds)
        self.assertNotIn(['softwareupdate', '-d', 'macOS 27.3.1-26C91'], executed_cmds)
        self.assertEqual(self.swu.summary['downloaded'], ['Safari18.0-24H123'])
        self.assertEqual(
            self.swu.summary['available'],
            ['macOS Tahoe 26.7.5-25G450', 'macOS 27.3.1-26C91'],
        )
        self.assertTrue(
            any("Major macOS upgrade 'macOS Tahoe 26.7.5-25G450'" in c.args[0] for c in mock_log.call_args_list),
        )
        self.assertTrue(
            any("Major macOS upgrade 'macOS 27.3.1-26C91'" in c.args[0] for c in mock_log.call_args_list),
        )

    def test_update_skips_only_major_os_upgrade_without_reboot(self):
        """Verifies when only a major macOS upgrade is offered, no download or reboot is triggered."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.7.5')
        executed_cmds: list[list[str]] = []

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            if '--list' in cmd:
                return make_cmd(
                    stdout="* Label: macOS 27.3.1-26C91\n\tTitle: macOS 27.3.1, Version: 27.3.1, Action: restart\n",
                )
            return make_cmd(stdout='Unexpected')

        with patch('freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd):
            self.assertFalse(self.swu.update())

        self.assertEqual(executed_cmds, [['softwareupdate', '--list']])
        self.assertEqual(self.swu.summary['downloaded'], [])
        self.assertEqual(self.swu.summary['available'], ['macOS 27.3.1-26C91'])
        self.assertEqual(self.reboot.required, [])

    def test_update_stages_smallest_when_multiple_same_major_offered(self):
        """Verifies when two same-major macOS updates appear, the smallest stages first and larger is noted available."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.6')
        list_output = (
            "* Label: macOS Tahoe 26.7.5-25G450\n"
            "\tTitle: macOS Tahoe 26.7.5, Version: 26.7.5, Action: restart\n"
            "* Label: macOS Tahoe 26.6.1-25G100\n"
            "\tTitle: macOS Tahoe 26.6.1, Version: 26.6.1, Action: restart\n"
        )

        def fake_runcmd(cmd, *args, **kwargs):
            if '--list' in cmd:
                return make_cmd(stdout=list_output)
            return make_cmd(stdout='Downloaded: macOS Tahoe 26.6.1\n')

        with patch('freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd):
            self.assertTrue(self.swu.update())

        self.assertEqual(self.swu.os_ver.get('Label'), 'macOS Tahoe 26.6.1-25G100')
        self.assertEqual(self.swu.summary['downloaded'], ['macOS Tahoe 26.6.1-25G100'])
        self.assertEqual(self.swu.summary['available'], ['macOS Tahoe 26.7.5-25G450'])

    def test_upgrade_macos_enabled_via_defaults_or_prefs(self):
        """Verifies DEFAULTS['upgrade-macos']=True allows staging major OS upgrades."""
        self.swu.dry_run = False
        self.swu.os_ver['Installed'] = parse_version('26.7.5')

        def fake_runcmd(cmd, *args, **kwargs):
            if '--list' in cmd:
                return make_cmd(
                    stdout="* Label: macOS 27.3.1-26C91\n\tTitle: macOS 27.3.1, Version: 27.3.1, Action: restart\n",
                )
            return make_cmd(stdout='Downloaded: macOS 27.3.1\n')

        with patch.dict(
            'freshenmac.config.DEFAULTS', {'upgrade-macos': True},
        ), patch(
            'freshenmac.softwareupdate.util.RunCMD', side_effect=fake_runcmd,
        ):
            self.assertTrue(self.swu.update())

        self.assertEqual(self.swu.os_ver.get('Label'), 'macOS 27.3.1-26C91')
        self.assertEqual(self.swu.os_ver.get('Downloaded'), parse_version('27.3.1'))
        self.assertEqual(self.swu.summary['downloaded'], ['macOS 27.3.1-26C91'])
        self.assertEqual(self.reboot.required, ['macOS update: 26.7.5 ─▷ 27.3.1'])

    def test_update_software_uses_calculated_timeout(self):
        """Verifies _update_software passes calculated dynamic timeout to RunCMD."""
        swu = SoftwareUpdate(download_speed_mbps=100.0, dry_run=False)
        output = "* Label: Command-Line-Tools\n\tTitle: Command Line Tools, Version: 16.0, Size: 1066742KiB\n"
        swu.softwareupdate_list = make_cmd(stdout=output)

        with patch('freshenmac.softwareupdate.util.RunCMD') as mock_cmd, patch.object(
            swu, 'install_label', return_value=make_cmd()
        ):
            mock_cmd.return_value = make_cmd(stdout="Downloaded Command-Line-Tools\n")
            swu._update_software('Command-Line-Tools')
            mock_cmd.assert_called_once_with(
                ['softwareupdate', '-d', 'Command-Line-Tools'],
                cancelable=True,
                debug=0,
                debug_limit=0,
                taskpolicy=None,
                timeout=404,
            )


if __name__ == '__main__':
    unittest.main()
