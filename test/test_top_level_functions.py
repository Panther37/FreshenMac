import argparse
import io
import unittest
from unittest.mock import ANY, call, patch

from freshenmac.config import APP_INFO
from freshenmac.main import (
    actions,
    build_unattended_args,
    main,
    yield_arguments,
    yield_rules,
)


class TestTopLevelFunctions(unittest.TestCase):
    """
    Unit tests for top-level entry point and CLI argument parsing.

    Tests main() execution paths, sudo credential priming, argument parsing flags, and update workflow routing.
    """

    def setUp(self):
        """Install global patches for sudo and password prompts during testing."""
        self._can_sudo_patcher = patch('freshenmac.util.RunCMD.can_sudo', return_value=True)
        self._can_sudo_patcher.start()
        self._getpass_patcher = patch('getpass.getpass', return_value='')
        self._getpass_patcher.start()

    def tearDown(self):
        """Clean up active test patches."""
        self._getpass_patcher.stop()
        self._can_sudo_patcher.stop()

    def test_actions(self):
        """Verifies actions handles Install, Uninstall, and unknown verbs."""
        # Install
        with patch(
            'freshenmac.plist.LaunchAgent.check_and_install', return_value=True,
        ) as mock_agent:
            self.assertTrue(actions(argparse.Namespace(action='Install', debug_vars={'debug': 0, 'debug_limit': 0})))
            mock_agent.assert_called_once()

        # Uninstall
        with patch('freshenmac.plist.LaunchAgent.uninstall', return_value=True) as mock_uninstall:
            self.assertTrue(actions(argparse.Namespace(action='Uninstall', debug_vars={'debug': 0, 'debug_limit': 0})))
            mock_uninstall.assert_called_once()

        # Spinner / Wave
        with patch('freshenmac.main.spinner_test', return_value=True) as mock_spinner:
            self.assertTrue(actions(argparse.Namespace(action='Spinner')))
            self.assertTrue(actions(argparse.Namespace(action='Wave')))
            self.assertEqual(mock_spinner.call_count, 2)

        # Unknown action
        self.assertFalse(actions(argparse.Namespace(action='NonExistent', dry_run=True)))

    def test_build_unattended_args(self):
        """Verifies build_unattended_args forwards compatible runtime flags and excludes scheduling flags."""
        opts = yield_rules(
            yield_arguments(['--unattended', '5', '--dry-run', '-vv', '-l', '200', '-r', 'skip', '-i', 'Slack', '-z']),
        )
        self.assertEqual(
            build_unattended_args(opts),
            ['-vv', '--debug-limit', '200', '--reboot', 'SKIP', '--dry-run', '--ignore-mas', 'Slack', '--standalone'],
        )

        trace_opts = yield_rules(yield_arguments(['-u', '0', '--trace', '-r', 'force']))
        self.assertEqual(
            build_unattended_args(trace_opts),
            ['--trace', '--reboot', 'FORCE'],
        )

    def test_main_action(self):
        """Verifies main delegates directly to actions() when --action is provided."""
        # Arrange
        with patch(
            'freshenmac.main.actions', return_value=True,
        ) as mock_actions, patch(
            'sys.argv', ['freshenmac.py', '--action', 'Install'],
        ):
            # Act
            res = main()

            # Assert
            self.assertTrue(res)
            mock_actions.assert_called_once()

    def test_main_forwards_cli_flags_to_macos(self):
        """Verifies main forwards force_reboot and debug options to MacOS constructor."""
        # Arrange
        with patch(
            'freshenmac.computer.MacOS',
        ) as mock_mac_cls, patch(
            'freshenmac.plist.LaunchAgent.check_and_install',
        ), patch(
            'sys.argv', ['freshenmac.py', '-r', 'force', '-l', '500'],
        ):
            mock_mac = mock_mac_cls.return_value

            # Act
            res = main()

            # Assert: CLI flags properly passed to MacOS instance
            self.assertTrue(res)
            mock_mac_cls.assert_called_once_with(
                console_user=ANY,
                debug_vars={'debug': 2, 'debug_limit': 500},
                force_reboot=True,
                ignore_mas=set(),
                logger=ANY,
                user_password=ANY,
            )
            mock_mac.update.assert_called_once_with('all')

    def test_main_forwards_ignore_mas_to_macos(self):
        """Verifies main forwards --ignore-mas set to MacOS constructor."""
        # Arrange
        with patch(
            'freshenmac.computer.MacOS',
        ) as mock_mac_cls, patch(
            'freshenmac.plist.LaunchAgent.check_and_install',
        ), patch(
            'sys.argv', ['freshenmac.py', '--ignore-mas', 'Xcode', '497799835', 'Xcode'],
        ):
            mock_mac = mock_mac_cls.return_value

            # Act
            res = main()

            # Assert: ignored apps set passed through deduplicated
            self.assertTrue(res)
            mock_mac_cls.assert_called_once_with(
                console_user=ANY,
                debug_vars={'debug': 0, 'debug_limit': 0},
                force_reboot=False,
                ignore_mas={'Xcode', '497799835'},
                logger=ANY,
                user_password=ANY,
            )
            mock_mac.update.assert_called_once_with('all')

    def test_main_primes_sudo_when_interactive(self):
        """Verifies main prompts for sudo -v when running in an interactive terminal session."""
        # Arrange
        with patch(
            'freshenmac.main.util.is_interactive', return_value=True,
        ), patch(
            'freshenmac.main.util.RunCMD',
        ) as mock_cmd, patch(
            'freshenmac.main.perform_updates', return_value=True,
        ), patch(
            'freshenmac.main.util.SudoKeepAlive',
        ):
            mock_cmd.can_sudo.return_value = False

            # Act
            main([])

            # Assert: primed credentials with 120s timeout
            mock_cmd.assert_called_with(['sudo', '-v'], interactive=True, timeout=120)

    def test_main_runs_update_and_continues(self):
        """Verifies main checks LaunchAgent and proceeds to perform system updates."""
        # Arrange
        with patch(
            'freshenmac.computer.MacOS',
        ) as mock_mac_cls, patch(
            'freshenmac.plist.LaunchAgent.check_and_install', return_value=True,
        ) as mock_check_and_install, patch(
            'sys.argv', ['freshenmac.py'],
        ), patch(
            'sys.stdin.isatty', return_value=True,
        ):
            mock_mac = mock_mac_cls.return_value

            # Act
            res = main()

            # Assert
            self.assertTrue(res)
            mock_check_and_install.assert_called_once()
            mock_mac_cls.assert_called_once_with(
                console_user=ANY,
                debug_vars={'debug': 0, 'debug_limit': 0},
                force_reboot=False,
                ignore_mas=set(),
                logger=ANY,
                user_password=ANY,
            )
            mock_mac.update.assert_called_once_with('all')

    def test_main_save_pref(self):
        """Verifies main saves preference when --save-pref is passed."""
        # Arrange & Act
        with patch(
            'freshenmac.plist.SavePreferences.save', return_value=True,
        ) as mock_save, patch(
            'sys.argv', ['freshenmac.py', '--save-pref', 'download-speed=10'],
        ):
            res = main()

            # Assert
            self.assertTrue(res)
            mock_save.assert_called_once()

    def test_main_schedule(self):
        """Verifies main saves LaunchAgent schedule when valid cron expression is passed."""
        # Arrange & Act
        with patch(
            'freshenmac.plist.SavePreferences.save', return_value=True,
        ) as mock_save, patch(
            'sys.argv', ['freshenmac.py', '--schedule', '0 7 * * 1'],
        ):
            res = main()

            # Assert
            self.assertTrue(res)
            mock_save.assert_called_once()

    def test_main_schedule_help(self):
        """Verifies main displays preferences help and returns True when --schedule has no argument."""
        # Arrange & Act
        with patch(
            'freshenmac.plist.SavePreferences.save', return_value=True,
        ) as mock_save, patch(
            'sys.argv', ['freshenmac.py', '--schedule'],
        ):
            res = main()

            # Assert
            self.assertTrue(res)
            mock_save.assert_called_once()

    def test_main_schedule_invalid(self):
        """Verifies main rejects invalid cron expressions and exits with False."""
        # Arrange & Act
        with patch('sys.argv', ['freshenmac.py', '--schedule', 'invalid cron']):
            res = main()

            # Assert
            self.assertFalse(res)

    def test_main_spinner(self):
        """Verifies --spinner CLI flag launches demo Wave animations."""
        # Arrange
        with patch(
            'freshenmac.main.util.Wave',
        ) as mock_wave_cls, patch(
            'freshenmac.main.sleep', side_effect=KeyboardInterrupt,
        ), patch(
            'freshenmac.computer.MacOS',
        ) as mock_mac_cls, patch(
            'sys.argv', ['freshenmac.py', '--action', 'Spinner'],
        ):
            mock_wave = mock_wave_cls.return_value
            mock_wave.__enter__.return_value = mock_wave

            # Act
            res = main()

            # Assert: ran spinner test and bypassed standard update workflow
            self.assertTrue(res)
            self.assertEqual(mock_wave_cls.call_count, 2)
            self.assertEqual(
                mock_wave_cls.call_args_list,
                [
                    call('Testing spinner wave animation'),
                    call(
                        'Testing spinner wave animation with arguments',
                        direction='right',
                        force=True,
                        persist=True,
                    ),
                ],
            )
            mock_mac_cls.assert_not_called()

    def test_main_unattended(self):
        """Verifies --unattended schedules StartupRun immediately (0/bare) or delayed without prompting."""
        with patch(
            'freshenmac.plist.StartupRun',
        ) as mock_startup_cls, patch(
            'freshenmac.util.TortimerCreds.prompt',
        ) as mock_prompt:
            mock_startup = mock_startup_cls.return_value
            mock_startup.schedule.return_value = True

            # Immediate (flag-only -u -> delay=0)
            self.assertTrue(main(['-u', '--dry-run']))
            mock_startup_cls.assert_called_once_with(
                {'debug': 0, 'debug_limit': 0},
                ANY,
                delay=0,
                dry_run=True,
                extra_args=['--dry-run'],
            )
            mock_startup.schedule.assert_called_once()
            mock_prompt.assert_not_called()

            # Delayed (--unattended 5)
            mock_startup_cls.reset_mock()
            mock_startup.schedule.reset_mock()
            self.assertTrue(main(['--unattended', '5']))
            mock_startup_cls.assert_called_once_with(
                {'debug': 0, 'debug_limit': 0},
                ANY,
                delay=5,
                dry_run=False,
                extra_args=[],
            )
            mock_startup.schedule.assert_called_once()

            # Negative delay rejected cleanly
            mock_startup_cls.reset_mock()
            self.assertFalse(main(['--unattended', '-1']))
            mock_startup_cls.assert_not_called()

    def test_main_with_some_options_list(self):
        """Verifies main accepts explicit list of argument strings via some_options."""
        # Arrange & Act
        with patch('freshenmac.main.spinner_test', return_value=True) as mock_spinner:
            res = main(some_options=['--action', 'Spinner'])

            # Assert
            self.assertTrue(res)
            mock_spinner.assert_called_once()

    def test_main_with_some_options_namespace(self):
        """Verifies main accepts pre-parsed argparse.Namespace via some_options."""
        # Arrange & Act
        with patch('freshenmac.main.spinner_test', return_value=True) as mock_spinner:
            res = main(some_options=argparse.Namespace(action='Spinner'))

            # Assert
            self.assertTrue(res)
            mock_spinner.assert_called_once()

    def test_main_without_update(self):
        """Verifies -z/--standalone skips LaunchAgent check but proceeds with system updates."""
        # Arrange
        with patch(
            'freshenmac.computer.MacOS',
        ) as mock_mac_cls, patch(
            'freshenmac.plist.LaunchAgent.check_and_install',
        ) as mock_check_and_install, patch(
            'sys.argv', ['freshenmac.py', '--standalone'],
        ):
            mock_mac = mock_mac_cls.return_value

            # Act
            res = main()

            # Assert
            self.assertTrue(res)
            mock_check_and_install.assert_not_called()
            mock_mac.update.assert_called_once_with('all')

    def test_yield_arguments_action(self):
        """Verifies yield_arguments handles -a / --action flag correctly."""
        with patch('sys.argv', ['freshenmac.py', '-a', 'install']):
            opts = yield_arguments()
            self.assertEqual(opts.action, 'Install')

        with patch('sys.argv', ['freshenmac.py', '--action', 'uninstall']):
            opts = yield_arguments()
            self.assertEqual(opts.action, 'Uninstall')

        with patch('sys.argv', ['freshenmac.py', '-a', 'spinner']):
            opts = yield_arguments()
            self.assertEqual(opts.action, 'Spinner')

        with patch('sys.argv', ['freshenmac.py', '--action', 'wave']):
            opts = yield_arguments()
            self.assertEqual(opts.action, 'Wave')

    def test_yield_arguments_default(self):
        """Verifies yield_arguments and yield_rules parse default options."""
        with patch('sys.argv', ['freshenmac.py']):
            opts = yield_rules(yield_arguments())
            self.assertIsNone(opts.action)
            self.assertEqual(opts.debug_vars, {'debug': 0, 'debug_limit': 0})
            self.assertEqual(opts.reboot, 0)
            self.assertFalse(opts.standalone)
            self.assertIsNone(opts.unattended)

    def test_yield_arguments_flags(self):
        """Verifies yield_arguments and yield_rules parse short option flags (-r, -v, -z)."""
        with patch('sys.argv', ['freshenmac.py', '-r', 'force', '-v']):
            opts = yield_rules(yield_arguments())
            self.assertEqual(opts.reboot, 1)
            self.assertEqual(opts.debug_vars, {'debug': 1, 'debug_limit': 0})

        with patch('sys.argv', ['freshenmac.py', '-r', 'skip']):
            opts = yield_rules(yield_arguments())
            self.assertEqual(opts.reboot, -1)

        with patch('sys.argv', ['freshenmac.py', '-r', 'default']):
            opts = yield_rules(yield_arguments())
            self.assertEqual(opts.reboot, 0)

        with patch('sys.argv', ['freshenmac.py', '-r']):
            with self.assertRaises(SystemExit):
                yield_arguments()

        with patch('sys.argv', ['freshenmac.py', '-z']):
            opts = yield_rules(yield_arguments())
            self.assertTrue(opts.standalone)

    def test_yield_arguments_ignore_mas(self):
        """Verifies yield_arguments parses --ignore-mas, --skip-mas, and -i aliases."""
        with patch('sys.argv', ['freshenmac.py', '--ignore-mas', 'Xcode', '497799835']):
            opts = yield_arguments()
            self.assertEqual(opts.ignore_mas, ['Xcode', '497799835'])

        with patch('sys.argv', ['freshenmac.py', '--skip-mas', '1Password']):
            opts = yield_arguments()
            self.assertEqual(opts.ignore_mas, ['1Password'])

        with patch('sys.argv', ['freshenmac.py', '-i', 'Slack']):
            opts = yield_arguments()
            self.assertEqual(opts.ignore_mas, ['Slack'])

        with patch('sys.argv', ['freshenmac.py', '--skip-app', 'Telegram']):
            opts = yield_arguments()
            self.assertEqual(opts.ignore_mas, ['Telegram'])

        with patch('sys.argv', ['freshenmac.py', '--ignore-mas', 'Xcode', '497799835', 'Xcode']):
            opts = yield_rules(yield_arguments())
            self.assertEqual(opts.ignore_mas, {'Xcode', '497799835'})

    def test_yield_arguments_save_pref(self):
        """Verifies yield_arguments parses -s, --save-pref, and --save-prefs options."""
        with patch('sys.argv', ['freshenmac.py', '-s']):
            opts = yield_arguments()
            self.assertEqual(opts.save_pref, 'help')

        with patch('sys.argv', ['freshenmac.py', '--save-pref', 'download-speed=10']):
            opts = yield_arguments()
            self.assertEqual(opts.save_pref, 'download-speed=10')

        with patch('sys.argv', ['freshenmac.py', '--save-prefs', 'Schedule=0 6 * * 1']):
            opts = yield_arguments()
            self.assertEqual(opts.save_pref, 'Schedule=0 6 * * 1')

    def test_yield_arguments_schedule(self):
        """Verifies yield_arguments parses --schedule and --cron aliases."""
        with patch('sys.argv', ['freshenmac.py', '--schedule']):
            opts = yield_arguments()
            self.assertEqual(opts.schedule, 'help')

        with patch('sys.argv', ['freshenmac.py', '--schedule', '0 6 * * 1']):
            opts = yield_arguments()
            self.assertEqual(opts.schedule, '0 6 * * 1')

        with patch('sys.argv', ['freshenmac.py', '--cron', '30 7 * * 2']):
            opts = yield_arguments()
            self.assertEqual(opts.schedule, '30 7 * * 2')

    def test_yield_arguments_trace(self):
        """Verifies yield_arguments and yield_rules parse --trace setting debug=9 and debug_limit=-1."""
        with patch('sys.argv', ['freshenmac.py', '--trace']):
            opts = yield_rules(yield_arguments())
            self.assertTrue(opts.trace)
            self.assertEqual(opts.debug_vars, {'debug': 9, 'debug_limit': -1})

    def test_yield_arguments_unattended(self):
        """Verifies yield_arguments parses -u and --unattended with optional minute delay."""
        with patch('sys.argv', ['freshenmac.py']):
            self.assertIsNone(yield_arguments().unattended)

        with patch('sys.argv', ['freshenmac.py', '-u']):
            self.assertEqual(yield_arguments().unattended, 0)

        with patch('sys.argv', ['freshenmac.py', '--unattended', '5']):
            self.assertEqual(yield_arguments().unattended, 5)

    def test_yield_arguments_version(self):
        """Verifies yield_arguments parses --version flag and prints version."""
        with patch(
            'sys.argv', ['freshenmac.py', '--version'],
        ), patch(
            'sys.stdout', new_callable=io.StringIO,
        ) as mock_stdout:
            with self.assertRaises(SystemExit) as cm:
                yield_arguments()
            self.assertEqual(cm.exception.code, 0)
            self.assertIn(f"{APP_INFO['Name']} {APP_INFO['Version']}", mock_stdout.getvalue())


if __name__ == '__main__':
    unittest.main()
