#!/usr/bin/env python3
"""
Preview FreshenMac dialog prompt
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running directly from any directory without setting PYTHONPATH
SRC_DIR = Path(__file__).resolve().parent.parent / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from freshenmac import config, util  # noqa: E402


def build_input() -> dict:
    """Make the input for the dialog command"""

    '''Variables here'''
    debug_choice: str = 'trace'
    snoozes_left: int = 1
    reason: str = 'blarg'
    uptime_days: int | float = 3.24

    some_dialog: str = (
        f"The computer has been up for {uptime_days:.2f} days.\n\n"
        f"{reason}\n\n"
        f"{util.qty_string(snoozes_left, 'Minute')} for {config.IDLE_THRESHOLD['Minutes']} "
        "minutes available."
    )
    some_buttons: tuple = ('Snooze', 'Restart in 5 Min', 'Restart Now')
    default_button: int = 0
    remaining_until_idle: int = 60
    icon_choice: int = 0
    '''/Variables here'''

    '''Constants'''
    icon_list = ['caution', 'stop']
    debug_vars_dict = {
        'normal': {'debug': 0, 'debug_limit': 0},
        'trace':  {'debug': 9, 'debug_limit': -1},
    }
    '''/Constants'''

    # Input Dictionary
    input_dict = {
        'message':         some_dialog,
        'buttons':         some_buttons,
        'default_button':  some_buttons[default_button],
        'giving_up_after': remaining_until_idle,
        'icon':            icon_list[icon_choice],
        **debug_vars_dict[debug_choice],
    }
    return input_dict


def main():

    some_input = build_input()
    dialog_cmd = util.RunAppleScript.dialog(**some_input)
    print(dialog_cmd)


if __name__ == '__main__':
    main()
