from __future__ import annotations

import getpass
import io
import json
import os
import platform
import pwd
import re
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import total_ordering
from glob import glob
from pathlib import Path
from random import choice
from shutil import get_terminal_size
from typing import Any, ClassVar, IO, Literal

from freshenmac import config

FILE_BUILD = 20261226
PATTERN: dict[str, re.Pattern[str]] = {
    'Word': re.compile(r"\w+"),
}
RETURNCODE: dict[str, int] = {
    'Failed':  -65,  # noqa E221
    'General': -70,
    'Timeout': -80,
}


class Logger:
    """
    Unified console and persistent file logger for FreshenMac.
    Provides three primary logging methods:
      1. print: string to screen
      2. store: string to log file
      3. print_store: both print and store
    """

    def __init__(
        self,
        *,
        component: str = config.APP_INFO['Name'],
        dry_run: bool = False,
        log_file: Path | None = None,
    ) -> None:
        self.component = component
        self.dry_run = dry_run
        self.target = log_file or get_log_file()

        is_test = 'unittest' in sys.modules and (log_file is None or log_file == get_log_file())
        self.enabled = not (self.dry_run or is_test)

        if self.enabled:
            try:
                self.target.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass  # Best-effort init; _write_line recovers permissions or falls back on first write

    def _disable_logger(self, error: Exception | None = None) -> None:
        """Disables persistent file logging and notifies the user."""
        self.enabled = False
        if error:
            print(f"[util.Logger] Path: {self.target}\n\tLog write failed: {error}")

    def _line_append(self, a_line: str) -> None | Exception:
        """Attempts to append a line to self.target.  Returns None on success, or the Exception on failure."""
        try:
            with open(self.target, 'a', encoding='utf-8') as f:
                f.write(a_line + '\n')
        except Exception as an_exception:
            return an_exception

    def _write_line(self, formatted: str) -> None:
        """Fast-path line write with multi-stage dynamic recovery."""
        if not (an_error := self._line_append(formatted)):
            return

        if isinstance(an_error, PermissionError):
            # Stage 2: Sudo recovery (if credentials available)
            if RunCMD.can_sudo():
                # Stage 2A: Fix permissions once
                RunCMD(['sh', '-c', f"touch '{self.target}' && chmod 666 '{self.target}'"], need_root=True)
                if self._line_append(formatted) is None:
                    return

                # Stage 2B: Sudo line append
                cmd = RunCMD(['tee', '-a', str(self.target)], to_input=formatted + '\n', need_root=True)
                if not cmd.returncode:
                    return

            # Stage 3: User log directory fallback (~/Library/Logs)
            user_target = config.PATHS['Log']['User']
            if self.target != user_target:
                self.target = user_target
                try:
                    self.target.parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass  # Continue to _line_append and Stage 4 (/var/tmp) fallback if mkdir fails

                if self._line_append(formatted) is None:
                    return

            # Stage 4: /var/tmp fallback (persists across reboots)
            tmp_target = Path('/var/tmp') / config.PATHS['Log']['User'].name
            if self.target != tmp_target:
                self.target = tmp_target
                if self._line_append(formatted) is None:
                    return

        # Stage 5: Unrecoverable failure - disable logging
        self._disable_logger(an_error)

    def print_store(
        self,
        message: str,
        component: str | None = None,
    ) -> None:
        """Both prints to screen and stores formatted string to log file."""
        self.printf(message)
        self.store(message, component=component)

    @staticmethod
    def printf(message: str = '') -> None:
        """Outputs string to screen (stdout)."""
        print(message)

    def store(
        self,
        message: str,
        component: str | None = None,
    ) -> None:
        """Stores formatted string to persistent log file."""
        if not self.enabled:
            return

        comp = component or self.component
        timestamp = datetime.now().strftime('%F %T')
        lines = message.splitlines() or [message]
        for line in lines:
            # Don't log empty lines
            if not PATTERN['Word'].search(line):
                continue

            self._write_line(f"[{timestamp}] [{comp}] {line}")


class PlaySound:
    DEFAULT_SOUND: str = '/System/Library/Sounds/Pop.aiff'
    SOUND_DIR: str = '/System/Library/Sounds/'

    def __init__(self, sound: str = 'Ping') -> None:
        self.sound: str = sound
        self.sound_list: list[str] = []
        self.sound = self._normalize_file()

    def __enter__(self) -> PlaySound:
        self.play()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> Literal[False]:
        return False

    def _normalize_file(self) -> str:
        # Add path if no path
        if '/' not in self.sound:
            self.sound = self.SOUND_DIR + self.sound
        if self.valid_file() and self.valid_sound():
            self.sound_list = [self.sound]
            return self.sound

        # Remove extension, if it's there
        a_file_name = os.path.splitext(self.sound)[0]
        # Grab all the matches
        matches: list[str] = glob(f"{a_file_name}*")
        # Check all the matches
        for a_match in matches:
            if self.valid_sound(a_match):
                self.sound_list.append(a_match)
        return choice(self.sound_list) if self.sound_list else self.DEFAULT_SOUND

    def play(self) -> None:
        RunCMD(['afplay', self.sound], interactive=True)

    def valid_file(self, a_file: str | None = None) -> bool:
        return os.path.isfile(a_file or self.sound)

    def valid_sound(self, a_file: str | None = None) -> bool:
        return bool(RunCMD(['afinfo', '-b', a_file or self.sound]))


class PrivilegedCMD:
    debug_vars: dict[str, Any]

    def _sudo_write_pref(self, data: bytes, target_pref: Path) -> bool:
        """Writes preference data to target_pref via sudo cp."""
        tmp_pref = Path('/tmp') / target_pref.name
        tmp_pref.write_bytes(data)
        ok = self.run_privileged(
            ['sh', '-c', f"cp '{tmp_pref}' '{target_pref}' && chmod 644 '{target_pref}'"],
            name_running=f"  ▷ Prefs: {target_pref}",
        )
        tmp_pref.unlink(missing_ok=True)
        return ok

    def run_privileged(
        self,
        cmd_args: list[str],
        tty_timeout: int | float = 120,
        pipe_timeout: int | float = 15,
        *,
        cwd: Path | None = None,
        name_running: str | None = None,
    ) -> bool:
        """Executes a command with root privileges, prompting interactively if in a TTY."""
        is_tty = is_interactive()
        if is_tty and not RunCMD.can_sudo():
            print(
                f"\n[Permission Required] Administrator privileges needed to run:\n"
                f"{name_running or ' '.join(cmd_args)}\n"
                "Prompting for sudo password...\n",
            )
        timeout = tty_timeout if is_tty else pipe_timeout
        return bool(
            RunCMD(
                cmd_args,
                timeout,
                cwd=cwd or Path('/'),
                interactive=is_tty,
                need_root=True,
                **self.debug_vars,
            ),
        )


class RunAppleScript:
    """
    Lightweight executor for AppleScript commands via osascript.
    Executes synchronously by default, or asynchronously when background=True.
    """

    def __init__(
        self,
        script: str | list[str] | tuple[str, ...],
        timeout: int = 0,
        *,
        background: bool = False,
        debug: int = 0,
        debug_limit: int = 0,
    ) -> None:
        self.background = background
        self.debug = debug
        self.debug_limit = debug_limit
        self.error: Exception | None = None
        self.returncode: int = 0
        self.stderr: str = ''
        self.stdout: str = ''
        self.timeout = timeout or None
        if self.debug:
            self.debug_limit = None if int(self.debug_limit) <= 0 else self.debug_limit
        if isinstance(script, (list, tuple)):
            script = str_join(script, '\n')
        self.script = textwrap.dedent(str(script or '')).strip()
        self.run()

    def __bool__(self) -> bool:
        return self.returncode == 0

    def __contains__(self, item: str) -> bool:
        return item in self.stdout

    def __repr__(self) -> str:
        return self.stdout

    def __str__(self) -> str:
        return self.stdout

    @classmethod
    def dialog(
        cls,
        message: str | list[str],
        timeout: int = 0,
        *,
        background: bool = False,
        buttons: list[str] | tuple[str, ...] = ('OK',),
        debug: int = 0,
        debug_limit: int = 0,
        default_button: str | None = None,
        giving_up_after: int = 0,
        icon: str | None = 'caution',
        title: str | None = None,
    ) -> RunAppleScript:
        """Displays a System Events dialog and returns a RunAppleScript instance."""
        btn_str = ', '.join(f'"{b}"' for b in buttons)
        opts = f'buttons {{{btn_str}}}'
        opts += f' default button "{default_button}"' if default_button else ''
        opts += f' giving up after {giving_up_after}' if giving_up_after > 0 else ''
        opts += f' with icon {icon}' if icon else ''
        opts += f' with title "{title}"' if title else ''
        timeout = timeout or (giving_up_after + 10 if giving_up_after else 0)
        if timeout:
            script = (
                f'with timeout of {timeout} seconds\n'
                f'    tell application "System Events"\n'
                f'        activate\n'
                f'        display dialog "{message}" {opts}\n'
                f'    end tell\n'
                f'end timeout'
            )
        else:
            script = f'tell application "System Events"\n    activate\n    display dialog "{message}" {opts}\nend tell'

        return cls(script, timeout, background=background, debug=debug, debug_limit=debug_limit)

    def run(self) -> None:
        if self.debug > 0:
            print(
                "\n─────── RunAppleScript ───────\n"
                f"Command:    {self.script}\n",
            )
        try:
            if self.background:
                subprocess.Popen(['osascript', '-e', self.script], cwd='/')
                return

            result = subprocess.run(
                ['osascript', '-e', self.script],
                capture_output=True,
                cwd='/',
                text=True,
                timeout=self.timeout,
            )
            self.stdout = (result.stdout or '').strip()
            self.stderr = (result.stderr or '').strip()
            self.returncode = result.returncode
        except subprocess.TimeoutExpired as timeout_err:
            self.error = timeout_err
            self.returncode = RETURNCODE['Timeout']
            self.stderr = f"AppleScript timed out after {self.timeout}s"
        except Exception as script_err:
            self.error = script_err
            self.returncode = RETURNCODE['General']
            self.stderr = str(script_err)

        if self.debug > 1:
            limit = self.debug_limit
            print(
                "\n──────── RunAppleScript ────────\n"
                f"Command:     {self.script}\n"
                f"Return Code: {self.returncode}\n"
                f"Output: \n{self.stdout[:limit]}◊\n"
                f"Error: \n{self.stderr[:limit] or str(self.error)[:limit] or 'None '}◊\n"
                "───────────── 🍎︎ ─────────────\n",
            )
        elif self.debug == 1:
            print(f"Return Code: {self.returncode}\n")


class RunCMD:
    """Run a bash command and provide output and error"""

    def __init__(
        self,
        cmd_args: list[str],
        timeout: int | float = 10,
        *,
        cancelable: bool | None = None,
        cwd: Path | None = None,
        debug: int = 0,
        debug_limit: int = 0,
        environ: dict[str, str] | None = None,
        interactive: bool = False,
        need_root: bool = False,
        need_shell: bool = False,
        # shell_cmd: str = '/bin/bash',
        shell_cmd: str = '/bin/zsh',
        spinner: bool | None = None,
        taskpolicy: str | None = None,
        to_input: str | None = None,
    ) -> None:
        """
        :param cancelable: Allow command to be canceled by user (Control^C).
        :param cwd: Current Working Directory; run command from this path
        :param debug: Verbosity/debug level (0=quiet, 1=verbose, 2+=command execution dumps)
        :param interactive: ``True:`` do not capture stdout/stderr to allow interactive TTY prompts
        :param spinner: ``True (or None and timeout >= 30):`` show a terminal spinner during execution
        :param taskpolicy: Limit command: The lowest priority is 'maintenance', then 'background', and 'utility'.
          ``None`` is normal and the highest priority for this option.
        :param to_input: String content to pass to standard input (stdin).
        """
        if cancelable is None:
            cancelable = timeout >= config.TIMEOUT['All']['Minimum']
        self.cancelable = cancelable
        self.cmd_args = cmd_args
        self.cwd = cwd
        self.debug = debug
        self.debug_limit = debug_limit
        self.environ = environ or {}
        self.initial_need_root = need_root
        self.interactive = interactive
        self.need_root = need_root
        self.need_shell = need_shell
        self.permissions_checked = False
        self.returncode = 0
        self.shell_cmd = shell_cmd if need_shell else None
        self.spinner = spinner
        self.stderr = ''
        self.stdout = ''
        self.taskpolicy_cmd = []
        self.timeout = timeout
        self.to_input = to_input
        if self.debug:
            self.debug_limit = None if int(self.debug_limit) <= 0 else self.debug_limit
        if taskpolicy is not None:
            clamp = taskpolicy.strip().lower()
            if clamp in ('maintenance', 'background', 'utility'):
                self.taskpolicy_cmd = ['taskpolicy', '-c', clamp]

        self.run()
        if not self.permissions_checked:
            self._check_permission()
        if self.debug > 1:
            print(
                "\n─────────── RunCMD ───────────\n"
                f"Command:     {self.cmd_args}\n"
                f"Return Code: {self.returncode}\n"
                f"Output: \n{self.limiter(self.stdout)}◊\n"
                f"Error: \n{self.limiter(self.stderr)}◊\n"
                f'''{f" {self.shell_cmd or ''} ":─^30}\n''',
            )
        elif self.debug == 1:
            print(f"Return Code: {self.returncode}\n")

    def __bool__(self) -> bool:
        return self.returncode == 0

    def __contains__(self, item: str) -> bool:
        return item in self.stdout

    def __getitem__(self, item) -> Any:
        return self.stdout.splitlines()[item]

    def __iadd__(self, other: Any) -> RunCMD:  # noqa P37-UNUSED_OKAY
        self.stdout = self.stdout + other
        return self

    def __iter__(self) -> Iterator[str]:
        return iter(self.stdout.splitlines() if self.stdout else [])

    def __len__(self) -> int:
        return len(self.stdout.splitlines())

    def __repr__(self) -> str:
        return self.stdout

    def _check_permission(self) -> None:
        self.permissions_checked = True
        if self.returncode in [13, 126] and not self.need_root:
            self.need_root = True
            self.run()
        elif self.stderr and self.need_root and not self.initial_need_root:
            self.need_root = False
            self.run()

    def _get_output(self, a_subprocess: subprocess.CompletedProcess | subprocess.SubprocessError) -> None:
        if isinstance(a_subprocess, subprocess.CompletedProcess):
            self.stdout = a_subprocess.stdout or ''
            self.stderr = a_subprocess.stderr or ''
            self.returncode = a_subprocess.returncode
            return

        if isinstance(a_subprocess, subprocess.TimeoutExpired):
            self.returncode = RETURNCODE['Timeout']
        else:
            self.returncode = RETURNCODE['General']

    def _prepend(self, argument: str | list[str], a_cmd: list[str] | None = None) -> list[str]:
        """Prepend argument to the command"""
        a_cmd = a_cmd or self.cmd_args
        if isinstance(argument, str):
            argument = [argument]
        if self.need_shell:
            return [' '.join(argument + a_cmd)]

        else:
            return argument + a_cmd

    def _run_cmd(self, run_cmd_args: list[str], popen_env: dict[str, str] | None) -> None:
        cwd = str(self.cwd) if self.cwd else None
        if not cwd:
            try:
                os.getcwd()
            except OSError:
                cwd = '/'
        try:
            result = subprocess.run(
                run_cmd_args,
                capture_output=(not self.interactive),
                cwd=cwd,
                env=popen_env,
                executable=self.shell_cmd,
                input=self.to_input,
                shell=self.need_shell,
                text=True,
                timeout=self.timeout,
            )
            self._get_output(result)
        except subprocess.TimeoutExpired as err_timeout:
            self.stderr = f"Command timed out after {self.timeout}s: {str_join(run_cmd_args)}"
            self._get_output(err_timeout)
        except subprocess.SubprocessError as err_subp:
            self.stderr = f"General error running command: {str_join(run_cmd_args)}"
            self._get_output(err_subp)
        except KeyboardInterrupt:
            if self.cancelable:
                self.returncode = 130
                self.stderr = f"Command canceled by user: {str_join(run_cmd_args)}"
                print(f"\n[Canceled] Skipped by user: {str_join(self.cmd_args)}")
            else:
                raise

        except Exception as err_msg_run:
            self.returncode = RETURNCODE['Failed']
            self.stderr = f"Unable to run command: {err_msg_run}\n\t{run_cmd_args}\n"

    @contextmanager
    def _spinner(self) -> Iterator[Runner | None]:
        should_spin = not self.interactive and self.spinner is not False
        should_spin = should_spin and (self.spinner or self.timeout >= 30)
        if not should_spin:
            yield None

            return

        display_cmd = ' '.join(str_join(self.cmd_args, strip=True).split())  # Seems redundant, removes \n
        with Wave(display_cmd, direction='right', persist=True) as spinner:
            yield spinner

    @classmethod
    def can_sudo(cls, validate: bool = False) -> bool:
        """Checks whether root privileges are available without prompting."""
        if os.geteuid() == 0:
            return True

        if validate:
            return bool(cls(['sudo', '-n', '-v']))

        return bool(cls(['true'], need_root=True))

    @property
    def error(self) -> str:
        return self.stderr.strip()

    def limiter(self, some_text: str, ending: str = '…') -> str:
        if self.debug_limit is None or len(some_text) <= self.debug_limit:
            return some_text

        return f"{some_text[:self.debug_limit - len(ending)]}{ending}"

    def parse_dict(self, delimiter: str = ':') -> dict[str, str]:
        """Make dictionary from stdout"""
        some_dict = {}
        some_keys = {}
        for some_line in self.stdout.splitlines():
            if delimiter in some_line:
                some_split_line = some_line.split(delimiter, 1)
                if self.debug > 1:
                    print(some_split_line)
                try:
                    a_key = some_split_line[0].strip()
                    key_times = some_keys.get(a_key, 0) + 1
                    some_keys[a_key] = key_times
                    # Add a number if duplicate keys
                    if key_times > 1:
                        a_key += f" {key_times:04d}"
                    some_dict[a_key] = some_split_line[1].strip()
                except IndexError as err_ind:
                    print(
                        f'\nThis line cannot be split into Key and Value with "{delimiter}"\n'
                        f'{some_split_line}\n{err_ind}\n',
                    )
        if self.debug > 0:
            print(json.dumps(some_dict, indent=2, ensure_ascii=False))
        return some_dict

    def run(self) -> None:
        popen_env = None
        run_cmd_args = self.cmd_args[:]
        verbose_environ = ''

        if self.need_root and os.geteuid() != 0:
            prefix = ['sudo'] if self.interactive else ['sudo', '-n']
            run_cmd_args = self._prepend(prefix, run_cmd_args)

        if self.taskpolicy_cmd:
            run_cmd_args = self._prepend(self.taskpolicy_cmd, run_cmd_args)

        if self.environ:
            popen_env = {**os.environ, **self.environ}
            if self.debug > 1:
                clean_environ = {}
                for k, v in self.environ.items():
                    clean_environ[k] = f"Sensitive: {bool(v) if 'pass' in k.lower() else v}"
                verbose_environ = f"\ncustom environ: {clean_environ}"
        if self.debug > 0:
            print(
                "\n─────────── RunCMD ───────────\n"
                f"Command: {run_cmd_args}\n"
                f"Root: {self.need_root}{verbose_environ}",
            )
        with self._spinner():
            self._run_cmd(run_cmd_args, popen_env)

    def splitlines(self, clean: bool = False) -> list[str]:
        if clean:
            return [line for x in self.stdout.splitlines() if (line := x.strip())]

        return self.stdout.splitlines()

    @property
    def std_all(self) -> str:
        return '\n'.join([self.stdout, self.stderr]).strip()

    def strip(self) -> str:
        return self.stdout.strip()


class Runner:
    """
    Manages the lifecycle of a daemon background thread with graceful cancellation,
    start condition checking, and context manager support.
    """

    def __init__(
        self,
        target: Callable[..., Any] | None = None,
        *,
        args: tuple[Any, ...] = (),
        condition: Callable[[], bool] | bool = True,
        join_timeout: float = 1.0,
        kwargs: dict[str, Any] | None = None,
    ) -> None:
        self.args = args
        self.condition = condition
        self.join_timeout = join_timeout
        self.kwargs = kwargs
        self.target = target or self._run
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> Runner:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()

    def _can_run(self) -> bool:
        if callable(self.condition):
            return bool(self.condition())

        return bool(self.condition)

    def _run(self) -> None:
        """Default target if not provided; can be overridden by subclasses."""
        pass  # Intentional no-op default hook when no target callable or subclass override is used

    def start(self) -> None:
        if not self._can_run():
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self.target,
            args=self.args,
            kwargs=self.kwargs or {},
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=self.join_timeout)
        self._thread = None


class SudoKeepAlive(Runner):
    """
    Maintains active sudo credentials in the background by periodically
    refreshing the timestamp via 'sudo -n -v' while FreshenMac is executing.
    """

    def __init__(self, interval_seconds: int = 60) -> None:
        self.interval = interval_seconds
        super().__init__(
            condition=True,
            join_timeout=1.0,
            target=self._keepalive,
        )

    @property
    def _can_sudo(self) -> bool:
        return RunCMD.can_sudo()

    def _keepalive(self) -> None:
        while not self._stop_event.wait(self.interval):
            if self._can_sudo:
                RunCMD(['sudo', '-n', '-v'])


@dataclass
class TortimerCreds:
    """
    Console user identity and masked credentials for FileVault and Volume Ownership.
    """
    username: str
    password: str | None = field(default=None, repr=False)

    @classmethod
    def get_console_user(cls) -> str:
        """Returns the active console or sudo username, falling back to /dev/console owner if running as root."""
        user = os.environ.get('SUDO_USER') or getpass.getuser()
        if user == 'root':
            try:
                console_uid = os.stat('/dev/console').st_uid
                console_user = pwd.getpwuid(console_uid).pw_name
                if console_user != 'root':
                    return console_user

            except (KeyError, OSError):
                pass  # Console owner lookup failed; fall through to return current user

        return user

    @classmethod
    def prompt(cls, username: str | None = None) -> TortimerCreds:
        """
        Discovers the console user and prompts for password if running in an interactive terminal.
        Primes sudo credentials via 'sudo -v'.
        """
        user = username or cls.get_console_user()
        password = None

        if is_interactive():
            if not RunCMD.can_sudo(validate=True):
                print("\nAdministrator privileges required for system maintenance.  Priming sudo credentials...")
                RunCMD(['sudo', '-v'], interactive=True, timeout=120)

            if sys.stdin and hasattr(sys.stdin, 'isatty') and sys.stdin.isatty():
                try:
                    password = getpass.getpass(f"Password for {user} (macOS updates / authrestart): ")
                except (EOFError, io.UnsupportedOperation):
                    password = None

        return cls(username=user, password=password)


@total_ordering
@dataclass(eq=False)
class Version:
    """
    Version data container supporting natural ordering.
    Splits version strings into numeric parts and character ordinals.
    """
    parts: tuple[int, ...]
    raw: str = field(compare=False, default='')

    ver_words: ClassVar[dict[str, int]] = {
        'snapshot': -9,  # noqa E221  # Earliest / dev build
        'nightly':  -9,  # noqa E221  # Automated dev build
        'dev':      -9,  # noqa E221  # Explicit dev release
        'alpha':    -8,  # noqa E221  # Early pre-release
        'a':        -8,  # noqa E221  # Alpha alias
        'beta':     -7,  # noqa E221  # Feature-frozen pre-release
        'b':        -7,  # noqa E221  # Beta alias
        'preview':  -7,  # noqa E221  # Public preview / late beta
        'gamma':    -6,  # noqa E221  # Pre-RC stage
        'pre':      -5,  # noqa E221  # Late pre-release
        'rc':       -4,  # noqa E221  # Final candidate before GA
        'v':        1500,  # 'Version'
        'final':    1510,  # Base stable release
        'omega':    1520,  # Greek alias for final
        'post':     1600,  # Immediate packaging/post-release tweak
        'patch':    1700,  # Standard code bug fix
        'pl':       1710,  # Patch-level alias
        'p':        1710,  # Patch/post shorthand
        'sp':       1800,  # Cumulative service pack
    }

    def __bool__(self) -> bool:
        return bool(self.parts)

    def __eq__(self, other: Any) -> bool:
        other = self.parse_other(other)
        return self._key == other._key if isinstance(other, Version) else NotImplemented

    def __ge__(self, other: Any) -> bool:
        other = self.parse_other(other)
        return self._key >= other._key if isinstance(other, Version) else NotImplemented

    def __gt__(self, other: Any) -> bool:
        other = self.parse_other(other)
        return self._key > other._key if isinstance(other, Version) else NotImplemented

    def __hash__(self) -> int:
        return hash(self._key)

    def __le__(self, other: Any) -> bool:
        other = self.parse_other(other)
        return self._key <= other._key if isinstance(other, Version) else NotImplemented

    def __lt__(self, other: Any) -> bool:
        other = self.parse_other(other)
        return self._key < other._key if isinstance(other, Version) else NotImplemented

    def __str__(self) -> str:
        return self.raw or str_join(self.parts, '.')

    @property
    def _key(self) -> tuple[tuple[int, ...], tuple[int, ...]]:
        release: list[int] = []
        tag: list[int] = []
        found_tag = False
        for i in self.parts:
            if not found_tag and 0 <= i < self.ver_words.get('v'):
                release.append(i)
            else:
                found_tag = True
                tag.append(i)
        while len(release) > 1 and release[-1] == 0:
            release.pop()
        t1 = (0,) if not tag or tag == [self.ver_words.get('final')] else tuple(tag)
        return tuple(release), t1

    @staticmethod
    def _make_raw(other: Any) -> str:
        if isinstance(other, str):
            return other.strip()

        if isinstance(other, (Version, int, float)):
            return str(other).strip()

        if isinstance(other, (list, tuple)):
            return str_join(other, '.', skip_none=True, strip=True)

        if other is None:
            return '0'

        return ''

    @classmethod
    def parse(cls, v_str: Any) -> Version:
        has_letters = False
        raw = cls._make_raw(v_str)
        cleaned = re.sub(r'^[vV](?=\d)', '', raw)
        tokens = re.findall(r'\d+|[a-zA-Z]+', cleaned)
        work_list = []
        ver: list[int] = []
        for i in tokens:
            try:
                work_list.append(int(i))
            except ValueError:  # We don't have a number
                has_letters = True
                work_list.append(str(i))
        if has_letters:
            max_j = len(work_list) - 1
            for j in range(len(work_list)):
                chars = work_list[j]
                if isinstance(chars, int):
                    ver.append(chars)
                    continue

                chars = str(chars)
                check_value = None
                if (j < max_j and isinstance(work_list[j + 1], int)) or (j == max_j and len(chars) > 1):
                    check_value = cls.ver_words.get(chars.lower())
                if check_value:
                    ver.append(check_value)
                else:
                    ver.extend([-1 * ord(x) for x in chars])
        else:
            ver = work_list
        return cls(parts=tuple(ver), raw=raw)

    def parse_other(self, other: Any) -> Version | None:
        if isinstance(other, Version):
            return other

        if isinstance(other, (int, float, list, str, tuple)) or other is None:
            return self.parse(other)

        return None


class Wave(Runner):
    """
    Terminal spinner using curved arc wave animation for long-running operations.
    """

    ANIMATION: str = ' ⢀⣀⣠⣴⣶⣾⣿⡿⠿⠟⠋⠉⠁  ⠈⠉⠙⠻⠿⢿⣿⣷⣶⣦⣄⣀ '
    ANIMATION_FILL: str = ' '
    DELAY: float = 0.1
    WIDTH: int = 3

    def __init__(
        self,
        message: str | None = None,
        *,
        banner: bool = False,
        direction: str = 'left',
        force: bool = False,
        persist: bool = False,
        static_msg: str = 'Running',
        stream: IO | None = None,
    ) -> None:
        self.banner = banner
        self.direction = direction[0].lower()
        self.force = force
        self.persist = persist
        self.static_msg = static_msg
        self.stream = stream or sys.stdout
        self.message = self._make_message(message or '')
        self.direction_function: Callable[[str, int], str] = getattr(
            self, f"_undulate_{self.direction}", self._undulate_r,
        )
        super().__init__(
            condition=self._can_start,
            join_timeout=0.5,
            target=self._undulate,
        )

    def _can_start(self) -> bool:
        return self.force or is_interactive(self.stream)

    def _end_frame(self) -> str:
        last_frame = f"{datetime.now().strftime('%H%M'):{self.ANIMATION_FILL}^{self.WIDTH + 3}}"
        return f"{last_frame}{self.message}"

    def _make_banner(self, a_msg: str = '') -> str:
        columns = get_terminal_size(fallback=(80, 24)).columns - (self.WIDTH + 3)
        display_list = a_msg.splitlines()
        return_list = []
        for i in display_list:
            return_list.append(textwrap.fill(i, width=columns))
        return '\n'.join(return_list)

    def _make_message(self, a_msg: str = '') -> str:
        if self.banner:
            return self._make_banner(a_msg)

        display_cmd = repr(a_msg)[1:-1]
        if display_cmd.startswith('taskpolicy'):
            display_cmd = ' '.join(display_cmd.split()[3:])
            self.static_msg += ' at lower priority'
        self.static_msg += ': '
        columns = get_terminal_size(fallback=(80, 24)).columns - (len(self.static_msg) + self.WIDTH + 14)
        if len(display_cmd) > columns:
            display_cmd = display_cmd[:columns - 3] + '...'
        else:
            display_cmd += ' ' * (columns - len(display_cmd))
        return f"{self.static_msg}{display_cmd} {datetime.now().strftime('%d/%H%M')}"

    def _print_line(self, some_text: str) -> None:
        self.stream.write(f"\r{some_text}")
        self.stream.flush()

    def _undulate(self) -> None:
        # Wait before showing anything
        if not self.banner and self._stop_event.wait(0.25):
            return

        frame_index = 0
        num_animation_frames = len(self.ANIMATION)
        frame = ' ' * self.WIDTH
        while not self._stop_event.is_set():
            # Make next frame
            frame = self.direction_function(a_frame=frame, index_num=frame_index)  # noqa  # PyArgumentList
            # Print frame
            self._print_line(f" {frame}  {self.message}")
            frame_index = (frame_index + 1) % num_animation_frames
            self._stop_event.wait(self.DELAY)

        # Finished with animation
        if self.persist or self.banner:
            self._print_line(f"{self._end_frame()}\n")
        else:
            self._print_line('\x1b[K')

    def _undulate_l(self, a_frame: str, index_num: int) -> str:
        return (a_frame + self.ANIMATION[index_num])[-self.WIDTH:]  # Left <- R

    def _undulate_r(self, a_frame: str, index_num: int) -> str:
        return (self.ANIMATION[-index_num] + a_frame)[:self.WIDTH]  # L -> Right


''' Functions '''


def calc_download_sec(
    size_mb: float,
    download_type: str = 'Software Update',
    *,
    fallback: int = 0,
    speed_mbps: float = 0.0,
) -> int:
    """
    Calculates dynamic download timeout (seconds) from package size (MB) and speed (Mbps).
    Uses config.TIMEOUT for base overhead and unknown-size fallback by download_type:
    'App Store', 'Homebrew', 'Software Update', or 'macOS'.
    """
    is_macos = download_type.lower() == 'macos'
    section = 'Software Update' if is_macos else download_type
    overhead_key = 'OS Base Overhead' if is_macos else 'Base Overhead'
    fallback_key = {'App Store': 'Unknown Size', 'Homebrew': 'Cask'}.get(section, 'Default')

    base_overhead = config.TIMEOUT[section][overhead_key]
    default_timeout = fallback or config.TIMEOUT[section][fallback_key]
    if size_mb <= 0.0:
        return max(default_timeout, base_overhead) if is_macos else default_timeout

    speed = speed_mbps or config.DEFAULTS['download-speed']
    rate_mb_per_sec = max(0.1, min(config.DEFAULTS['download-speed-max'], speed) / 8.0)
    buffered_download_sec = (size_mb / rate_mb_per_sec) * (1.0 + config.DEFAULTS['download-speed-buffer'])
    calculated = int(base_overhead + buffered_download_sec)
    return max(default_timeout, calculated) if is_macos else calculated


def get_log_file() -> Path:
    """Returns the writable FreshenMac log path (Homebrew var/log or ~/Library/Logs)."""
    sys_log = get_system_log_file()
    if sys_log.exists():
        if os.access(sys_log, os.W_OK):
            return sys_log

    elif os.access(sys_log.parent, os.W_OK):
        return sys_log

    return config.PATHS['Log']['User']


def get_running_gui_apps(debug_vars: dict | None = None) -> set[str]:
    """Fetches all non-background GUI process names once using System Events with fallback."""
    try:
        gui_cmd = RunAppleScript(
            'tell application "System Events" to get name of every process whose background only is false',
            **(debug_vars or {}),
        )
        if gui_cmd and gui_cmd.stdout:
            return {name.strip().lower() for name in gui_cmd.stdout.split(',') if name.strip()}

    except Exception:
        pass  # Fallback to empty set if System Events query fails

    return set()


def get_system_log_file() -> Path:
    """Returns the preferred Homebrew system log path for this Mac's architecture."""
    default_path = config.PATHS['Log']['arm64']
    a_path = config.PATHS['Log'].get(platform.machine())
    if not a_path:
        print(f"CPU type {platform.machine()} not in {list(config.PATHS['Log'])}.  Using {default_path}")
    return a_path or default_path


def is_app_running(
    app_name: str,
    debug_vars: dict | None = None,
    *,
    running_gui_apps: set[str] | None = None,
) -> bool:
    """Checks if an application is currently running on the system."""
    debug_vars = debug_vars or {}
    if RunCMD(['pgrep', '-f', f"{app_name}.app"], **debug_vars):
        return True

    if RunCMD(['pgrep', '-x', app_name], **debug_vars):
        return True

    if running_gui_apps is not None:
        return app_name.lower() in running_gui_apps

    gui_apps = get_running_gui_apps(debug_vars)
    return app_name.lower() in gui_apps


def is_interactive(stream: IO | None = sys.stdin) -> bool:
    return bool(stream and stream.isatty())


def parse_version(version: Any) -> Version:
    return Version.parse(version)


def qty_string(quantity: int, unit: str, singular: str = '', plural: str = '', plural_suffix: str = 's') -> str:
    if not any([singular, plural]):
        return f"{quantity} {unit}{plural_suffix if quantity != 1 else ''}"

    if quantity == 1:
        return f"1 {singular or unit}"

    elif plural:
        return f"{quantity} {plural}"

    else:
        return f"{quantity} {unit}{plural_suffix}"


def str_join(
    a_list: Iterable[Any],
    joiner: str = ' ',
    *,
    skip_none: bool = False,
    strip: bool = False,
) -> str:
    if skip_none:
        a_list = [n for n in a_list if n is not None]
    a_list = [str(x) for x in a_list]
    if strip:
        a_list = [s.strip() for s in a_list]

    return joiner.join(a_list)
