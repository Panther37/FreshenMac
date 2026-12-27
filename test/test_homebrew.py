import json
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from freshenmac.homebrew import BrewBottles, BrewOutdated, HomeBrew
from freshenmac.util import Logger, parse_version
from freshenmac.xcode import Xcode


def _attach_stdout_lines(mock: MagicMock) -> MagicMock:
    """Attaches stdout-backed __iter__ and splitlines(clean=...) to a MagicMock RunCMD."""
    mock.__iter__.side_effect = lambda: iter(mock.stdout.splitlines())
    mock.splitlines.side_effect = (
        lambda clean=False: [line for x in mock.stdout.splitlines() if (line := x.strip())]
        if clean else mock.stdout.splitlines()
    )
    return mock


class TestHomeBrew(unittest.TestCase):
    """
    Unit tests for HomeBrew package manager automation.

    Tests path discovery (Intel vs Apple Silicon), JSON outdated parsing,
    CMake-dependent build handling, license detection and retry loops,
    Git rebase auto-recovery, and cask / formula upgrading.
    """

    def test_brew_bottles_compute_summary(self):
        """Verifies BrewBottles.compute_summary returns Updated, Unchanged, and Installed mappings."""
        start = {'pkg1': '1.0', 'pkg2': '2.0', 'cask1': '1.0', 'vanished': '4.0'}
        end = {'pkg1': '1.1', 'pkg2': '2.0', 'cask1': '1.0', 'newpkg': '3.0', 'untracked': '1.2'}
        attempted_updates = ['pkg1', 'pkg2', 'missing', 'vanished', 'untracked']
        attempted_installs = ['newpkg', 'cask1']

        summary = BrewBottles.compute_summary(start, end, attempted_updates, attempted_installs)
        self.assertEqual(summary['Updated'], {'pkg1': '1.0 ═▷ 1.1'})
        self.assertEqual(summary['Unchanged'], {'pkg2': '2.0', 'vanished': '4.0 (missing)', 'cask1': '1.0'})
        self.assertEqual(summary['Installed'], {'untracked': '1.2', 'newpkg': '3.0'})

    def test_brew_bottles_from_cmd_and_snapshot(self):
        """Verifies BrewBottles parses brew list output, resolves latest version, and generates snapshots."""
        raw_output = "curl 8.1.0 8.2.0\nvlc 3.0.18\nsingle_pkg\n"
        bottles = BrewBottles.from_cmd(raw_output)

        self.assertIn('curl', bottles)
        self.assertIn('vlc', bottles)
        self.assertIn('single_pkg', bottles)
        self.assertNotIn('unknown', bottles)

        self.assertEqual(str(bottles.latest_version('curl')), '8.2.0')
        self.assertIsNone(bottles.latest_version('unknown'))

        snap = bottles.snapshot()
        self.assertEqual(snap['curl'], '8.2.0')
        self.assertEqual(snap['vlc'], '3.0.18')
        self.assertEqual(snap['single_pkg'], 'installed')

        bottles.mark_installed('newly_added', '1.5')
        self.assertEqual(str(bottles.latest_version('newly_added')), '1.5')
        self.assertTrue(bottles.loaded)

    def test_brew_bottles_never_none(self):
        """Verifies HomeBrew._bottles stays a BrewBottles instance and tracks initialization state."""
        brew = HomeBrew(is_arm=True, dry_run=True)
        self.assertIsInstance(brew._bottles, BrewBottles)
        self.assertFalse(brew._bottles.loaded)

        custom = {'pkg': [parse_version('1.0')]}
        brew.brew_list = custom
        self.assertTrue(brew._bottles.loaded)
        self.assertIs(brew.bottles.installed, custom)

        del brew.brew_list
        self.assertIsInstance(brew._bottles, BrewBottles)
        self.assertFalse(brew._bottles.loaded)
        self.assertEqual(brew._bottles.installed, {})

    def test_brew_outdated_mapping_and_properties(self):
        """Verifies BrewOutdated dict compatibility, properties, and helper methods."""
        outdated = BrewOutdated(
            casks={'vlc': '3.0.18 ═▷ 3.0.19'},
            formulae={'curl': '8.1.0 ═▷ 8.2.0'},
            success=True,
        )
        self.assertTrue(outdated.has_updates)
        self.assertFalse(outdated.is_empty)
        self.assertIn('casks', outdated)
        self.assertIn('formulae', outdated)
        self.assertNotIn('unknown', outdated)
        self.assertEqual(outdated['casks']['vlc'], '3.0.18 ═▷ 3.0.19')
        self.assertEqual(outdated.get('formulae')['curl'], '8.1.0 ═▷ 8.2.0')
        self.assertIsNone(outdated.get('nonexistent'))

        empty = BrewOutdated(True)
        self.assertFalse(empty.has_updates)
        self.assertTrue(empty.is_empty)
        self.assertEqual(empty.to_dict(), {'casks': {}, 'formulae': {}})

    def test_brew_path_resolution(self):
        """Verifies Homebrew binary path discovery for Apple Silicon and Intel."""
        # Case 1: Apple Silicon prefers /opt/homebrew/bin/brew
        brew_arm = HomeBrew(is_arm=True)
        with patch(
            'freshenmac.homebrew.Path.exists', return_value=True,
        ), patch(
            'freshenmac.homebrew.shutil.which', return_value='/opt/homebrew/bin/brew',
        ):
            self.assertEqual(brew_arm.brew_path, Path('/opt/homebrew/bin/brew'))

        # Case 2: Intel prefers /usr/local/bin/brew
        brew_intel = HomeBrew(is_arm=False)
        with patch('freshenmac.homebrew.Path.exists', side_effect=lambda: True):
            self.assertEqual(brew_intel.brew_path, Path('/usr/local/bin/brew'))

    def test_calculate_cask_timeout(self):
        """Verifies calculate_cask_timeout uses dynamic size when available and falls back to default."""
        brew = HomeBrew(is_arm=True, download_speed_mbps=10.0)
        with patch.object(brew, 'get_cask_size_mb', return_value=100.0):
            # 100 MB at 10 Mbps (1.25 MB/s) with 25% buffer:
            # 100 / 1.25 * 1.25 = 100s. Base overhead = 300s -> 400s
            timeout = brew.calculate_cask_timeout('vlc')
            self.assertEqual(timeout, 400)

        with patch.object(brew, 'get_cask_size_mb', return_value=0.0):
            timeout = brew.calculate_cask_timeout('unknown_cask')
            self.assertEqual(timeout, brew.cask_timeout)

        # Fallback to preference / default speed when download_speed_mbps is 0.0
        brew_default = HomeBrew(is_arm=True)
        self.assertEqual(brew_default.download_speed_mbps, 0.0)
        with patch.object(brew_default, 'get_cask_size_mb', return_value=100.0), patch(
            'freshenmac.plist.load_preferences', return_value={'download-speed': 5.0},
        ):
            self.assertEqual(brew_default.calculate_cask_timeout('vlc'), 500)

        # Caps assumed server throughput at 25.0 MB/s (200 Mbps) even on 1 Gbps connections
        brew_fast = HomeBrew(is_arm=True, download_speed_mbps=1000.0)
        with patch.object(brew_fast, 'get_cask_size_mb', return_value=100.0):
            # 100 / 25.0 * 1.25 = 5.0s + 300s = 305s
            self.assertEqual(brew_fast.calculate_cask_timeout('vlc'), 305)

    def test_cmd_options(self):
        """Verifies cmd_options compiles execution dictionary with custom timeout and debug settings."""
        # Arrange
        brew = HomeBrew(is_arm=True, timeout=1200, debug_vars={'debug': 1, 'debug_limit': 0})

        # Act
        opts = brew.cmd_options()

        # Assert
        self.assertEqual(
            opts,
            {
                'cancelable': True,
                'cwd':        Path('/'),
                'debug':      1,
                'debug_limit': 0,
                'environ':    brew.environ,
                'taskpolicy': 'utility',
                'timeout':    1200,
            },
        )

    def test_configure_environment_uses_is_arm_without_mutating_os_environ(self):
        """Verifies HomeBrew.environ sets architecture-specific PATH and flags without modifying os.environ."""
        with patch.dict('freshenmac.homebrew.os.environ', {'PATH': '/usr/bin:/bin'}, clear=True):
            arm_brew = HomeBrew(is_arm=True, dry_run=True)
            self.assertEqual(arm_brew.environ['PATH'], '/opt/homebrew/bin:/usr/bin:/bin')
            self.assertEqual(arm_brew.environ['HOMEBREW_NO_ASK'], '1')
            self.assertEqual(arm_brew.environ['HOMEBREW_NO_ENV_HINTS'], '1')

            intel_brew = HomeBrew(is_arm=False, dry_run=True)
            self.assertEqual(intel_brew.environ['PATH'], '/usr/local/bin:/usr/bin:/bin')
            self.assertEqual(os.environ['PATH'], '/usr/bin:/bin')
            self.assertNotIn('HOMEBREW_NO_ASK', os.environ)

    def test_fix_lazy_initialization(self):
        """Verifies self._fix initializes as None and fixer creates RecoveryEngine only once on demand."""
        brew = HomeBrew(is_arm=True, dry_run=True)
        self.assertIsNone(brew._fix)

        # Triggers lazy creation on first access to property fixer
        fix_engine = brew.fixer
        self.assertIsNotNone(fix_engine)
        self.assertIs(brew._fix, fix_engine)
        self.assertTrue(len(fix_engine.rules) > 0)

        # Subsequent call returns the exact same instance without re-instantiating
        self.assertIs(brew.fixer, fix_engine)

    def test_get_and_upgrade_casks(self):
        """Verifies _get_outdated_casks parses cask JSON and _upgrade_casks upgrades each cask."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        executed_cmds = []
        fake_casks_json = json.dumps(
            {
                'casks': [
                    {'name': 'vlc', 'installed_versions': ['3.0.18'], 'current_version': '3.0.19'},
                ],
            },
        )

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            executed_cmds.append(cmd_list)
            mock = MagicMock()
            mock.returncode = 0
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            if 'outdated' in cmd_list:
                mock.stdout = fake_casks_json
            else:
                mock.stdout = "==> Upgrading vlc"
            mock.stderr = ""
            mock.std_all = mock.stdout
            _attach_stdout_lines(mock)
            mock.__bool__.return_value = True
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            HomeBrew, 'brew_path', Path('/opt/homebrew/bin/brew'),
        ):

            # Act: fetch outdated casks
            casks = brew._get_outdated()['casks']

            # Assert: formatted version diff
            self.assertEqual(casks, {'vlc': '3.0.18 ═▷ 3.0.19'})

            # Act: perform upgrade
            brew._upgrade_casks(casks)

            # Assert: upgrade command called with --cask flag
            self.assertTrue(brew.updates_performed)
            self.assertTrue(any(all(['upgrade' in c, '--cask' in c, 'vlc' in c]) for c in executed_cmds))

    def test_get_cask_size_mb(self):
        """Verifies get_cask_size_mb queries brew info URL and parses Content-Length."""
        brew = HomeBrew(is_arm=True)
        fake_info = MagicMock()
        fake_info.__bool__.return_value = True
        fake_info.stdout = json.dumps({'casks': [{'url': 'https://example.com/vlc.dmg'}]})

        fake_head = MagicMock()
        fake_head.__bool__.return_value = True
        fake_head.stdout = 'HTTP/2 200\r\ncontent-length: 10485760\r\n'

        with patch('freshenmac.homebrew.RunCMD', side_effect=[fake_info, fake_head]):
            size = brew.get_cask_size_mb('vlc')
            self.assertEqual(size, 10.0)

        with patch('freshenmac.homebrew.RunCMD', return_value=None):
            self.assertEqual(brew.get_cask_size_mb('nonexistent'), 0.0)

    def test_get_cmake_formulae(self):
        """Verifies _get_cmake_formulae identifies formulae having cmake in direct or build dependencies."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=True)
        deps_output = 'cmake_pkg: cmake ninja\nregular_pkg: go\ndep_cmake: cmake\n'

        with patch('freshenmac.homebrew.RunCMD') as mock_cmd:
            mock_cmd.return_value.stdout = deps_output
            mock_cmd.return_value.returncode = 0
            mock_cmd.return_value.parse_dict.return_value = {
                'cmake_pkg': 'cmake ninja',
                'regular_pkg': 'go',
                'dep_cmake': 'cmake',
            }

            # Act
            res = brew._get_cmake_formulae(['cmake_pkg', 'regular_pkg', 'dep_cmake'])

            # Assert: filters only packages needing cmake
            self.assertEqual(res, ['cmake_pkg', 'dep_cmake'])

    def test_get_outdated_formulae(self):
        """Verifies _get_outdated parses brew outdated JSON and excludes pinned packages."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=True)
        fake_outdated = json.dumps(
            {
                'formulae': [
                    {'name': 'cmake_pkg', 'installed_versions': ['1.0'], 'current_version': '1.1', 'pinned': False},
                    {'name': 'pinned_pkg', 'installed_versions': ['2.0'], 'current_version': '2.1', 'pinned': True},
                    {'name': 'regular_pkg', 'installed_versions': ['3.0'], 'current_version': '3.1', 'pinned': False},
                ],
            },
        )

        with patch('freshenmac.homebrew.RunCMD') as mock_cmd:
            mock_cmd.return_value.stdout = fake_outdated
            mock_cmd.return_value.returncode = 0

            # Act
            res = brew._get_outdated()['formulae']

            # Assert: pinned package excluded, version formatted
            self.assertEqual(res, {'cmake_pkg': '1.0 ═▷ 1.1', 'regular_pkg': '3.0 ═▷ 3.1'})

    def test_init_architecture_inputs(self):
        """Verifies HomeBrew requires positional architecture input and sets is_arm correctly."""
        # arm_installed is a required positional argument (no default)
        with self.assertRaises(TypeError):
            HomeBrew()  # type: ignore[call-arg]

        # Positional arguments
        self.assertTrue(HomeBrew(True).is_arm)
        self.assertFalse(HomeBrew(False).is_arm)

        # Keyword arguments
        self.assertTrue(HomeBrew(is_arm=True).is_arm)
        self.assertFalse(HomeBrew(is_arm=False).is_arm)

    def test_logger_integration(self):
        """Verifies HomeBrew initializes default Logger and delegates to custom Logger instance."""
        self.assertIsInstance(HomeBrew(is_arm=True, dry_run=True).logger, Logger)

        # Arrange
        mock_logger = MagicMock()
        brew = HomeBrew(is_arm=True, dry_run=True, logger=mock_logger)
        self.assertIs(brew.logger, mock_logger)

        # Act
        brew.update()

        # Assert: component tags and dry-run headers logged
        self.assertTrue(mock_logger.print_store.called)
        calls = [c[0][0] for c in mock_logger.print_store.call_args_list]
        self.assertTrue(any('Updating Homebrew' in msg for msg in calls))
        self.assertTrue(any('[Dry-run]' in msg for msg in calls))
        for call_args in mock_logger.print_store.call_args_list:
            self.assertEqual(call_args[1].get('component'), 'Homebrew')

    def test_parse_outdated_invalid_keys(self):
        """Verifies _parse_outdated logs and returns BrewOutdated failure when expected keys are missing."""
        brew = HomeBrew(is_arm=True, dry_run=True)
        res = brew._parse_outdated(json.dumps({'unknown': []}))
        self.assertFalse(res.success)
        self.assertEqual(res.issue, 'MissingKeys')
        self.assertEqual(res.casks, {})
        self.assertEqual(res.formulae, {})

    def test_read_outdated_error_handling(self):
        """Verifies _read_outdated returns BrewOutdated failure on command failure or invalid JSON."""
        brew = HomeBrew(is_arm=True, dry_run=True)
        with patch('freshenmac.homebrew.RunCMD') as mock_cmd:
            mock_cmd.return_value.stdout = "invalid json"
            mock_cmd.return_value.returncode = 0
            res = brew._read_outdated()
            self.assertFalse(res.success)
            self.assertEqual(res.issue, 'JSONDecodeError')
            self.assertEqual(res.casks, {})
            self.assertEqual(res.formulae, {})

            mock_cmd.return_value.stdout = ""
            mock_cmd.return_value.returncode = 1
            mock_cmd.return_value.error = "Error: command failed"
            res_empty = brew._read_outdated()
            self.assertFalse(res_empty.success)
            self.assertEqual(res_empty.issue, 'CommandFailed')
            self.assertEqual(res_empty.casks, {})
            self.assertEqual(res_empty.formulae, {})

    def test_read_outdated_skips_identical_and_newer_versions(self):
        """Verifies _read_outdated filters out identical or newer versions reported by brew."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        fake_json = json.dumps(
            {
                'formulae': [
                    # Identical versions (e.g. llvm@22 pinned/used by rust)
                    {'name': 'llvm@22', 'installed_versions': ['22.1.8'], 'current_version': '22.1.8', 'pinned': False},
                    # Newer installed version than upstream
                    {
                        'name':               'future_pkg',
                        'installed_versions': ['2.0.0'],
                        'current_version':    '1.9.0',
                        'pinned':             False,
                    },
                    # Truly outdated version
                    {
                        'name':               'real_outdated',
                        'installed_versions': ['1.0.0'],
                        'current_version':    '1.1.0',
                        'pinned':             False,
                    },
                    # Multiple installed versions where latest equals current
                    {
                        'name':               'multi_ver',
                        'installed_versions': ['1.0.0', '2.0.0'],
                        'current_version':    '2.0.0',
                        'pinned':             False,
                    },
                ],
            },
        )

        # Act
        outdated = brew._get_outdated(fake_json)['formulae']

        # Assert: only genuinely outdated packages included
        self.assertNotIn('llvm@22', outdated)
        self.assertNotIn('future_pkg', outdated)
        self.assertNotIn('multi_ver', outdated)
        self.assertIn('real_outdated', outdated)
        self.assertEqual(outdated['real_outdated'], '1.0.0 ═▷ 1.1.0')

    def test_reboot_pattern_ignores_service_restarts(self):
        """Verifies PATTERN['Reboot'] matches system reboots but ignores service and shell restarts."""
        from freshenmac.homebrew import PATTERN

        # Should NOT match service caveats or shell restarts
        self.assertIsNone(PATTERN['Reboot'].search("To restart nginx, run: brew services restart nginx"))
        self.assertIsNone(PATTERN['Reboot'].search("Please restart your shell or terminal for changes to take effect."))
        self.assertIsNone(PATTERN['Reboot'].search("Restart the service with launchctl."))

        # SHOULD match actual system restart instructions
        self.assertIsNotNone(PATTERN['Reboot'].search("A system reboot is required to finish installing."))
        self.assertIsNotNone(PATTERN['Reboot'].search("Please reboot your Mac to load the kernel extension."))
        self.assertIsNotNone(PATTERN['Reboot'].search("Restart is required for the new drivers."))
        self.assertIsNotNone(PATTERN['Reboot'].search("A macOS restart is necessary."))

    def test_recover_rebase_aborts_locks(self):
        """Verifies _recover_rebase aborts active rebase and resets repository state."""
        # Arrange: mock repo directory with stuck rebase-merge lock
        brew = HomeBrew(is_arm=True, dry_run=False)
        repo_path = Path('/opt/homebrew')
        lock_dir = repo_path / '.git' / 'rebase-merge'
        executed_git_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            executed_git_cmds.append(cmd_list)
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = str(repo_path)
            mock.stderr = ""
            mock.std_all = str(repo_path)
            mock.strip.return_value = str(repo_path)
            mock.__bool__.return_value = True
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            HomeBrew, 'brew_path', Path('/opt/homebrew/bin/brew'),
        ), patch.object(
            Path, 'exists', autospec=True, side_effect=lambda p: p == lock_dir,
        ):
            # Act
            res = brew.recover_rebase()

            # Assert: aborted rebase and reset repository
            self.assertTrue(res)
            self.assertTrue(any(all(['rebase' in c, '--abort' in c]) for c in executed_git_cmds))
            self.assertTrue(any('update-reset' in c for c in executed_git_cmds))

    def test_resolve_and_update_dependencies_tri_state(self):
        """Verifies _resolve_and_update_dependencies handles installed, outdated, and missing packages."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)

        # Mock brew_list tri-state:
        # 'pkg_installed_current': installed & up-to-date
        # 'pkg_installed_outdated': installed & outdated
        # 'pkg_missing': not installed
        brew.brew_list = {
            'pkg_installed_current':  [parse_version('1.0')],
            'pkg_installed_outdated': [parse_version('1.0')],
        }

        executed_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            executed_cmds.append(cmd_list)
            mock = MagicMock()
            mock.returncode = 0
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            if 'deps' in cmd_list:
                mock.stdout = "pkg_installed_current\npkg_installed_outdated\npkg_missing\n"
            elif 'install' in cmd_list:
                mock.stdout = "==> Installing pkg_missing"
            elif 'upgrade' in cmd_list:
                mock.stdout = "==> Upgrading pkg_installed_outdated"
            else:
                mock.stdout = ""
            mock.stderr = ""
            mock.std_all = mock.stdout
            _attach_stdout_lines(mock)
            mock.__bool__.return_value = True
            return mock

        outdated_dict = {'pkg_installed_outdated': '1.0 ═▷ 2.0'}

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            HomeBrew, 'brew_path', Path('/opt/homebrew/bin/brew'),
        ):

            # Act
            success = brew._resolve_and_update_dependencies('test_formula', outdated_dict)

            # Assert: missing package installed, outdated upgraded, brew_list updated in place
            self.assertTrue(success)
            self.assertTrue(brew._bottles.loaded)
            self.assertEqual(str(brew.brew_list['pkg_installed_outdated'][0]), '2.0')
            self.assertEqual(str(brew.brew_list['pkg_missing'][0]), 'installed')
            self.assertTrue(any(all(['install' in c, 'pkg_missing' in c]) for c in executed_cmds))
            # Outdated package upgraded
            self.assertTrue(any(all(['upgrade' in c, 'pkg_installed_outdated' in c]) for c in executed_cmds))
            # Current package untouched
            self.assertFalse(
                any(
                    all(['pkg_installed_current' in c, any(a in c for a in ('install', 'upgrade'))])
                    for c in executed_cmds
                ),
            )

    def test_strip_intel_warning(self):
        """Verifies _strip_intel_warning removes Homebrew's deprecation banner for Intel Macs."""
        # Arrange
        warning = (
            "Warning: You are using macOS on Intel x86_64.\n"
            "We do not provide support for this platform (as-of September 2026, announced August 2025).\n\n"
            "Apple have dropped Intel x86_64 support in macOS Golden Gate (27).\n"
            "GitHub Actions are dropping macOS Intel x86_64 runners in 2027.\n"
            "Homebrew is a non-profit project run entirely by volunteers, not employees.\n"
            "If the biggest companies in the world cannot support macOS Intel x86_64\n"
            "any longer, sadly neither can we.\n\n"
            "Homebrew no longer builds bottles for this configuration.\n"
            "Consider MacPorts, which provides binary packages for this macOS version:\n"
            "  https://www.macports.org\n\n"
            "This is a Tier 3 configuration:\n"
            "  https://docs.brew.sh/Support-Tiers\n"
            "Read the above document before opening any issues or PRs.\n"
        )

        # Act & Assert: warning completely stripped
        self.assertEqual(HomeBrew._strip_intel_warning(warning), "")

        # Standalone Tier 3 configuration banner stripped
        tier3_only = (
            "This is a Tier 3 configuration:\n"
            "  https://docs.brew.sh/Support-Tiers#tier-3\n"
            "You can report issues with Tier 3 configurations to Homebrew/* repositories!\n\n"
            "Read the above document before opening any issues or PRs.\n"
        )
        self.assertEqual(HomeBrew._strip_intel_warning(tier3_only), "")

        # Separated warnings with error output between them
        separated = f"{warning}\nError: build failed\n{tier3_only}"
        self.assertEqual(HomeBrew._strip_intel_warning(separated), "Error: build failed")

        # Preserves legitimate errors appended after the warning
        error_output = f"{warning}\nError: Formula build failed with exit code 2"
        self.assertEqual(
            HomeBrew._strip_intel_warning(error_output),
            "Error: Formula build failed with exit code 2",
        )

        # Non-matching strings remain unchanged
        self.assertEqual(
            HomeBrew._strip_intel_warning("Error: File not found"),
            "Error: File not found",
        )
        self.assertEqual(HomeBrew._strip_intel_warning(""), "")

    def test_truncate_lines(self):
        """Verifies _truncate_lines preserves <= 7 lines and truncates > 7 lines with omitted count."""
        # Empty text
        self.assertEqual(HomeBrew._truncate_lines(""), "")

        # <= 7 lines preserved in full
        seven_lines = "\n".join(f"line {i}" for i in range(1, 8))
        self.assertEqual(HomeBrew._truncate_lines(seven_lines), seven_lines)

        three_lines = "line 1\nline 2\nline 3"
        self.assertEqual(HomeBrew._truncate_lines(three_lines), three_lines)

        # 8 lines: keeps first 3, last 3, and indicates 2 lines omitted
        eight_lines = "\n".join(f"line {i}" for i in range(1, 9))
        expected_8 = (
            "line 1\nline 2\nline 3\n"
            "... (2 lines omitted) ...\n"
            "line 6\nline 7\nline 8"
        )
        self.assertEqual(HomeBrew._truncate_lines(eight_lines), expected_8)

        # 10 lines: keeps first 3, last 3, and indicates 4 lines omitted (also via _warning)
        ten_lines = "\n".join(f"line {i}" for i in range(1, 11))
        expected_10 = (
            "line 1\nline 2\nline 3\n"
            "... (4 lines omitted) ...\n"
            "line 8\nline 9\nline 10"
        )
        self.assertEqual(HomeBrew._truncate_lines(ten_lines), expected_10)

        brew = HomeBrew(is_arm=True, dry_run=False)
        with patch.object(brew, 'log') as mock_log:
            brew._warning('upgrade', 'pkg', 1, ten_lines)
            mock_log.assert_called_once()
            log_msg = mock_log.call_args[0][0]
            self.assertIn(expected_10, log_msg)
            self.assertNotIn("line 5", log_msg)

    def test_upgrade_casks_warning_includes_cask_name(self):
        """Verifies _upgrade_casks includes the cask name in warning on failure."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        mock_cmd = MagicMock()
        mock_cmd.__bool__.return_value = False
        mock_cmd.returncode = 1
        mock_cmd.stderr = "Cask installation failed"

        with patch(
            'freshenmac.homebrew.RunCMD', return_value=mock_cmd,
        ), patch.object(
            brew, '_warning',
        ) as mock_warning:
            brew._upgrade_casks({'google-chrome': '120.0 ═▷ 121.0'})
            mock_warning.assert_called_once_with(
                'upgrade --cask',
                'google-chrome (120.0 ═▷ 121.0)',
                1,
                'Cask installation failed',
            )

    def test_upgrade_casks_skips_freshenmac(self):
        """Verifies _upgrade_casks skips freshenmac cask so it is not updated twice."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        with patch('freshenmac.homebrew.RunCMD') as mock_run:
            brew._upgrade_casks({'freshenmac': '1.1.1 ═▷ 1.5.0', 'vlc': '3.0.18 ═▷ 3.0.19'})
            cask_calls = [call[0][0][4] for call in mock_run.call_args_list]
            self.assertNotIn('freshenmac', cask_calls)
            self.assertIn('vlc', cask_calls)

    def test_self_update_freshenmac_executes_when_outdated(self):
        """Verifies self_update_freshenmac upgrades freshenmac cask first when outdated."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        outdated_json = json.dumps({
            "casks": [{
                "name": "freshenmac",
                "installed_versions": ["1.1.1"],
                "current_version": "1.5.0",
            }]
        })
        mock_check = MagicMock()
        mock_check.__bool__.return_value = True
        mock_check.stdout = outdated_json

        mock_upgrade = MagicMock()
        mock_upgrade.__bool__.return_value = True

        with patch('freshenmac.homebrew.RunCMD', side_effect=[mock_check, mock_upgrade]) as mock_run:
            mock_run.can_sudo.return_value = False
            result = brew.self_update_freshenmac()
            self.assertTrue(result)
            self.assertTrue(brew.updates_performed)
            upgrade_call = mock_run.call_args_list[1][0][0]
            self.assertEqual(upgrade_call, [str(brew.brew_path), 'upgrade', '--yes', '--cask', 'freshenmac'])

    def test_self_update_freshenmac_runs_install_with_sudo(self):
        """Verifies self_update_freshenmac runs --action Install on the new binary when sudo is validated."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        mock_upgrade = MagicMock()
        mock_upgrade.__bool__.return_value = True
        mock_install = MagicMock()
        mock_install.__bool__.return_value = True

        with patch('freshenmac.homebrew.RunCMD', side_effect=[mock_upgrade, mock_install]) as mock_run, patch(
            'freshenmac.homebrew.plist.LaunchAgent',
        ) as mock_agent_cls, patch.object(Path, 'is_file', return_value=True):
            mock_run.can_sudo.return_value = True
            mock_agent_cls.return_value.target_script = Path('/fake/bin/freshenmac')
            result = brew.self_update_freshenmac('2.1.1 ═▷ 2.2.0')
            self.assertTrue(result)
            self.assertEqual(mock_run.call_count, 2)
            install_call = mock_run.call_args_list[1][0][0]
            self.assertEqual(install_call[1:], ['/fake/bin/freshenmac', '--action', 'Install'])

    def test_self_update_freshenmac_with_preparsed_version(self):
        """Verifies self_update_freshenmac skips querying outdated when version string is provided."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        mock_upgrade = MagicMock()
        mock_upgrade.__bool__.return_value = True

        with patch('freshenmac.homebrew.RunCMD', return_value=mock_upgrade) as mock_run:
            mock_run.can_sudo.return_value = False
            result = brew.self_update_freshenmac('1.1.1 ═▷ 1.5.0')
            self.assertTrue(result)
            self.assertTrue(brew.updates_performed)
            self.assertEqual(mock_run.call_count, 1)
            self.assertEqual(mock_run.call_args[0][0], [str(brew.brew_path), 'upgrade', '--yes', '--cask', 'freshenmac'])

    def test_resolve_and_update_dependencies_failure_short_circuits(self):
        """Verifies failed dependency stops formula upgrade and skips parent build."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        brew.brew_list = {}

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            mock = MagicMock()
            if 'deps' in cmd_list:
                mock.stdout = "dep_pkg\n"
                mock.stderr = ""
                mock.returncode = 0
                mock.__bool__.return_value = True
            elif 'install' in cmd_list:
                mock.stdout = ""
                mock.stderr = "Failed to install dep_pkg"
                mock.returncode = 1
                mock.__bool__.return_value = False
            else:
                mock.stdout = ""
                mock.stderr = ""
                mock.returncode = 0
                mock.__bool__.return_value = True
            mock.std_all = '\n'.join([mock.stdout, mock.stderr]).strip()
            _attach_stdout_lines(mock)
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            brew.xcode, 'check_and_fix_license', return_value=False,
        ), patch.object(
            HomeBrew, 'brew_path', Path('/opt/homebrew/bin/brew'),
        ):

            # _resolve_and_update_dependencies returns False
            res = brew._resolve_and_update_dependencies('parent_formula')
            self.assertFalse(res)

            # _upgrade_formula short-circuits and returns False without running brew upgrade parent_formula
            executed_cmds = []

            def tracking_runcmd(cmd, *args, **kwargs):
                executed_cmds.append(list(cmd))
                return fake_runcmd(cmd, *args, **kwargs)

            with patch('freshenmac.homebrew.RunCMD', side_effect=tracking_runcmd):
                success = brew._upgrade_formula('parent_formula')
                self.assertFalse(success)
                self.assertFalse(any('parent_formula' in c and 'upgrade' in c for c in executed_cmds))

            # _upgrade_cmake_formulae short-circuits without running brew upgrade parent_formula
            executed_cmake_cmds = []

            def tracking_cmake_runcmd(cmd, *args, **kwargs):
                executed_cmake_cmds.append(list(cmd))
                return fake_runcmd(cmd, *args, **kwargs)

            with patch('freshenmac.homebrew.RunCMD', side_effect=tracking_cmake_runcmd):
                brew._upgrade_cmake_formulae(['parent_formula'], {'parent_formula': '1.0 ═▷ 2.0'})
                self.assertFalse(any('parent_formula' in c and 'upgrade' in c for c in executed_cmake_cmds))

    def test_resolve_and_update_dependencies_recovers_or_aborts_on_deps_failure(self):
        """Verifies _resolve_and_update_dependencies invokes fixer on failure and ignores partial stdout."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        brew.brew_list = {}

        # Case 1: unrecoverable brew deps failure (even with partial stdout) logs warning and returns False
        fail_cmd = MagicMock()
        fail_cmd.__bool__.return_value = False
        fail_cmd.returncode = 1
        fail_cmd.stdout = 'partial_dep\n'
        fail_cmd.stderr = 'Error: No available formula'
        fail_cmd.std_all = 'partial_dep\nError: No available formula'
        fail_cmd.__iter__.side_effect = lambda: iter(fail_cmd.stdout.splitlines())

        with patch('freshenmac.homebrew.RunCMD', return_value=fail_cmd) as mock_run, patch.object(
            brew.fixer, 'recover', return_value=None,
        ) as mock_recover, patch.object(brew, '_warning') as mock_warn:
            res = brew._resolve_and_update_dependencies('broken_formula')
            self.assertFalse(res)
            self.assertEqual(mock_run.call_count, 1)
            mock_recover.assert_called_once()
            mock_warn.assert_called_once_with('deps', 'broken_formula', 1, 'Error: No available formula')

        # Case 2: recoverable brew deps failure retries via fixer and proceeds
        recovered_cmd = MagicMock()
        recovered_cmd.__bool__.return_value = True
        recovered_cmd.returncode = 0
        recovered_cmd.stdout = ''
        recovered_cmd.stderr = ''
        recovered_cmd.__iter__.side_effect = lambda: iter([])
        recovered_cmd.splitlines.return_value = []

        with patch('freshenmac.homebrew.RunCMD', return_value=fail_cmd), patch.object(
            brew.fixer, 'recover', return_value=recovered_cmd,
        ) as mock_recover, patch.object(brew, '_warning') as mock_warn:
            res = brew._resolve_and_update_dependencies('fixed_formula')
            self.assertTrue(res)
            mock_recover.assert_called_once()
            mock_warn.assert_not_called()

    def test_update_brew_dry_run(self):
        """Verifies update performs no subprocess commands when dry_run is True."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=True)

        with patch('freshenmac.homebrew.RunCMD') as mock_cmd:
            # Act
            brew.update()

            # Assert
            mock_cmd.assert_not_called()

    def test_update_brew_retries_on_python_mismatch_error(self):
        """Verifies update detects Python build dependency mismatch, reinstalls dependency, and retries."""
        # Arrange
        brew = HomeBrew(is_arm=False, dry_run=False)
        upgrade_attempts = []
        reinstall_calls = []

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            mock = MagicMock()
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            mock.returncode = 0
            mock.stdout = ''
            mock.stderr = ''
            if 'outdated' in cmd_list:
                mock.stdout = json.dumps({'formulae': [{'name': 'qemu', 'pinned': False}]})
            elif 'deps' in cmd_list and '--for-each' in cmd_list:
                mock.stdout = ''
                mock.parse_dict.return_value = {}
            elif 'deps' in cmd_list and '-n' in cmd_list:
                mock.stdout = 'meson\n'
            elif 'reinstall' in cmd_list:
                reinstall_calls.append(cmd_list)
                mock.returncode = 0
                mock.__bool__.return_value = True
                mock.stdout = '==> Reinstalling meson'
            elif all(['upgrade' in cmd_list, 'qemu' in cmd_list]):
                upgrade_attempts.append(cmd_list)
                if len(upgrade_attempts) == 1:
                    mock.returncode = 1
                    mock.__bool__.return_value = False
                    mock.stderr = (
                        "mkvenv: checking for meson>=1.5.0\n"
                        "ERROR: Could not find a version that satisfies the requirement meson==1.11.1\n"
                        "Could not provide build dependency 'meson==1.11.1':\n"
                        " • Python package 'meson' was not found nor installed."
                    )
                else:
                    mock.returncode = 0
                    mock.__bool__.return_value = True
                    mock.stdout = '==> Upgrading qemu'
            mock.std_all = '\n'.join([mock.stdout, mock.stderr]).strip()
            _attach_stdout_lines(mock)
            return mock

        with patch('freshenmac.homebrew.RunCMD', side_effect=fake_runcmd):
            # Act
            brew.update()

            # Assert
            self.assertEqual(len(reinstall_calls), 1)
            self.assertIn('meson', reinstall_calls[0])
            self.assertEqual(len(upgrade_attempts), 2)
            self.assertTrue(brew.updates_performed)

    def test_update_brew_retries_on_xcode_license_error(self):
        """Verifies update detects Xcode license error, triggers license acceptance, and retries."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        upgrade_attempts = []

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            mock = MagicMock()
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            mock.returncode = 0
            mock.stdout = ''
            mock.stderr = ''
            if 'outdated' in cmd_list:
                mock.stdout = json.dumps({'formulae': [{'name': 'qtbase', 'pinned': False}]})
            elif 'deps' in cmd_list and '--for-each' in cmd_list:
                mock.stdout = 'qtbase: cmake\n'
                mock.parse_dict.return_value = {'qtbase': 'cmake'}
            elif all(['upgrade' in cmd_list, 'qtbase' in cmd_list]):
                upgrade_attempts.append(cmd_list)
                if len(upgrade_attempts) == 1:
                    # First attempt fails with Xcode license error
                    mock.returncode = 1
                    mock.__bool__.return_value = False
                    mock.stderr = (
                        "CMake Error at cmake/QtPublicAppleHelpers.cmake:909 (message):\n"
                        "  Can't determine darwin macosx SDK path. Error: You have not agreed to the\n"
                        "  Xcode license agreements. Please run 'sudo xcodebuild -license' from\n"
                        "  within a Terminal window to review and agree to the Xcode and Apple SDKs license."
                    )
                else:
                    # Second attempt succeeds after license is accepted
                    mock.returncode = 0
                    mock.__bool__.return_value = True
                    mock.stdout = '==> Upgrading qtbase'
            mock.std_all = '\n'.join([mock.stdout, mock.stderr]).strip()
            _attach_stdout_lines(mock)
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            brew.xcode, 'check_and_fix_license', return_value=True,
        ) as mock_check:

            # Act
            brew.update()

            # Assert: check_and_fix_license called, failed upgrade retried, updates recorded
            self.assertGreaterEqual(mock_check.call_count, 2)
            self.assertEqual(len(upgrade_attempts), 2)
            self.assertTrue(brew.updates_performed)

    def test_update_brew_with_cmake_and_regular(self):
        """Verifies update separates CMake-dependent packages and upgrades remaining formulae."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        executed_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            cmd_list = list(cmd)
            executed_cmds.append(cmd_list)
            mock = MagicMock()
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            mock.returncode = 0
            mock.stderr = ''
            if 'outdated' in cmd_list:
                mock.stdout = json.dumps(
                    {'formulae': [{'name': 'qtbase', 'pinned': False}, {'name': 'automake', 'pinned': False}]},
                )
            elif 'deps' in cmd_list and '--for-each' in cmd_list:
                mock.stdout = 'qtbase: cmake ninja\nautomake:\n'
                mock.parse_dict.return_value = {'qtbase': 'cmake ninja', 'automake': ''}
            elif 'upgrade' in cmd_list:
                mock.stdout = '==> Upgrading qtbase'
            else:
                mock.stdout = ''
            mock.std_all = mock.stdout
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            brew.xcode, 'check_and_fix_license', return_value=True,
        ):

            # Act
            brew.update()

            # Assert: update executed, qtbase upgraded individually, automake upgraded, cleanup performed
            self.assertTrue(brew.updates_performed)
            self.assertTrue(any('update' in c for c in executed_cmds))
            self.assertTrue(any(all(['upgrade' in c, 'qtbase' in c]) for c in executed_cmds))
            self.assertTrue(any(all(['upgrade' in c, 'automake' in c]) for c in executed_cmds))
            self.assertTrue(any('cleanup' in c for c in executed_cmds))

    def test_update_rebase_self_healing(self):
        """Verifies update detects interrupted Git rebase during brew update and recovers."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        executed_cmds = []
        call_count = 0

        def fake_runcmd(cmd, *args, **kwargs):
            nonlocal call_count
            cmd_list = list(cmd)
            executed_cmds.append(cmd_list)
            mock = MagicMock()
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            if all(['update' in cmd_list, '--force' in cmd_list]):
                call_count += 1
                if call_count == 1:
                    mock.returncode = 1
                    mock.stderr = "fatal: It seems that there is already a rebase-merge directory"
                    mock.stdout = ""
                    mock.std_all = mock.stderr
                    mock.__bool__.return_value = False
                    return mock

                mock.returncode = 0
                mock.stdout = "Already up to date."
                mock.stderr = ""
                mock.std_all = mock.stdout
                mock.__bool__.return_value = True
                return mock

            mock.returncode = 0
            mock.stdout = ""
            mock.stderr = ""
            mock.std_all = ""
            mock.__bool__.return_value = True
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            brew, 'recover_rebase', return_value=True,
        ) as mock_recover, patch.object(
            brew, '_get_outdated', return_value={'casks': {}, 'formulae': {}},
        ):

            # Act
            brew.update()

            # Assert: recovered rebase and retried brew update --force
            mock_recover.assert_called_once()
            update_calls = [c for c in executed_cmds if all(['update' in c, '--force' in c])]
            self.assertEqual(len(update_calls), 2)

    def test_update_warns_on_mismatched_shell_brew(self):
        """Verifies update logs a notice when shell PATH resolves brew to a mismatched architecture."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        brew.__dict__['brew_path'] = Path('/opt/homebrew/bin/brew')
        logged: list[str] = []

        with patch(
            'freshenmac.homebrew.shutil.which', return_value='/usr/local/bin/brew',
        ), patch.object(
            brew, 'snapshot_installed', return_value={},
        ), patch.object(
            brew, '_update_metadata',
        ), patch.object(
            brew, '_inspect_outdated', return_value=BrewOutdated(success=True),
        ), patch.object(
            brew, '_cleanup_homebrew',
        ), patch.object(
            brew, '_finalize_summary',
        ), patch.object(
            brew, 'log', side_effect=logged.append,
        ):
            brew.update()

        self.assertTrue(
            any("Shell PATH resolves 'brew' to '/usr/local/bin/brew'" in msg for msg in logged),
        )

    def test_upgrade_cmake_formulae(self):
        """Verifies _upgrade_cmake_formulae checks license agreement and upgrades packages."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)
        executed_cmds = []

        def fake_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(cmd)
            mock = MagicMock()
            mock.__contains__.side_effect = lambda item: item in mock.stdout
            mock.returncode = 0
            mock.stdout = '==> Upgrading cmake_pkg'
            mock.stderr = ''
            mock.std_all = '==> Upgrading cmake_pkg'
            return mock

        with patch(
            'freshenmac.homebrew.RunCMD', side_effect=fake_runcmd,
        ), patch.object(
            brew.xcode, 'check_and_fix_license', return_value=True,
        ):
            # Act
            brew._upgrade_cmake_formulae(['cmake_pkg'], {'cmake_pkg': '1.0 -> 1.1'})

            # Assert
            self.assertTrue(brew.updates_performed)
            self.assertTrue(any(all(['upgrade' in c, 'cmake_pkg' in c]) for c in executed_cmds))

    def test_upgrade_keyboard_interrupt_skips_item(self):
        """Verifies KeyboardInterrupt during cask or formula upgrade is caught cleanly and skips."""
        # Arrange
        brew = HomeBrew(is_arm=True, dry_run=False)

        with patch.object(
            HomeBrew, 'brew_path', Path('/opt/homebrew/bin/brew'),
        ), patch(
            'freshenmac.homebrew.RunCMD', side_effect=KeyboardInterrupt,
        ):

            # Act & Assert: catches KeyboardInterrupt without unhandled crash
            try:
                brew._upgrade_casks({'test_cask': '1.0 ═▷ 2.0'})
                brew._upgrade_formula('test_formula', '1.0 ═▷ 2.0')
            except KeyboardInterrupt:
                self.fail("KeyboardInterrupt was not caught and skipped cleanly in upgrade methods")

    def test_snapshot_installed_single_call(self):
        """Verifies snapshot_installed executes only brew list --versions and initializes BrewBottles."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        executed_cmds = []

        def tracking_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(list(cmd))
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = 'pkg1 1.0\npkg2 2.0\ncask1 3.0\n'
            mock.stderr = ''
            mock.splitlines.return_value = ['pkg1 1.0', 'pkg2 2.0', 'cask1 3.0']
            return mock

        with patch('freshenmac.homebrew.RunCMD', side_effect=tracking_runcmd):
            snapshots = brew.snapshot_installed()
            self.assertEqual(len(executed_cmds), 1)
            self.assertNotIn('--cask', executed_cmds[0])
            self.assertTrue(brew._bottles.loaded)
            self.assertEqual(snapshots['pkg1'], '1.0')
            self.assertEqual(snapshots['cask1'], '3.0')
            # brew_list was populated and does not invoke RunCMD a second time
            _ = brew.brew_list
            self.assertEqual(len(executed_cmds), 1)
            self.assertEqual(str(brew.brew_list['pkg1'][0]), '1.0')

    def test_upgrade_formula_skips_already_upgraded_dependency(self):
        """Verifies _upgrade_formula and _upgrade_cmake_formulae skip formulae already upgraded as dependencies."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        brew.attempted_updates.add('already_upgraded')
        outdated = {'remaining_pkg': '1.0 ═▷ 2.0'}

        executed_cmds = []

        def tracking_runcmd(cmd, *args, **kwargs):
            executed_cmds.append(list(cmd))
            mock = MagicMock()
            mock.returncode = 0
            mock.stdout = ''
            mock.stderr = ''
            return mock

        with patch('freshenmac.homebrew.RunCMD', side_effect=tracking_runcmd):
            # Act: calling _upgrade_formula with formula not in outdated_formulae and already in attempted_updates
            res = brew._upgrade_formula('already_upgraded', '1.0 ═▷ 2.0', outdated)
            self.assertTrue(res)
            self.assertEqual(len(executed_cmds), 0)

            # Calling _upgrade_cmake_formulae also skips it without executing upgrade
            brew._upgrade_cmake_formulae(['already_upgraded'], outdated)
            self.assertFalse(any('already_upgraded' in c for c in executed_cmds))

    def test_validate_updates_checks_target_versions_and_missing(self):
        """Verifies _validate_updates flags packages missing or below target version and clears stale updated flag."""
        brew = HomeBrew(is_arm=True, dry_run=False)
        brew.summary_results['updated']['freshenmac'] = '2.1.1 ═▷ 2.2.0'

        expected = {
            'pkg_ok':     '1.0 ═▷ 1.1',
            'pkg_part':   '1.0 ═▷ 2.0',
            'pkg_miss':   '1.0 ═▷ 1.2',
            'freshenmac': '2.1.1 ═▷ 2.2.0',
        }
        start = {'pkg_ok': '1.0', 'pkg_part': '1.0', 'pkg_miss': '1.0', 'freshenmac': '2.1.1'}
        end = {'pkg_ok': '1.1', 'pkg_part': '1.5', 'freshenmac': '2.1.1'}

        with patch.object(brew, 'log') as mock_log:
            unverified = brew._validate_updates(expected, start, end)

        self.assertEqual(
            unverified,
            ['pkg_part (1.5 < 2.0)', 'pkg_miss (missing)', 'freshenmac (2.1.1 < 2.2.0)'],
        )
        self.assertEqual(brew.summary_results['unchanged']['pkg_miss'], '1.0 (missing)')
        self.assertEqual(brew.summary_results['unchanged']['freshenmac'], '2.1.1')
        self.assertNotIn('freshenmac', brew.summary_results['updated'])
        self.assertTrue(any('not verified updated' in call.args[0] for call in mock_log.call_args_list))

        brew2 = HomeBrew(is_arm=True, dry_run=False)
        with patch.object(brew2, 'log') as mock_log2:
            ok_res = brew2._validate_updates({'pkg_ok': '1.0 ═▷ 1.1'}, {'pkg_ok': '1.0'}, {'pkg_ok': '1.1'})
        self.assertEqual(ok_res, [])
        self.assertTrue(any('Verified all 1 expected Homebrew update(s) updated.' in call.args[0] for call in mock_log2.call_args_list))

    def test_xcode_property(self):
        """Verifies xcode property creates and caches an Xcode instance with matching settings."""
        # Arrange & Act
        brew = HomeBrew(is_arm=True)

        # Assert
        self.assertIsInstance(brew.xcode, Xcode)
        self.assertEqual(brew.xcode.debug_vars, brew.debug_vars)
        self.assertEqual(brew.xcode.dry_run, brew.dry_run)


if __name__ == '__main__':
    unittest.main()
