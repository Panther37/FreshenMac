"""
Configuration settings, path definitions, and operational thresholds for FreshenMac.
"""

from pathlib import Path
from typing import Any

# Program Metadata
APP_INFO: dict[str, str] = {
    'Author':      'Matt Logan',
    'Description': 'Updates macOS operating system, App store, and homebrew',
    'Email':       'matt@panther37.com',
    'Name':        'FreshenMac',
    'Version':     '2.5.0',
}

# Debug & Execution Limits
DEFAULTS: dict[str, Any] = {
    'arrow':                 '═▷',
    'debug-limit':           10000,
    'download-speed':        5.0,  # Default: 5 Mbps (Slow DSL / Rural / Hotspot)
    'download-speed-buffer': 0.25,  # 25% safety buffer on calculated download times
    'download-speed-max':    200.0,  # Cap assumed server throughput at 200 Mbps (25 MB/s)
    'no-mas':                ['408981381', 'iPhoto'],  # Skip these App Store Updates
    'plist':                 f"com.panther37.{APP_INFO['Name']}",
    'schedule':              {  # noqa: P37-SORT_CRON
        'Minute':  0,
        'Hour':    2,
        'Weekday': 0,
    },
    'upgrade-macos':         False,  # Major macOS versions should be done manually, change at own risk
}

# Module build number
FILE_BUILD = 20261226

# Idle Thresholds (seconds)
IDLE_THRESHOLD: dict[str, int] = {
    'Minutes':        60,
    'Reboot Wait':    120,
    'Uptime in Days': 30,
}
IDLE_THRESHOLD['Seconds'] = IDLE_THRESHOLD['Minutes'] * 60

# Filesystem Paths
PATHS: dict[str, dict[str, Any]] = {
    'Log':    {
        'arm64':  Path(f"/opt/homebrew/var/log/{APP_INFO['Name']}.log"),
        'User':   Path.home() / 'Library/Logs' / f"{APP_INFO['Name']}.log",
        'x86_64': Path(f"/usr/local/var/log/{APP_INFO['Name']}.log"),
    },
    'Prefs':  {
        'Default': Path(f"/Library/Preferences/{DEFAULTS['plist']}.plist"),
        'User':    Path.home() / 'Library/Preferences' / f"{DEFAULTS['plist']}.plist",
    },
    'Script': {
        'Source': Path(__file__).resolve().parent.parent / 'FreshenMac.py',
        'Target': [
            Path('/opt/homebrew/bin/freshenmac'),
            Path('/usr/local/bin/freshenmac'),
        ],
    },
}

# Timeout Values (in seconds)
TIMEOUT: dict[str, dict[str, int]] = {
    'All':             {
        'Maximum': 10800,  # max(list(x for k, v in TIMEOUT.items() if k != 'All' for x in v.values()))
        'Minimum': 300,  # min(list(x for k, v in TIMEOUT.items() if k != 'All' for x in v.values()))
    },
    'App Store':       {
        'Base Overhead': 300,  # (5 minutes) Baseline buffer for authentication, licensing, and package verification
        'Unknown Size':  1800,  # (30 minutes) Fallback timeout when download size cannot be retrieved
    },
    'Homebrew':        {
        'Base Overhead': 300,  # (5 minutes) Baseline buffer for environment setup, licensing, and post-install
        'Cask':          1800,  # (30 minutes) Fallback timeout for cask downloads and installations
        'CMake Build':   10800,  # (3 hours) Dedicated compile timeout for source packages requiring cmake
        'Formula':       1800,  # (30 minutes) Timeout for standard pre-compiled bottle upgrades
    },
    'Software Update': {
        'Base Overhead':    300,
        # (5 minutes) Baseline buffer for catalog check, authentication, and package verification
        'Default':          1800,  # (30 minutes) Fallback timeout when download size cannot be retrieved
        'OS Base Overhead': 1800,  # (30 minutes) Baseline buffer for macOS download preparation and staging
    },
}
