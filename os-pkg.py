#!/usr/bin/env python3
# os-pkg.py - package manager (frontend for pacman) v26.12-alpha
# https://github.com/pcpropalo/os-pkg
# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2026 pcpropalo
# Developed with AI tools
# deps: python-gobject gtk3 vte3 pacman; optionally paru|yay|pikaur expac pacman-contrib
# Usage: ./os-pkg.py [gui|update|maintain|rollback|selfcheck] [--flag FLAG] [PACKAGE.pkg.tar.zst]


import collections
import codecs
import ctypes
import ctypes.util
import fcntl
import fnmatch
import functools
import glob
import json
import os
import pty
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Vte', '2.91')
    from gi.repository import Gtk, Gdk, GLib, Pango, Vte
    GTK_OK = True
except Exception:
    GTK_OK = False

    class _NoGtkMeta(type):
        def __getattr__(cls, name):
            return _NoGtk

    class _NoGtk(metaclass=_NoGtkMeta):
        """Stub: lets the module import without GTK (CLI mode)."""

        def __init__(self, *_a, **_k):
            raise OSError('GTK 3 is not available')

        def __getattr__(self, name):
            return _NoGtk

    Gtk = _NoGtk
    Gdk = _NoGtk
    GLib = _NoGtk
    Pango = _NoGtk
    Vte = _NoGtk

try:
    gi.require_version('GLibUnix', '2.0')  # without this — PyGIWarning to stderr
    from gi.repository import GLibUnix
except Exception:
    GLibUnix = None

APP = 'os-pkg'

# ---------------- configuration ----------------

# Forbid running as root: True — blocking enabled, False — allow running as root.
BLOCK_ROOT = True

# Relative sizes: window — fraction of the monitor, panels and elements — fraction of the window width.
WIN_W_FRAC = 0.80    # window width, fraction of monitor width
WIN_H_FRAC = 0.80    # window height, fraction of monitor height
LIST_W_FRAC = 0.50   # left panel (package list), fraction of window width
PKG_COL_FRAC = 0.20  # package-name column width, fraction of window width
SEARCH_FRAC = 0.20   # search field width, fraction of window width

# Console: by default the look and font come from the system GTK theme, with no custom palette.
NO_COLOR = False      # True — colors from the system; False — the TERM_* palette below
TERM_FONT = ''       # Pango font; '' — system monospace

TERM_COLS = 80       # terminal width before the first measurement, characters
TERM_COLS_MIN = 20
TERM_COLS_MAX = 240
LOG_SCROLLBACK = 5000  # scrollback buffer lines

# Non-blocking output: a tick drains the queue; between ticks the main loop stays free.
LOG_DRAIN_MS = 40            # tick period, ms
LOG_DRAIN_MAX_BYTES = 32768  # max text fed to the terminal per tick
LOG_POLL_MS = 400            # activity-line poll period, ms

# Palette for NO_COLOR = False — from os-pty.py.
TERM_BG_COLOR = '#2C2C2C'
TERM_FG_COLOR = '#dbdbdb'
TERM_CURSOR_COLOR = '#FF1744'
TERM_BOLD_COLOR = '#FFC400'
TERM_HIGHLIGHT_FG = '#151515'
TERM_HIGHLIGHT_BG = '#FFC400'
TERM_PALETTE = (
    '#151515', '#EF5350', '#66BB6A', '#D4E157',
    '#42A5F5', '#7E57C2', '#26C6DA', '#dbdbdb',
    '#BDBDBD', '#FF1744', '#9CCC65', '#FFEE58',
    '#29B6F6', '#AB47BC', '#26C6DA', '#EDEDEB',
)

CACHE_DIR = os.path.join(
    os.path.expanduser(os.environ.get('XDG_CACHE_HOME') or '~/.cache'), 'os-pkg')
HIST_PATH = os.path.join(CACHE_DIR, 'history.jsonl')
SUBENV = dict(os.environ, LC_ALL='C', LANG='C')
PTYENV = dict(SUBENV, TERM='xterm-256color')
PKGNAME_RE = re.compile(r'^[A-Za-z0-9@._+][A-Za-z0-9@._+:-]*$')
LOG_RE = re.compile(r'^\[([^\]]+)\]\s+\[[^\]]+\]\s+(installed|removed|upgraded|downgraded)\s+(\S+)\s+(\([^)]*\))\s*$')
CACHE_FILE_RE = re.compile(r'^(.+)-([0-9][0-9a-z._-]*)-[^-]+-[^-]+\.pkg\.tar\.(zst|xz)$')
HELPER_ORDER = ('pikaur', 'yay', 'paru') # AUR helper priority: the first one found is used;
OPTIONAL_TOOLS = ('pacdiff', 'expac', 'curl')
AUR_RPC = 'https://aur.archlinux.org/rpc/'
NET_PROBE_URL = 'https://archlinux.org'

FIELD_LABELS = {
    'Description': 'Description', 'URL': 'URL', 'Licenses': 'Licenses', 'Group(s)': 'Groups',
    'Groups': 'Groups', 'Provides': 'Provides', 'Depends On': 'Depends on',
    'Optional Deps': 'Optional deps', 'Required By': 'Required by',
    'Conflicts With': 'Conflicts', 'Replaces': 'Replaces', 'Install Reason': 'Install reason',
    'Installed Size': 'Installed size', 'Download Size': 'Download size',
    'Packager': 'Packager', 'Build Date': 'Build date', 'Install Date': 'Install date', 'Votes': 'Votes',
    'Popularity': 'Popularity', 'Maintainer': 'Maintainer', 'Out-of-date': 'Out-of-date',
    'Last Modified': 'Last modified', 'Version': 'Version',
}
FIELDS_LOCAL = ('Description', 'URL', 'Licenses', 'Group(s)', 'Provides', 'Depends On',
                'Optional Deps', 'Required By', 'Conflicts With', 'Replaces',
                'Install Reason', 'Installed Size', 'Packager', 'Build Date', 'Install Date')
FIELDS_SYNC = ('Description', 'URL', 'Licenses', 'Group(s)', 'Provides', 'Depends On',
               'Optional Deps', 'Conflicts With', 'Replaces', 'Download Size',
               'Installed Size', 'Packager', 'Build Date')
FIELDS_AUR = ('Description', 'URL', 'Licenses', 'Depends On', 'Votes', 'Popularity',
              'Maintainer', 'Out-of-date', 'Last Modified')


class OsPkgError(Exception):
    pass


class MissingToolError(OsPkgError):
    pass


class PacmanError(OsPkgError):
    pass


class NetworkError(OsPkgError):
    pass


class Ops:
    busy = threading.Lock()
    current = None
    abort = threading.Event()
    input = False


# ---------------- basic utilities ----------------

def run(argv, timeout=60, check=False):
    try:
        p = subprocess.run(argv, env=SUBENV, text=True, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, '', str(exc)
    if check and p.returncode != 0:
        tail = (p.stderr or p.stdout or '')[-400:].strip()
        raise PacmanError(f"{' '.join(argv)}: code {p.returncode}\n{tail}")
    return p.returncode, p.stdout or '', p.stderr or ''


def human_size(nbytes):
    value = float(nbytes)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if value < 1024 or unit == 'TiB':
            return f'{value:.1f} {unit}' if unit != 'B' else f'{int(value)} B'
        value /= 1024


def fmt_pacman_date(text):
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
              'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    match = re.match(r'[A-Za-z]{3}\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{2}:\d{2}):\d{2}\s+(\d{4})',
                     text.strip())
    if match and match.group(1) in months:
        return (f'{match.group(4)}-{months.index(match.group(1)) + 1:02d}-'
                f'{int(match.group(2)):02d}_{match.group(3)}')
    return text


def dedupe(items):
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def ver_sort_key(version):
    key = []
    for part in re.split(r'([0-9]+)', version):
        if part:
            key.append((0, int(part)) if part.isdigit() else (1, part))
    return tuple(key)


try:
    _ALPM = ctypes.CDLL(ctypes.util.find_library('alpm') or 'libalpm.so')
    _ALPM.alpm_pkg_vercmp.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    _ALPM.alpm_pkg_vercmp.restype = ctypes.c_int
except Exception:
    _ALPM = None


def vercmp(left, right):
    if _ALPM is not None:
        return _ALPM.alpm_pkg_vercmp(str(left).encode(), str(right).encode())
    left_key, right_key = ver_sort_key(left), ver_sort_key(right)
    return (left_key > right_key) - (left_key < right_key)


def read_log_tail(path, max_bytes=8 * 1024 * 1024):
    size = os.path.getsize(path)
    with open(path, 'rb') as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            fh.readline()
        return fh.read().decode('utf-8', errors='replace')


def split_lines(text):
    return [line.rstrip('\r') for line in text.splitlines() if line.strip()]


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------- environment and configuration ----------------

class Config:
    def __init__(self):
        self.win_w_frac = WIN_W_FRAC
        self.win_h_frac = WIN_H_FRAC
        self.list_frac = LIST_W_FRAC
        self.pkg_col_frac = PKG_COL_FRAC
        self.search_frac = SEARCH_FRAC
        self.search_debounce_ms = 250
        self.extra_flags = []
        self.block_root = BLOCK_ROOT
        self.helper_priority = list(HELPER_ORDER)
        self.auto_sync = True


class AppState:
    def __init__(self):
        self.conf = Config()
        self.env = {'pacman': '', 'helper': '', 'has': set()}
        self.installed_map = {}
        self.repo_list = []
        self.groups = {}
        self.query_text = ''
        self.main = None
        self.mode = 'gui'
        self.installed_desc = {}
        self.repo_desc = {}


state = AppState()


def detect_environment():
    pacman = shutil.which('pacman') or ''
    priority = state.conf.helper_priority or list(HELPER_ORDER)
    helper = next((h for h in priority if shutil.which(h)), '')
    override = os.environ.get('OS_PKG_HELPER', '')
    if override:
        helper = override if shutil.which(override) else helper
    has = {tool for tool in OPTIONAL_TOOLS if shutil.which(tool)}
    return {'pacman': pacman, 'helper': helper, 'has': has}


def has_tool(name):
    return name in state.env.get('has', set())


_PACMAN_CONF_CACHE = {}


def pacman_conf(key):
    if key in _PACMAN_CONF_CACHE:
        return _PACMAN_CONF_CACHE[key]
    rc, out, err = run(['pacman-conf', key], timeout=10)
    values = [line.strip() for line in out.splitlines() if line.strip()] if rc == 0 else []
    _PACMAN_CONF_CACHE[key] = values
    return values


_REPO_ORDER_CACHE = None


def repo_order():
    """Repository order from /etc/pacman.conf — for sorting by source."""
    global _REPO_ORDER_CACHE
    if _REPO_ORDER_CACHE is not None:
        return _REPO_ORDER_CACHE
    order = []
    rc, out, _ = run(['pacman-conf', '--repo-list'], timeout=10)
    if rc == 0:
        order = [line.strip() for line in out.splitlines() if line.strip()]
    if not order:
        try:
            with open('/etc/pacman.conf', encoding='utf-8', errors='replace') as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line.startswith('[') or not line.endswith(']'):
                        continue
                    name = line[1:-1].strip()
                    if name and name != 'options' and name not in order:
                        order.append(name)
        except OSError:
            pass
    _REPO_ORDER_CACHE = order
    return order


def cache_dir():
    return (pacman_conf('CacheDir') or ['/var/cache/pacman/pkg/'])[0]


def db_path():
    return (pacman_conf('DBPath') or ['/var/lib/pacman/'])[0]


def log_file():
    return (pacman_conf('LogFile') or ['/var/log/pacman.log'])[0]


def sudo_ready():
    if not shutil.which('sudo'):
        return False
    return run(['sudo', '-n', 'true'], timeout=10)[0] == 0


def startup_guards():
    problems = []
    if os.geteuid() == 0 and state.conf.block_root:
        problems.append('os-pkg must not be run as root (BLOCK_ROOT). Run it as '
                        'a normal user with sudo configured — the script never '
                        'asks for passwords.')
    if not state.env.get('pacman'):
        problems.append('pacman not found — is this not an Arch system?')
        return problems
    core_db = os.path.join(db_path(), 'sync', 'core.db')
    if not os.path.exists(core_db):
        problems.append('The repository database is empty (no core.db) — run a full update '
                        '(in GUI: "Update system", in CLI: ./os-pkg.py update); on error '
                        'check the mirrors in /etc/pacman.d/mirrorlist.')
    return problems


# ---------------- package queries ----------------

def installed_map():
    rc, out, _ = run(['pacman', '-Q'], timeout=30)
    if rc != 0:
        return {}
    versions = {}
    for line in out.splitlines():
        name, _, ver = line.partition(' ')
        if name:
            versions[name] = ver
    explicit = set(run(['pacman', '-Qqe'], timeout=30)[1].split())
    foreign = set(run(['pacman', '-Qqm'], timeout=30)[1].split())
    result = {}
    for name, ver in versions.items():
        if name in foreign:
            reason = 'foreign'
        elif name in explicit:
            reason = 'explicit'
        else:
            reason = 'dep'
        result[name] = (ver, reason)
    return result


def repo_list():
    rc, out, err = run(['pacman', '-Sl', '--color=never'], timeout=120)
    if rc != 0:
        raise PacmanError(f'pacman -Sl: {err.strip() or rc}')
    pkgs = []
    for line in out.splitlines():
        parts = line.split(' ', 3)
        if len(parts) >= 3:
            pkgs.append({'name': parts[1], 'version': parts[2], 'repo': parts[0],
                         'desc': '', 'installed_version': '', 'reason': ''})
    return pkgs


def groups():
    rc, out, _ = run(['pacman', '-Sgg'], timeout=60)
    result = {}
    if rc != 0:
        return result
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2:
            result.setdefault(parts[0], []).append(parts[1])
    return result


def parse_pacman_info(text):
    info, key = {}, ''
    for raw in text.splitlines():
        if not raw.strip():
            key = ''
            continue
        if raw[0] in ' \t' and key:
            info[key] += '\n' + raw.strip()
        elif ':' in raw:
            key, _, value = raw.partition(':')
            key = key.strip()
            value = value.strip()
            info[key] = '' if value == 'None' else value
    return info


def package_info(name, is_aur=False):
    if is_aur:
        try:
            rows = aur_info([name])
            row = rows.get(name, {})
            if row:
                return ({
                    'Name': row.get('Name', name), 'Version': row.get('Version', ''),
                    'Description': row.get('Description') or '',
                    'URL': row.get('URL') or '',
                    'Licenses': '  '.join(row.get('License') or []),
                    'Depends On': '  '.join(row.get('Depends') or []),
                    'Optional Deps': '\n'.join(row.get('OptDepends') or []),
                    'Votes': str(row.get('NumVotes', 0)),
                    'Popularity': str(row.get('Popularity', '')),
                    'Maintainer': row.get('Maintainer') or '(unmaintained)',
                    'Out-of-date': time.strftime('%Y-%m-%d', time.localtime(row['OutOfDate']))
                    if row.get('OutOfDate') else 'no',
                    'Last Modified': time.strftime('%Y-%m-%d', time.localtime(row['LastModified']))
                    if row.get('LastModified') else '',
                }, name in state.installed_map)
        except NetworkError:
            pass
    rc, out, _ = run(['pacman', '-Qi', name], timeout=30)
    if rc == 0:
        return parse_pacman_info(out), True
    rc, out, _ = run(['pacman', '-Si', name], timeout=30)
    return parse_pacman_info(out), False


def pkg_by_name(name):
    version, reason = state.installed_map.get(name, ('', ''))
    if version:
        return {'name': name, 'version': version,
                'repo': 'aur' if reason == 'foreign' else 'local'}
    match = next((pkg for pkg in state.repo_list if pkg['name'] == name), None)
    if match:
        return dict(match)
    return {'name': name, 'version': '', 'repo': 'aur'}


def aur_rpc(params, retry=True):
    url = AUR_RPC + '?' + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={'User-Agent': APP})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        if retry and exc.code in (429, 500, 502, 503, 504):
            time.sleep(3)
            return aur_rpc(params, retry=False)
        raise NetworkError(f'AUR RPC unavailable: HTTP {exc.code}') from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout, ValueError) as exc:
        raise NetworkError(f'AUR RPC unavailable: {exc}') from exc
    if data.get('type') == 'error':
        raise NetworkError(f"AUR RPC: {data.get('error')}")
    return data.get('results', [])


def aur_search(term):
    if len(term) < 2:
        return []
    rows = aur_rpc({'v': '5', 'type': 'search', 'arg': term, 'by': 'name-desc'})
    return [{'name': r.get('Name', ''), 'version': r.get('Version', ''), 'repo': 'aur',
             'desc': r.get('Description') or '', 'votes': to_int(r.get('NumVotes')),
             'maintainer': r.get('Maintainer') or '',
             'out_of_date': r.get('OutOfDate') is not None,
             'installed_version': '', 'reason': ''} for r in rows[:500]]


def aur_info(names):
    result = {}
    for i in range(0, len(names), 200):
        chunk = names[i:i + 200]
        for row in aur_rpc({'v': '5', 'type': 'info', 'arg[]': chunk}, retry=True):
            result[row.get('Name', '')] = row
    return result


def repo_descriptions():
    if not has_tool('expac'):
        return {}
    rc, out, _ = run(['expac', '-S', '%n\t%d'], timeout=120)
    if rc != 0:
        return {}
    result = {}
    for line in out.splitlines():
        name, _, desc = line.partition('\t')
        if name:
            result[name] = desc
    return result


def installed_descriptions():
    if not has_tool('expac'):
        return {}
    rc, out, _ = run(['expac', '-Q', '%n\t%d'], timeout=120)
    if rc != 0:
        return {}
    result = {}
    for line in out.splitlines():
        name, _, desc = line.partition('\t')
        if name:
            result[name] = desc
    return result


def installed_sizes():
    if not has_tool('expac'):
        raise MissingToolError('expac (package: expac)')
    rc, out, _ = run(['expac', '-H', 'M', '-Q', '%m\t%n'], timeout=120)
    if rc != 0:
        return {}
    result = {}
    for line in out.splitlines():
        size, _, name = line.partition('\t')
        try:
            result[name.strip()] = int(float(size.split()[0]) * 1024 * 1024)
        except (ValueError, IndexError):
            pass
    return result


def package_files(name):
    rc, out, _ = run(['pacman', '-Ql', name], timeout=60)
    if rc == 0:
        files = []
        for line in out.splitlines():
            parts = line.split(' ', 1)
            if len(parts) == 2 and not parts[1].endswith('/'):
                files.append(parts[1])
        return files, True
    rc, out, _ = run(['pacman', '-Fl', '--machinereadable', name], timeout=120)
    if rc != 0:
        return [], False
    files = []
    for line in out.splitlines():
        parts = line.split('\x00')
        if len(parts) >= 4 and not parts[3].endswith('/'):
            files.append(parts[3])
    return files, False


PKG_MAGIC = (
    b'\x28\xb5\x2f\xfd',   # zstd
    b'\xfd7zXZ\x00',        # xz
    b'\x1f\x8b',            # gzip (very old packages)
)


def file_owner_query(path):
    """File owner via pacman -Qo: (package, version, path) or (None, error)."""
    query = os.path.expanduser(str(path).strip())
    if not query:
        return None, 'specify a file path'
    if not query.startswith('/'):
        query = os.path.abspath(query)
    rc, out, err = run(['pacman', '-Qo', query], timeout=30)
    if rc != 0:
        message = (err or out).strip() or f'pacman -Qo: code {rc}'
        return None, message
    line = out.strip().splitlines()[0] if out.strip() else ''
    match = re.match(r'(.+) is owned by (\S+)(?:\s+(\S+))?\s*$', line)
    if not match:
        return None, f'unexpected pacman -Qo output: {line}'
    return (match.group(2), match.group(3) or '', match.group(1)), ''


def broken_cache_files(limit_scan=4000):
    """Broken archives in the pacman cache: empty or not compressed packages."""
    directory = cache_dir()
    broken = []
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return broken
    scanned = 0
    for entry in entries:
        if '.pkg.tar.' not in entry or entry.endswith('.sig'):
            continue
        path = os.path.join(directory, entry)
        scanned += 1
        if scanned > limit_scan:
            break
        try:
            if os.path.getsize(path) == 0:
                broken.append(path)
                continue
            with open(path, 'rb') as fh:
                magic = fh.read(6)
        except OSError:
            continue
        if not any(magic.startswith(m) for m in PKG_MAGIC):
            broken.append(path)
    return broken


# ---------------- PTY runner ----------------
class PtyRunner:
    def __init__(self, argv, on_text=None, on_done=None, env=None, columns=TERM_COLS,
                 read=True):
        self.on_text = on_text
        self.on_done = on_done
        self.env = env or PTYENV
        self._aborted = False
        self._kill_timer = None
        self._read = read
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self._master, slave = pty.openpty()
        self._rows = shutil.get_terminal_size(fallback=(TERM_COLS, 24)).lines
        self.columns = columns
        self.set_size()
        self._proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                      start_new_session=True, env=self.env, close_fds=True)
        os.close(slave)
        target = self.read_loop if read else self.wait_loop
        self._reader = threading.Thread(target=target, daemon=True)
        self._reader.start()

    @property
    def master_fd(self):
        return self._master

    def wait_loop(self):
        self.finish(self._proc.wait())

    def read_loop(self):
        while True:
            try:
                chunk = os.read(self._master, 4096)
            except OSError:
                break
            if not chunk:
                break
            text = self._decoder.decode(chunk)
            if text and self.on_text is not None:
                self.on_text(text)
        rc = self._proc.wait()
        self.finish(rc)

    def abort(self):
        if self._aborted:
            return
        self._aborted = True
        self.signal(signal.SIGTERM)
        self._kill_timer = threading.Timer(5.0, lambda: self.signal(signal.SIGKILL))
        self._kill_timer.daemon = True
        self._kill_timer.start()

    def signal(self, sig):
        if self._proc.poll() is None:
            try:
                os.killpg(os.getpgid(self._proc.pid), sig)
            except ProcessLookupError:
                pass

    def set_size(self):
        try:
            fcntl.ioctl(self._master, termios.TIOCSWINSZ,
                        struct.pack('HHHH', self._rows, self.columns, 0, 0))
        except OSError:
            pass

    def resize(self, columns, rows=None):
        """Resize the terminal to match the console window — with a notification to the program."""
        columns = max(TERM_COLS_MIN, min(TERM_COLS_MAX, columns))
        rows = rows or self._rows
        if columns == self.columns and rows == self._rows:
            return
        self.columns, self._rows = columns, rows
        self.set_size()
        self.signal(signal.SIGWINCH)

    def finish(self, rc):
        if self._kill_timer is not None:
            self._kill_timer.cancel()
        if self._read:
            try:
                os.close(self._master)
            except OSError:
                pass

        def done():
            self.on_done(130 if self._aborted else rc, self._aborted)
            return GLib.SOURCE_REMOVE

        if GTK_OK and state.mode == 'gui':
            GLib.idle_add(done)
        else:
            done()

    @property
    def alive(self):
        return self._proc.poll() is None


def pty_available():
    try:
        master, slave = pty.openpty()
        os.close(master)
        os.close(slave)
        return True
    except OSError:
        return False


def hist_append(op, argv, rc, detail=''):
    record = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'op': op,
              'argv': list(argv), 'rc': rc}
    if detail:
        record['detail'] = detail
    try:
        os.makedirs(os.path.dirname(HIST_PATH), exist_ok=True)
        if os.path.exists(HIST_PATH) and os.path.getsize(HIST_PATH) > 2 * 1024 * 1024:
            os.replace(HIST_PATH, HIST_PATH + '.old')
        with open(HIST_PATH, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + '\n')
    except OSError:
        pass


def hist_read(limit=500):
    if not os.path.exists(HIST_PATH):
        return []
    records = []
    try:
        with open(HIST_PATH, encoding='utf-8', errors='replace') as fh:
            for line in fh:
                try:
                    records.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        return []
    return records[-limit:][::-1]


def pty_run(argv, report, abort):
    report('$ ' + ' '.join(shlex.quote(a) for a in argv))
    if state.mode == 'cli':
        try:
            rc = subprocess.call(argv)
        except OSError as exc:
            report(f'error: {exc}', 'err')
            rc = 127
        hist_append('cli', argv, rc)
        return 130 if abort.is_set() else rc
    if not pty_available():
        report('PTY unavailable — sudo operation impossible', 'err')
        return 1
    panel = state.main.logpanel if state.main is not None else None
    done = threading.Event()
    holder = []

    def on_done(rc, was_aborted):
        if panel is None:
            holder.append(130 if was_aborted else rc)
            done.set()
            return

        def finish():
            panel.detach()
            holder.append(130 if was_aborted else rc)
            done.set()
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(150, finish)

    runner = PtyRunner(argv, on_done=on_done, read=panel is None,
                       columns=panel.term_cols() if panel else TERM_COLS)
    Ops.current = runner
    if panel is not None:
        attached = threading.Event()

        def attach():
            try:
                panel.attach(runner)
            finally:
                attached.set()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(attach)
        attached.wait(5)
    while not done.wait(0.2):
        if abort.is_set() and runner.alive:
            runner.abort()
    Ops.current = None
    rc = holder[0] if holder else 1
    hist_append('pty', argv, rc)
    return rc


# ---------------- operations ----------------

def helper_prefix(action):
    helper = state.env.get('helper')
    if not helper:
        raise MissingToolError('AUR helper not found — install ' + '/'.join(HELPER_ORDER))
    if helper in ('paru', 'yay'):
        return [helper, '--sudoloop'] + action
    return [helper] + action


def build_install_argv(pkgs):
    pkgs = [p for p in dedupe(pkgs) if p]
    for name in pkgs:
        if not PKGNAME_RE.match(name):
            raise OsPkgError(f'Invalid package name: {name!r}')
    repo_names = {p['name'] for p in state.repo_list}
    known = repo_names | set(state.groups)
    needs_helper = any(name not in known for name in pkgs)
    if needs_helper:
        base = helper_prefix(['-Sy', '--needed'])
    else:
        base = ['sudo', 'pacman', '-Sy', '--needed']
    return base + state.conf.extra_flags + pkgs


def build_remove_argv(pkgs):
    for name in pkgs:
        if not PKGNAME_RE.match(name):
            raise OsPkgError(f'Invalid package name: {name!r}')
    return ['sudo', 'pacman', '-Rsn'] + state.conf.extra_flags + pkgs


def build_update_argv():
    helper = state.env.get('helper')
    if helper in ('paru', 'yay'):
        base = [helper, '--sudoloop', '-Syu']
    elif helper == 'pikaur':
        base = ['pikaur', '-Syu']
    else:
        base = ['sudo', 'pacman', '-Syu']
    return base + state.conf.extra_flags


def first_mirror_template():
    """Template of the first Server= from /etc/pacman.d/mirrorlist (with $repo/$arch)."""
    try:
        with open('/etc/pacman.d/mirrorlist', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                match = re.match(r'\s*Server\s*=\s*(\S+)', line)
                if match:
                    return match.group(1)
    except OSError:
        pass
    return ''


def mirror_probe_url(template, repo):
    """URL of the repository database file on a mirror — the first file pacman downloads."""
    arch = os.uname().machine or 'x86_64'
    url = template.replace('$repo', repo).replace('$arch', arch)
    if '$repo' in template:
        if not url.endswith('/'):
            url += '/'
        url += repo + '.db'
    return url


def head_ok(url, timeout_s):
    if has_tool('curl'):
        argv = ['curl', '--silent', '--fail', '--head', '--max-time', str(timeout_s), url]
        return run(argv, timeout=timeout_s + 7)[0] == 0
    try:
        urllib.request.urlopen(urllib.request.Request(url, method='HEAD'), timeout=timeout_s)
        return True
    except Exception:
        return False


_NET_PROBE = {'at': 0.0, 'ok': False}


def internet_available(timeout_s=5):
    if time.monotonic() - _NET_PROBE['at'] < 30:
        return _NET_PROBE['ok']
    if has_tool('curl'):
        argv = ['curl', '--silent', '--output', '/dev/null', '--write-out', '%{http_code}',
                '--max-time', str(timeout_s), NET_PROBE_URL]
        rc, out, _ = run(argv, timeout=timeout_s + 7)
        ok = rc == 0 and out.strip()[:1] in ('2', '3')
    else:
        try:
            with urllib.request.urlopen(NET_PROBE_URL, timeout=timeout_s) as resp:
                ok = 200 <= resp.status < 400
        except Exception:
            ok = False
    _NET_PROBE.update(at=time.monotonic(), ok=ok)
    return ok


def mirror_check_one(template, repo, timeout_s=8):
    """(reachable, seconds, url) — HEAD request for the database file of one mirror."""
    url = mirror_probe_url(template, repo)
    started = time.monotonic()
    ok = head_ok(url, timeout_s)
    return ok, time.monotonic() - started, url


def mirror_reachable(report=None):
    template = first_mirror_template()
    if not template:
        if report:
            report('!! No Server= line in /etc/pacman.d/mirrorlist', 'err')
        return False
    url = mirror_probe_url(template, 'core')
    if head_ok(url, 10):
        return True
    if report:
        report(f'!! Mirror unreachable: {url}', 'err')
    return False


def repo_servers(repo):
    """List of a repository's mirrors after expanding Include (pacman-conf -r REPO Server)."""
    rc, out, _ = run(['pacman-conf', '-r', repo, 'Server'], timeout=15)
    servers = []
    if rc == 0:
        for line in out.splitlines():
            value = line.strip()
            if value.lower().startswith('server'):
                value = value.partition('=')[2].strip()
            if value:
                servers.append(value)
    return servers


def conf_repo_includes(path='/etc/pacman.conf'):
    """Mirrors of repository sections — Include files from a direct parse of /etc/pacman.conf:
    {repository: [paths]}. In a repository section an Include is exactly the mirrors;
    pacman-conf does not show these directives ("Include directives cannot be queried")."""
    result = {}
    section = ''
    try:
        with open(path, encoding='utf-8', errors='replace') as fh:
            for raw in fh:
                line = raw.split('#', 1)[0].strip()
                if not line:
                    continue
                if line.startswith('[') and line.endswith(']'):
                    section = line[1:-1].strip()
                    continue
                key, eq, value = line.partition('=')
                if not eq or not section or section.lower() == 'options':
                    continue
                value = value.strip()
                if key.strip().lower() != 'include' or not value:
                    continue
                found = sorted(glob.glob(value))
                result.setdefault(section, []).extend(found or [value])
    except OSError:
        pass
    return result


def package_of_file(path):
    """Installed package owning a file (pacman -Qoq); '' — no owner."""
    rc, out, _ = run(['pacman', '-Qoq', path], timeout=15)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ''


def run_mirror_reinstall(package, report, abort):
    """Reinstall the mirror package — pacman re-extracts its mirrorlist files."""
    rc, _out, _err = run(['pacman', '-Q', package], timeout=15)
    if rc != 0:
        report(f'!! mirror package {package} is not installed — '
               'mirrors are set in pacman.conf, edit it', 'err')
        return 1
    report(f'▶ reinstalling mirror package: {package}')
    return pty_run(['sudo', 'pacman', '-Sy', package] + state.conf.extra_flags, report, abort)


def pacnew_files():
    """List of .pacnew/.pacsave: pacdiff -o, without it — find over /etc."""
    if has_tool('pacdiff'):
        rc, out, _ = run(['pacdiff', '-o'], timeout=120)
        if rc == 0:
            return split_lines(out)
    rc, out, _ = run(['find', '/etc', '-name', '*.pacnew', '-o', '-name', '*.pacsave'],
                     timeout=60)
    return split_lines(out) if rc == 0 else []


def pacnew_count():
    return len(pacnew_files())


def post_update(report):
    count = pacnew_count()
    if count:
        report(f'ℹ {count} .pacnew/.pacsave files — compare and merge by hand: '
               'the button in "Troubleshooting" opens the pairs in an editor', 'warn')
    release = os.uname().release
    try:
        modules = os.listdir('/usr/lib/modules')
        if release not in modules:
            report('!! The running kernel was updated — a reboot is recommended.', 'err')
    except OSError:
        pass


def update_system(report, abort):
    helper = state.env.get('helper')
    rc = pty_run(build_update_argv(), report, abort)
    if rc == 0:
        post_update(report)
        return 0
    if abort.is_set():
        return 130
    if rc in (125, 130):
        report('ℹ update canceled', 'info')
        return 0
    if not helper or Ops.input:
        report('!! update did not complete — see the output above', 'err')
        return rc
    if not internet_available():
        report('!! internet connection failure', 'err')
        return rc
    if not mirror_reachable(report):
        report('!! Check the network and configure mirrors (/etc/pacman.d/mirrorlist).', 'err')
        return rc
    report(f'!! AUR helper {helper} did not finish the update; the fallback pacman -Syu '
           'updates only the repositories — it will not touch AUR packages', 'warn')
    rc2 = pty_run(['sudo', 'pacman', '-Syu'] + state.conf.extra_flags, report, abort)
    if rc2 == 0:
        post_update(report)
        return 0
    if abort.is_set():
        return 130
    report('Packages were not updated — see the output above.', 'err')
    return rc2


def install(pkgs, report, abort):
    report('— it is recommended to update the system with "pacman -Syu" before installing '
           'individual packages to avoid version conflicts —')
    argv = build_install_argv(pkgs)
    rc = pty_run(argv, report, abort)
    if rc == 0:
        report('✔ installed: ' + ', '.join(pkgs))
    return rc


def remove(pkgs, report, abort):
    rc = pty_run(build_remove_argv(pkgs), report, abort)
    if rc != 0 and not abort.is_set():
        report('!! removal failed — see the output above (dependency conflicts)', 'err')
    return rc


def install_local(path, report, abort):
    if not os.path.isfile(path) or '.pkg.tar' not in os.path.basename(path):
        raise OsPkgError('This is not a pacman package archive')
    return pty_run(['sudo', 'pacman', '-U', '--needed', path] + state.conf.extra_flags,
                   report, abort)


def aur_update_check(report):
    """Compare installed AUR package versions against AUR (without updating)."""
    foreign = sorted(name for name, (_v, reason) in state.installed_map.items()
                     if reason == 'foreign')
    if not foreign:
        report('AUR: no installed AUR packages')
        return
    updates = []
    for i in range(0, len(foreign), 100):
        chunk = foreign[i:i + 100]
        try:
            rows = aur_info(chunk)
        except NetworkError as exc:
            report('AUR: ' + str(exc), 'err')
            return
        for name in chunk:
            new = (rows.get(name) or {}).get('Version', '')
            cur = state.installed_map.get(name, ('', ''))[0]
            if new and cur and vercmp(new, cur) > 0:
                updates.append(f'{name} ({cur} → {new})')
    if updates:
        report(f'AUR: updates available: {len(updates)} — ' + ', '.join(updates[:20])
               + (' …' if len(updates) > 20 else ''), 'warn')
    else:
        report('AUR: installed AUR packages are up to date')


def rebuild_aur(pkgs, report, abort):
    base = helper_prefix(['-Sy', '--rebuild'])
    return pty_run(base + state.conf.extra_flags + pkgs, report, abort)


# ---------------- option actions ----------------

def run_orphans(report, abort):
    # pacman -Qdt returns code 1 when there are no orphans — this is not an error
    rc, out, _ = run(['pacman', '-Qdt', '--color=never'], timeout=60)
    orphans = [line.split()[0] for line in out.splitlines() if line.split()]
    if not orphans:
        report('no orphaned packages' if rc in (0, 1) else 'could not get the orphan list')
        return 0 if rc in (0, 1) else 1
    for line in out.splitlines():
        report(line)
    return pty_run(['sudo', 'pacman', '-Rsn'] + state.conf.extra_flags + orphans, report, abort)


def pacman_lock_holders():
    """Processes that may hold the pacman database: pacman, AUR wrappers, PackageKit."""
    holders = []
    for name in dedupe(['pacman', 'packagekitd', *HELPER_ORDER]):
        rc, out, _ = run(['pgrep', '-x', name], timeout=10)
        if rc == 0 and out.strip():
            holders.append(name + ' (pid ' + ' '.join(out.split()[:3]) + ')')
    return holders


def run_unlock(report, abort):
    """Remove the pacman lock file if nothing is currently holding the database."""
    lock = os.path.join(db_path(), 'db.lck')
    if not os.path.exists(lock):
        report('the pacman lock file is missing — nothing to remove')
        return 0
    holders = pacman_lock_holders()
    if holders:
        report('the database is held by: ' + ', '.join(holders)
               + ' — wait for them to finish; lock removal canceled', 'err')
        return 1
    if shutil.which('fuser'):
        rc, out, _err = run(['sudo', '-n', 'fuser', '--', lock], timeout=15)
        if rc == 0 and out.strip():
            report('the lock file is in use (pid ' + out.strip() + ') — removal canceled', 'err')
            return 1
    rc, _out, _err = run(['sudo', '-n', 'rm', '-f', '--', lock], timeout=15)
    if rc == 0:
        report('the pacman lock was removed')
        return 0
    report('administrator privileges are required — the response will appear below')
    return pty_run(['sudo', 'rm', '-f', '--', lock], report, abort)


def run_clean_cache(report, abort):
    """Clean the package cache; pacman will ask for confirmation in the output."""
    return pty_run(['sudo', 'pacman', '-Sc'], report, abort)


def keyring_packages():
    """Packages that installed the keyrings of all available repositories."""
    directory = '/usr/share/pacman/keyrings'
    try:
        entries = sorted(entry for entry in os.listdir(directory) if entry.endswith('.gpg'))
    except OSError:
        entries = []
    names = []
    for entry in entries:
        rc, out, _ = run(['pacman', '-Qoq', os.path.join(directory, entry)], timeout=15)
        name = out.strip()
        if rc == 0 and name and name not in names:
            names.append(name)
    if 'archlinux-keyring' not in names:
        names.append('archlinux-keyring')
    return names


def keyring_names():
    """Keyring names in /usr/share/pacman/keyrings; archlinux first."""
    try:
        names = sorted(entry[:-4] for entry in os.listdir('/usr/share/pacman/keyrings')
                       if entry.endswith('.gpg'))
    except OSError:
        names = []
    if 'archlinux' in names:
        names.remove('archlinux')
        names.insert(0, 'archlinux')
    return names


def keyring_package(keyring):
    """Package owning a keyring file (pacman -Qoq); '' — no owner."""
    rc, out, _ = run(['pacman', '-Qoq', f'/usr/share/pacman/keyrings/{keyring}.gpg'],
                     timeout=15)
    return out.strip().splitlines()[0].strip() if rc == 0 and out.strip() else ''


def run_keyring_fix_for(keyring, report, abort):
    """Update one keyring: fresh key package → pacman-key --populate for that keyring."""
    package = keyring_package(keyring) or f'{keyring}-keyring'
    report(f'▶ keyring {keyring}: updating key package {package}')
    rc = pty_run(['sudo', 'pacman', '-Sy', '--needed', package] + state.conf.extra_flags,
                 report, abort)
    if rc != 0 or abort.is_set():
        if not abort.is_set():
            report('!! on error — restore the keyring by hand per ArchWiki: '
                   'rm -rf /etc/pacman.d/gnupg; pacman-key --init; pacman-key --populate', 'err')
        return 130 if abort.is_set() else rc
    report(f'▶ keyring {keyring}: pacman-key --populate {keyring}')
    return pty_run(['sudo', 'pacman-key', '--populate', keyring], report, abort)


def run_keyring_fix(report, abort):
    """Update the keys of all keyrings — order per ArchWiki (Pacman/Package signing):
    init → fresh key packages of all repositories → populate all keyrings →
    refresh-keys; a full pacman -Syu is recommended right after it."""
    steps = (
        ('keyring initialization', ['sudo', 'pacman-key', '--init']),
        ('updating key packages', ['sudo', 'pacman', '-Sy', '--needed']
         + keyring_packages()),
        ('loading all keyrings keys', ['sudo', 'pacman-key', '--populate']),
    )
    for title, argv in steps:
        report('▶ ' + title)
        rc = pty_run(argv, report, abort)
        if rc != 0 or abort.is_set():
            if not abort.is_set() and 'key packages' in title:
                report('!! on signature errors ArchWiki recommends a full manual recovery: '
                       'rm -rf /etc/pacman.d/gnupg; pacman-key --init; '
                       'pacman-key --populate; then repeat the key update', 'err')
            return 130 if abort.is_set() else rc
    report('▶ refreshing keys from the servers — optional step, may take a while')
    rc = pty_run(['sudo', 'pacman-key', '--refresh-keys'], report, abort)
    if rc != 0:
        if abort.is_set():
            return 130
        report('ℹ refresh-keys failed — not critical: the keys are already loaded from the '
               'keyring packages (pacman-key --populate); for proxy usage see ArchWiki '
               '(pacman-key, honor-http-proxy)', 'warn')
        rc = 0
    report('✔ keys of all available repositories updated; run a full system update')
    return 0


def run_downgrade(name, report, abort):
    return pty_run(['sudo', 'downgrade', name], report, abort)


def run_clean_broken_cache(paths, report, abort):
    """Remove broken archives from the pacman cache (list from diagnostics)."""
    if not paths:
        report('no broken packages in the cache')
        return 0
    return pty_run(['sudo', 'rm', '-f', '--'] + list(paths), report, abort)


# ---------------- rollback ----------------

def parse_pacman_log(limit=8000):
    path = log_file()
    try:
        lines = read_log_tail(path).splitlines()[-limit:]
    except OSError as exc:
        raise OsPkgError(f'Could not read {path}: {exc}') from exc
    events = []
    for line in lines:
        match = LOG_RE.match(line)
        if match:
            events.append({'ts': match.group(1), 'action': match.group(2),
                           'name': match.group(3), 'detail': match.group(4)})
    events.reverse()
    return events


def event_versions(detail):
    text = (detail or '').strip()
    if text.startswith('(') and text.endswith(')'):
        text = text[1:-1]
    old, _, new = text.partition('->')
    return old.strip(), new.strip()


def cache_versions(name):
    directory = cache_dir()
    files = []
    try:
        for entry in os.listdir(directory):
            if not entry.startswith(name + '-') or '.pkg.tar' not in entry:
                continue
            match = CACHE_FILE_RE.match(entry)
            if not match:
                continue
            suffix = '.pkg.tar.' + match.group(3)
            parts = entry[len(name) + 1:-len(suffix)].rsplit('-', 2)
            if len(parts) != 3:
                continue
            files.append((f'{parts[0]}-{parts[1]}', os.path.join(directory, entry)))
    except OSError:
        return []
    files.sort(key=functools.cmp_to_key(lambda left, right: vercmp(left[0], right[0])),
               reverse=True)
    return files


def cache_file_for(name, version):
    for cached, path in cache_versions(name):
        if vercmp(cached, version) == 0:
            return path
    return None


def current_version(name):
    return state.installed_map.get(name, ('', ''))[0]


def plan_rollback(events):
    plan = {'removes': [], 'installs': [], 'downgrades': [], 'upgrades': [], 'skipped': []}
    first = {}
    for event in reversed(events):
        first.setdefault(event['name'], event)
    for name, event in first.items():
        current = current_version(name)
        if event['action'] == 'installed':
            if current:
                plan['removes'].append(name)
            continue
        target, _new = event_versions(event['detail'])
        if not target:
            plan['skipped'].append((name, 'could not determine the version from the log'))
            continue
        if current and vercmp(current, target) == 0:
            plan['skipped'].append((name, f'version {target} is already installed — rollback not needed'))
            continue
        path = cache_file_for(name, target)
        if not path:
            plan['skipped'].append((name, f'version {target} is not in the cache'))
            continue
        if not current:
            plan['installs'].append((name, path))
        elif vercmp(target, current) < 0:
            plan['downgrades'].append((name, path))
        else:
            plan['upgrades'].append((name, path))
    plan['removes'].sort()
    for key in ('installs', 'downgrades', 'upgrades', 'skipped'):
        plan[key].sort()
    return plan


def execute_rollback(plan, report, abort):
    if plan['skipped']:
        report('ℹ skipped: ' + '; '.join(f'{name} — {reason}'
                                          for name, reason in plan['skipped']), 'warn')
    phases = (
        ('Remove packages installed after the change',
         ['sudo', 'pacman', '-R'],
         [(name, None) for name in plan['removes']]),
        ('Restore removed packages from the cache', ['sudo', 'pacman', '-U'],
         plan['installs']),
        ('Downgrade updated packages', ['sudo', 'pacman', '-U'],
         plan['downgrades']),
        ('Restore downgraded packages', ['sudo', 'pacman', '-U'],
         plan['upgrades']),
    )
    for title, base, items in phases:
        items = [(name, path) for name, path in items if path or name in plan['removes']]
        if not items:
            continue
        targets = [name if path is None else str(path) for name, path in items]
        names = [name for name, _path in items]
        report(f'▶ Rollback: {title} — {len(targets)} ops: ' + ', '.join(names[:8])
               + (' …' if len(names) > 8 else ''))
        rc = pty_run(base + targets, report, abort)
        if rc != 0:
            return rc
        state.installed_map = installed_map()
    report('Rollback complete')
    return 0


# ---------------- GUI editor for config files ----------------

def desktop_exec(desktop_name):
    """Application argv from a .desktop association for text/plain."""
    if not desktop_name:
        return []
    for directory in ('/usr/local/share/applications', '/usr/share/applications',
                      os.path.expanduser('~/.local/share/applications')):
        path = os.path.join(directory, desktop_name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding='utf-8', errors='replace') as fh:
                in_entry = False
                for line in fh:
                    line = line.strip()
                    if line.startswith('['):
                        in_entry = line == '[Desktop Entry]'
                        continue
                    if in_entry and line.startswith('Exec='):
                        value = line[5:].strip()
                        try:
                            parts = shlex.split(value)
                        except ValueError:
                            parts = value.split()
                        parts = [p for p in parts if not p.startswith('%')]
                        if parts and shutil.which(parts[0]):
                            return parts
        except OSError:
            continue
    return []


def find_gui_editor():
    """Application for text/plain assigned by the desktop environment (xdg-mime)."""
    rc, out, _ = run(['xdg-mime', 'query', 'default', 'text/plain'], timeout=10)
    if rc == 0:
        return desktop_exec(out.strip())
    return []


def gui_env_args():
    """GUI environment variables for an editor launched via pkexec."""
    args = []
    for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR',
                'DBUS_SESSION_BUS_ADDRESS'):
        if os.environ.get(key):
            args.append(f'{key}={os.environ[key]}')
    return args


def spawn_editor(editor, paths, report):
    """Launch the editor with files; the command is included in the report."""
    argv = list(editor) + list(paths)
    report('$ ' + ' '.join(shlex.quote(a) for a in argv))
    try:
        subprocess.Popen(argv, env=os.environ, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        report(f'editor launch error: {exc}', 'err')
        return False
    return True


def open_in_gui_editor(path, report):
    """Open a file with the DE application; a system file — via pkexec (polkit)."""
    editor = find_gui_editor() or ['xdg-open']
    if os.access(path, os.W_OK):
        return spawn_editor(editor, [path], report)
    if not shutil.which('pkexec'):
        report('!! editing a system file requires pkexec (polkit) — open it manually: '
               'sudo <editor> ' + shlex.quote(path), 'err')
        return False
    return spawn_editor(['pkexec', 'env'] + gui_env_args() + editor, [path], report)


def open_pacnew_pairs(report, abort=None):
    """Open all .pacnew/.pacsave pairs in a graphical editor for review
    and manual merging."""
    files = pacnew_files()
    if not files:
        report('no .pacnew/.pacsave files — nothing to compare')
        return 0
    editor = find_gui_editor()
    if not editor:
        report('no GUI editor found (xdg-mime query default text/plain) — compare the pairs '
               'by hand, for example: DIFFPROG=meld pacdiff', 'err')
        return 1
    user_files, root_files = [], []
    for path in files:
        base = path[:-len('.pacnew')] if path.endswith('.pacnew') else None
        if base and os.path.exists(base):
            pair = [base, path]
        else:
            pair = [path]
        report('pair: ' + '  ↔  '.join(pair))
        for item in pair:
            (user_files if os.access(item, os.W_OK) else root_files).append(item)
    ok = True
    if user_files:
        ok &= spawn_editor(editor, user_files, report)
    if root_files:
        if shutil.which('pkexec'):
            report(f'{len(root_files)} system files — via pkexec: polkit will ask '
                   'for the password once for all of them')
            ok &= spawn_editor(['pkexec', 'env'] + gui_env_args() + editor,
                                root_files, report)
        else:
            report('!! pkexec not found — open the system files yourself: sudo <editor> file',
                   'err')
            ok = False
    if ok:
        report('review and apply changes deliberately; rename or delete the compared *.pacnew/*.pacsave'
               ' — automatic merging is not provided by Arch Linux policy')
    return 0 if ok else 1


OPTION_ACTIONS = (
    ('unlock', 'Unlock pacman', run_unlock),
    ('cache', 'Clean the package cache', run_clean_cache),
    ('orphans', 'Remove orphan packages', run_orphans),
    ('keyring', 'Update keys', run_keyring_fix),
    ('pacnew', 'Open .pacnew/.pacsave in an editor', open_pacnew_pairs),
)


# ---------------- GUI helpers ----------------

def print_report(line, stream='out'):
    print(line, file=sys.stderr if stream == 'err' else sys.stdout, flush=True)


def make_tree_copyable(tree, columns, sep='  '):
    """Row selection and copying (Ctrl+C and a context menu). Returns copy()."""
    tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)

    def copy_selected():
        model, paths = tree.get_selection().get_selected_rows()
        rows = []
        for path in paths:
            tree_iter = model.get_iter(path)
            rows.append(sep.join(str(model.get_value(tree_iter, col)) for col in columns))
        if rows:
            clipboard = Gtk.Clipboard.get_default(Gdk.Display.get_default())
            clipboard.set_text('\n'.join(rows), -1)

    def on_key(_view, event):
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        shift = event.state & Gdk.ModifierType.SHIFT_MASK
        if ctrl and not shift and event.keyval in (Gdk.KEY_c, Gdk.KEY_C):
            copy_selected()
            return True
        return False

    menu = Gtk.Menu()
    item = Gtk.MenuItem(label='Copy selected')
    item.connect('activate', lambda _item: copy_selected())
    menu.append(item)
    menu.show_all()

    def on_button(_view, event):
        if event.button == Gdk.BUTTON_SECONDARY:
            menu.popup_at_pointer(event)
        return False

    tree.connect('key-press-event', on_key)
    tree.connect('button-press-event', on_button)
    return copy_selected


def dep_name_spans(text, per_line):
    """Positions of package names in a field value: list of (start, end, name)."""
    spans = []
    offset = 0
    segments = text.split('\n') if per_line else [text]
    for segment in segments:
        if per_line:
            entry = segment.strip()
            if entry.endswith('[installed]'):
                entry = entry[:-len('[installed]')].rstrip()
            name = entry.partition(':')[0].strip()
            if PKGNAME_RE.match(name) and (':' in entry or ' ' not in name):
                start = offset + segment.find(name)
                spans.append((start, start + len(name), name))
        else:
            for token in re.finditer(r'\S+', segment):
                name = re.split(r'[<>=]', token.group(0), 1)[0]
                if PKGNAME_RE.match(name):
                    spans.append((offset + token.start(), offset + token.end(), name))
        offset += len(segment) + 1
    return spans


# ---------------- GTK interface ----------------

VIEW_MODES = (('all', 'All'), ('installed', 'Installed'),
              ('updates', 'Updates'), ('marked', 'Marked'))

STATUS_COLORS = {'ok': '#32dc32', 'info': '#dbdbdb', 'warn': '#dcdc00', 'fail': '#dc3232'}

CSS = '''
headerbar { min-height: 34px; }
button.flat { padding: 2px 8px; }
#info_grid label { padding: 2px 10px 2px 0; }
#info_grid label.dim { opacity: 0.6; }
#files_body label.dim { opacity: 0.6; }
#status { padding: 2px 4px; }
.danger { color: #dc3232; }
.ok { color: #32dc32; }
'''


def apply_css():
    provider = Gtk.CssProvider()
    try:
        provider.load_from_data(CSS.encode('utf-8'))
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    except Exception:
        pass


def monitor_size():
    """Monitor geometry: the window is sized as a fraction of the monitor, panels as fractions of the window."""
    try:
        display = Gdk.Display.get_default()
        monitor = None
        if display is not None and hasattr(display, 'get_primary_monitor'):
            monitor = display.get_primary_monitor()
        if monitor is None and display is not None \
                and hasattr(display, 'get_monitor_at_pointer'):
            monitor = display.get_monitor_at_pointer()
        if monitor is None and display is not None \
                and hasattr(display, 'get_n_monitors') and display.get_n_monitors() > 0:
            monitor = display.get_monitor(0)
        if monitor is not None:
            geo = monitor.get_geometry()
            if geo.width > 0 and geo.height > 0:
                return geo.width, geo.height
    except Exception:
        pass
    return 1600, 900


class InfoPanel:
    def __init__(self, main, logpanel):
        self.main = main
        self.pkg = None
        self.history = []
        self.token = 0
        self.timer_id = 0
        self._aux_key = None      # open auxiliary page (outside the stack)
        self._aux_widget = None
        self.stack = Gtk.Stack()
        self.switcher = Gtk.StackSwitcher(stack=self.stack)
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget.pack_start(self.stack, True, True, 0)
        self.info_grid = Gtk.Grid(vexpand=True, valign=Gtk.Align.START)
        self.info_grid.set_name('info_grid')
        self.info_grid.set_margin_top(8)
        self.info_grid.set_margin_bottom(8)
        self.info_grid.set_margin_start(10)
        self.info_grid.set_margin_end(10)
        self.info_grid.set_row_spacing(4)
        self.info_grid.set_column_spacing(10)
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.info_grid)
        self.stack.add_titled(scroll, 'info', 'Details')

        self.file_store = Gtk.ListStore(str)
        self.file_filter = self.file_store.filter_new()
        self.file_filter.set_visible_func(self.file_visible)
        self.tree_files = Gtk.TreeView(model=self.file_filter)
        self.tree_files.append_column(Gtk.TreeViewColumn('File', Gtk.CellRendererText(), text=0))
        copy_selected_files = make_tree_copyable(self.tree_files, (0,))
        self.file_search = Gtk.SearchEntry(placeholder_text='Filter files…')
        self.file_search.connect('search-changed', lambda _e: self.file_filter.refilter())
        files_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        files_top.pack_start(self.file_search, True, True, 0)
        btn_copy_files = Gtk.Button(label='Copy')
        btn_copy_files.set_tooltip_text('Copy the selected rows (Ctrl+C)')
        btn_copy_files.connect('clicked', lambda _b: copy_selected_files())
        files_top.pack_end(btn_copy_files, False, False, 0)
        files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        files_box.pack_start(files_top, False, False, 2)
        self.files_body = Gtk.Stack()
        self.files_body.set_name('files_body')
        files_scroll = Gtk.ScrolledWindow()
        files_scroll.add(self.tree_files)
        self.files_body.add_named(files_scroll, 'list')
        self.files_hint = Gtk.Label(label='Select a package — the list of all files it '
                                          'installs into the system will appear here.\n') #FIXME this placeholder is not shown
        self.files_hint.set_halign(Gtk.Align.START)
        self.files_hint.set_valign(Gtk.Align.START)
        self.files_hint.set_margin_top(8)
        self.files_hint.set_margin_start(10)
        self.files_hint.get_style_context().add_class('dim')
        self.files_body.add_named(self.files_hint, 'empty')
        self.files_body.set_visible_child_name('empty')
        files_box.pack_start(self.files_body, True, True, 0)
        self.stack.add_titled(files_box, 'files', 'Files')

        self.stack.add_titled(OptionsPage(main), 'options', 'Options')
        self.stack.add_titled(logpanel.widget, 'log', 'Console')
        self.stack.connect('notify::visible-child-name', lambda *_a: self.on_page_changed())
        # a click on the already active tab does not change the stack child — we catch the click itself
        for button in self.switcher.get_children():
            button.connect('button-press-event', self.on_switcher_press)
        self.stack.set_visible_child_name('info')
        self.show_placeholder('Select a package — details will appear here.')

    def begin_operation(self):
        """At the start of an operation, show its console so confirmations are visible."""
        self.close_aux()
        self.stack.set_visible_child_name('log')

    def show_page(self, key, widget=None):
        """Auxiliary page outside the stack: the tabs get no extra buttons."""
        if widget is None:
            return
        self.close_aux()
        self._aux_key = key
        self._aux_widget = widget
        self.stack.hide()
        self.widget.pack_start(widget, True, True, 0)
        widget.show_all()

    def close_page(self, key):
        if self._aux_key == key:
            self.close_aux()
            self.stack.show_all()

    def close_aux(self):
        """Remove the auxiliary page and bring back the stack tabs (if any)."""
        if self._aux_widget is None:
            return
        widget, self._aux_widget, self._aux_key = self._aux_widget, None, None
        self.widget.remove(widget)
        self.stack.show_all()

    def file_visible(self, model, tree_iter, data=None):
        needle = self.file_search.get_text().strip().lower()
        if not needle:
            return True
        return needle in model.get_value(tree_iter, 0).lower()

    def on_switcher_press(self, _button, _event):
        """A click on a tab while an auxiliary page is open brings the tabs back."""
        if self._aux_widget is not None:
            self.close_aux()
        return False  # do not interfere with the normal switcher behavior

    def on_page_changed(self):
        if self._aux_widget is not None:
            self.close_aux()
        page = self.stack.get_visible_child_name()
        self.switcher.set_visible(page in ('info', 'files', 'log', 'options'))
        if not self.pkg:
            return
        if page == 'files':
            self.load_files()

    def show(self, pkg, keep_history=False):
        if not keep_history:
            self.history = []
        self.pkg = pkg
        self.token += 1
        token = self.token
        self.file_store.clear()
        self.files_body.set_visible_child_name('list')
        self.show_placeholder(f"{pkg.get('name', '')} — loading…")
        if self.timer_id:
            GLib.source_remove(self.timer_id)
        self.timer_id = GLib.timeout_add(150, self.begin_load, token, pkg)
        self.close_aux()
        if Ops.busy.locked():
            return  # an operation holds the panel on "Console"; details will refresh after it
        page = self.stack.get_visible_child_name()
        if page not in ('info', 'files', 'log'):
            self.stack.set_visible_child_name('info')
        elif page == 'files':
            self.on_page_changed()

    def begin_load(self, token, pkg):
        self.timer_id = 0
        if token != self.token:
            return GLib.SOURCE_REMOVE

        def worker():
            try:
                info, is_local = package_info(pkg['name'], pkg.get('repo') == 'aur')
                error = ''
            except Exception as exc:
                info, is_local, error = {}, False, str(exc)
            GLib.idle_add(self.apply, token, pkg, info, is_local, error)

        threading.Thread(target=worker, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def show_placeholder(self, text):
        for child in self.info_grid.get_children():
            self.info_grid.remove(child)
        label = Gtk.Label(label=text, halign=Gtk.Align.START)
        label.get_style_context().add_class('dim')
        self.info_grid.attach(label, 0, 0, 2, 1)
        self.info_grid.show_all()

    def apply(self, token, pkg, info, is_local, error):
        if token != self.token:
            return GLib.SOURCE_REMOVE
        for child in self.info_grid.get_children():
            self.info_grid.remove(child)
        if error:
            self.show_placeholder('Error: ' + error)
            return GLib.SOURCE_REMOVE
        if not info:
            self.show_placeholder(f"{pkg.get('name', '')} — details unavailable: package not found "
                                  f"in the repositories and AUR (or no network)")
            return GLib.SOURCE_REMOVE
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if self.history:
            back = Gtk.Button(label='← back')
            back.set_tooltip_text('Go back to the previous package')
            back.connect('clicked', self.on_back)
            header_row.pack_start(back, False, False, 0)
        header = Gtk.Label(halign=Gtk.Align.START)
        header.set_markup(f"<b>{GLib.markup_escape_text(pkg.get('name', ''))} "
                          f"{GLib.markup_escape_text(info.get('Version', pkg.get('version', '')))}</b>"
                          f"   <span alpha='55%'>{GLib.markup_escape_text(pkg.get('repo') or 'local')}</span>")
        header.set_selectable(True)
        header_row.pack_start(header, False, False, 0)
        self.info_grid.attach(header_row, 0, 0, 2, 1)
        row = 1
        pkg_name = pkg.get('name', '')
        if pkg_name and pkg_name not in state.installed_map:
            action = Gtk.Button()
            action.set_label('Unmark' if pkg_name in self.main.pending_install
                             else 'Mark for install')
            action.set_tooltip_text('The package will be installed together with the ones marked in the list')
            action.set_halign(Gtk.Align.START)
            action.connect('clicked', self.on_toggle_mark)
            self.info_grid.attach(action, 0, row, 2, 1)
            row += 1
        if pkg.get('repo') == 'aur':
            fields = FIELDS_AUR
        else:
            fields = FIELDS_LOCAL if is_local else FIELDS_SYNC
        for key in fields:
            if key not in info or not info[key]:
                continue
            label = Gtk.Label(label=FIELD_LABELS.get(key, key), halign=Gtk.Align.START,
                              valign=Gtk.Align.START)
            label.get_style_context().add_class('dim')
            text = info[key]
            if key in ('Install Date', 'Build Date'):
                text = fmt_pacman_date(text)
            value = Gtk.Label(label=text, halign=Gtk.Align.START, valign=Gtk.Align.START)
            value.set_line_wrap(True)
            value.set_xalign(0.0)
            value.set_selectable(True)
            target = value
            if key in ('Depends On', 'Required By', 'Optional Deps'):
                spans = dep_name_spans(text, key == 'Optional Deps')
                if spans:
                    value.set_selectable(False)
                    target = self.pkg_names_box(value, spans)
                    value.set_tooltip_text('Click — open the package details, Ctrl+click — copy the name')
            if key == 'URL' and re.match(r'https?://', info[key]):
                value.set_selectable(False)
                value.set_tooltip_text('Open in the browser')
                attrs = Pango.AttrList()
                attrs.insert(Pango.attr_underline_new(Pango.Underline.SINGLE))
                target = Gtk.EventBox()
                target.add_events(Gdk.EventMask.BUTTON_PRESS_MASK
                                  | Gdk.EventMask.BUTTON_RELEASE_MASK
                                  | Gdk.EventMask.ENTER_NOTIFY_MASK
                                  | Gdk.EventMask.LEAVE_NOTIFY_MASK)
                target.add(value)
                target.connect('button-press-event', self.open_url, info[key])
                target.connect('enter-notify-event',
                               lambda _w, _e, lbl=value, a=attrs: lbl.set_attributes(a))
                target.connect('leave-notify-event',
                               lambda _w, _e, lbl=value: lbl.set_attributes(None))
            self.info_grid.attach(label, 0, row, 1, 1)
            self.info_grid.attach(target, 1, row, 1, 1)
            row += 1
        self.info_grid.show_all()
        return GLib.SOURCE_REMOVE

    def open_url(self, _widget, event, url):
        if event.button == 1:
            Gtk.show_uri_on_window(self.main.win, url, event.time)
            return True
        return False

    def pkg_names_box(self, label, spans):
        box = Gtk.EventBox()
        box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.POINTER_MOTION_MASK
                       | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        box.spans = spans
        box.add(label)
        box.connect('button-press-event', self.on_pkg_names_press)
        box.connect('motion-notify-event', self.on_pkg_names_motion)
        box.connect('leave-notify-event', self.on_pkg_names_leave)
        return box

    def span_at(self, box, x, y):
        label = box.get_child()
        lx, ly = label.get_layout_offsets()
        inside, index, trailing = label.get_layout().xy_to_index(
            int((x - lx) * Pango.SCALE), int((y - ly) * Pango.SCALE))
        if not inside:
            return None
        data = label.get_text().encode('utf-8')
        first = len(data[:max(0, index)].decode('utf-8', 'ignore'))
        shift = len(data[:max(0, index + trailing)].decode('utf-8', 'ignore'))
        for span in box.spans:
            if span[0] <= first < span[1] or span[0] <= shift < span[1]:
                return span
        return None

    def hover_span(self, box, x, y):
        label = box.get_child()
        span = self.span_at(box, x, y)
        if span is None:
            label.set_attributes(None)
            return
        text = label.get_text()
        attrs = Pango.AttrList()
        attr = Pango.attr_underline_new(Pango.Underline.SINGLE)
        attr.start_index = len(text[:span[0]].encode('utf-8'))
        attr.end_index = len(text[:span[1]].encode('utf-8'))
        attrs.insert(attr)
        label.set_attributes(attrs)

    def on_pkg_names_press(self, box, event):
        if event.button != 1:
            return False
        span = self.span_at(box, event.x, event.y)
        if span is None:
            return False
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            clipboard = Gtk.Clipboard.get_default(Gdk.Display.get_default())
            clipboard.set_text(span[2], -1)
            if not Ops.busy.locked():
                self.main.set_status(f'copied: {span[2]}')
                GLib.timeout_add(2500, self.clear_copy_status)
            return True
        if self.pkg:
            self.history.append(self.pkg)
        self.show(pkg_by_name(span[2]), keep_history=True)
        return True

    def on_pkg_names_motion(self, box, event):
        self.hover_span(box, event.x, event.y)
        return False

    def on_pkg_names_leave(self, box, _event):
        box.get_child().set_attributes(None)
        return False

    def clear_copy_status(self):
        if self.main.op_status.startswith('copied: '):
            self.main.set_status('')
        return GLib.SOURCE_REMOVE

    def on_back(self, _button):
        if self.history:
            self.show(self.history.pop(), keep_history=True)

    def on_toggle_mark(self, button):
        pkg = self.pkg
        if pkg and pkg.get('name') and pkg.get('name') not in state.installed_map:
            self.main.toggle_pending_name(pkg['name'])
            button.set_label('Unmark' if pkg['name'] in self.main.pending_install
                             else 'Mark for install')

    def load_files(self):
        if not self.pkg:
            return
        pkg = self.pkg
        token = self.token

        def worker():
            try:
                files, _is_local = package_files(pkg['name'])
                error = ''
            except Exception as exc:
                files, error = [], str(exc)

            def apply():
                if token != self.token:
                    return GLib.SOURCE_REMOVE
                self.file_store.clear()
                for path in files:
                    self.file_store.append([path])
                if error:
                    self.file_store.append(['Error: ' + error])
                elif not files:
                    self.file_store.append(['Files not found (the pacman -F database may not be loaded)'])
                return GLib.SOURCE_REMOVE

            GLib.idle_add(apply)

        threading.Thread(target=worker, daemon=True).start()


class LogPanel:
    LOCK_RE = re.compile(r'(database is locked|could not (?:lock|create).*database)', re.I)
    STREAMS = {'err': '31', 'warn': '33'}

    def __init__(self, main):
        self.main = main
        self.term = Vte.Terminal()
        self.term.set_name('log_text')
        self.term.set_scrollback_lines(LOG_SCROLLBACK)
        if TERM_FONT:
            self.term.set_font(Pango.FontDescription.from_string(TERM_FONT))
        if not NO_COLOR:
            self.apply_palette()
        self._hinted = False
        self._pty = None
        # output is processed in the operation thread, display — on a timer
        self._lock = threading.Lock()
        self._queue = collections.deque()
        self._drain_id = 0
        self._last_line = ''
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        scroll = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        scroll.add(self.term)
        self.widget.pack_start(scroll, True, True, 0)
        self.term.connect('key-press-event', self.on_key)
        self.term.connect('size-allocate', self.on_resize)
        GLib.timeout_add(LOG_POLL_MS, self.poll_activity)

    def apply_palette(self):
        def rgba(value):
            color = Gdk.RGBA()
            color.parse(value)
            return color
        self.term.set_colors(rgba(TERM_FG_COLOR), rgba(TERM_BG_COLOR),
                             [rgba(value) for value in TERM_PALETTE])
        self.term.set_color_cursor(rgba(TERM_CURSOR_COLOR))
        self.term.set_color_bold(rgba(TERM_BOLD_COLOR))
        try:
            self.term.set_color_highlight(rgba(TERM_HIGHLIGHT_BG))
            self.term.set_color_highlight_foreground(rgba(TERM_HIGHLIGHT_FG))
        except (TypeError, AttributeError):
            pass

    def report(self, line, stream='out'):
        """A full report line of the script."""
        if not GTK_OK:
            print_report(line, stream)
            return
        text = str(line)
        code = self.STREAMS.get(stream)
        if code is None and text.startswith('✔'):
            code = '32'
        if code is None and text.startswith('ℹ'):
            code = '36'
        if code is not None:
            text = '\x1b[' + code + 'm' + text + '\x1b[0m'
        self.feed(text.replace('\r', '').replace('\n', '\r\n') + '\r\n')

    def feed(self, chunk):
        """Ready text outside the main loop: accumulates and is fed to the terminal per tick."""
        if not GTK_OK:
            return
        with self._lock:
            self._queue.append(str(chunk))
        self.kick()

    def term_cols(self):
        """Console window width in characters."""
        columns = self.term.get_column_count()
        if columns <= 0:
            return TERM_COLS
        return max(TERM_COLS_MIN, min(TERM_COLS_MAX, columns))

    def attach(self, runner):
        """Hand the running program output, input and sizes to the terminal."""
        self.detach()
        self.flush()
        self._pty = Vte.Pty.new_foreign_sync(runner.master_fd)
        self.term.set_pty(self._pty)
        if self.term.get_mapped():
            self.term.grab_focus()

    def detach(self):
        """Return the terminal to output-viewing mode; VTE closes the PTY."""
        if self._pty is None:
            return
        self._pty = None
        self.term.set_pty(None)

    def on_key(self, _term, _event):
        if Ops.current is not None:
            Ops.input = True
        return False

    def on_resize(self, _widget, _rect):
        runner = Ops.current
        columns = self.term.get_column_count()
        rows = self.term.get_row_count()
        if runner is not None and runner.alive and columns > 0 and rows > 0:
            runner.resize(columns, rows)

    def kick(self):
        if self._drain_id == 0:
            self._drain_id = GLib.timeout_add(LOG_DRAIN_MS, self.drain)

    def flush(self):
        with self._lock:
            chunks = list(self._queue)
            self._queue.clear()
        if chunks:
            self.term.feed(''.join(chunks).encode('utf-8', 'replace'))

    def drain(self):
        """A main-loop tick: a bounded chunk of text — to the terminal."""
        self._drain_id = 0
        with self._lock:
            chunks = []
            total = 0
            while self._queue:
                chunk = self._queue[0]
                if chunks and total + len(chunk) > LOG_DRAIN_MAX_BYTES:
                    break
                chunks.append(self._queue.popleft())
                total += len(chunk)
            more = bool(self._queue)
        if chunks:
            self.term.feed(''.join(chunks).encode('utf-8', 'replace'))
        if more:
            self._drain_id = GLib.timeout_add(LOG_DRAIN_MS, self.drain)
        return GLib.SOURCE_REMOVE

    def poll_activity(self):
        """The last non-empty screen line — into the status bar and the lock hint."""
        if not Ops.busy.locked():
            return GLib.SOURCE_CONTINUE
        text = self.term.get_text_format(Vte.Format.TEXT) or ''
        lines = [line.strip() for line in text.split('\n') if line.strip()]
        line = lines[-1] if lines else ''
        if line and line != self._last_line:
            self._last_line = line
            self.main.note_activity(line)
            if self.LOCK_RE.search(line):
                self.main.set_status('the pacman database is busy (db.lck) — Options → '
                                     '"Unlock pacman"')
        return GLib.SOURCE_CONTINUE

    def header(self, title):
        self.report('───── ' + title + ' ─────')

    def begin_op(self):
        if not self._hinted:
            self._hinted = True
            self.report('input goes straight to the console: yes/no, choice, password; Enter — confirm, '
                        'Esc — cancel a choice, Ctrl+C — interrupt; '
                        'Shift+PgUp/PgDn — scroll the output')
        GLib.timeout_add(80, self.grab_focus, 5)

    def end_op(self):
        pass

    def grab_focus(self, retries):
        """Focus the console so input goes to the running program; the page may
        not be mapped yet — then we retry with a short interval."""
        runner = Ops.current
        if runner is None or not runner.alive:
            return GLib.SOURCE_REMOVE
        if self.term.get_mapped():
            if not self.term.has_focus():
                self.term.grab_focus()
        elif retries > 0:
            GLib.timeout_add(80, self.grab_focus, retries - 1)
        return GLib.SOURCE_REMOVE


class OptionsPage(Gtk.Box):
    """A single "Options" list: labeled launch buttons, one column."""

    BUTTONS = (
        ('action', 'Unlock pacman', run_unlock),
        ('action', 'Clean the package cache', run_clean_cache),
        ('action', 'Remove orphan packages', run_orphans),
        ('page', 'Rebuild AUR packages', 'open_rebuild_aur'),
        ('page', 'Operation history', 'open_history'),
        ('page', 'Rollback operations', 'open_rollback'),
        ('page', 'downgrade', 'open_downgrade'),
        ('page', 'Troubleshooting', 'open_pacman_fix'),
        ('page', 'Which package owns a file?', 'open_file_search'),
        ('page', 'Package sizes', 'open_sizes'),
        ('page', 'Configuration files', 'open_config'),
        ('page', 'pacman cheat sheet', 'open_pacman_help'),
    )

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(10)
        self.set_margin_end(10)
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        inner.set_valign(Gtk.Align.START)
        for kind, label, target in self.BUTTONS:
            button = Gtk.Button(label=label)
            button.set_halign(Gtk.Align.START)
            if kind == 'action':
                button.connect('clicked', lambda _b, f=target, t=label: main.run_op(t, f))
            else:
                button.connect('clicked', lambda _b, m=target: getattr(main, m)())
            inner.add(button)
        scroll = Gtk.ScrolledWindow()
        scroll.add(inner)
        self.pack_start(scroll, True, True, 0)
        # without show_all(): the page is added to the stack before the window is shown


class MainWindow:
    COL_ICON, COL_NAME, COL_SOURCE, COL_DESC, COL_INSTALLED, COL_PKG, COL_WEIGHT = range(7)

    def __init__(self):
        self.store = None
        self.filter = None
        self.tree = None
        self.icon_column = None
        self.view_mode = 'all'
        self.fill_gen = 0
        self.pkg_names = set()
        self.pending_install = set()
        self.pending_remove = set()
        self.query_token = 0
        self.debounce_id = 0
        self.selection_id = 0
        self.sort_state = {}
        self.action_buttons = []
        self.op_status = ''
        self.counts_text = 'Ready'
        self.env_text = ''
        self.build()
        self.connect()
        self.win.show_all()
        self.info.stack.set_visible_child_name('info')
        GLib.timeout_add(100, self.apply_panel_position)
        GLib.timeout_add(100, self.focus_search)

    def build(self):
        self.win = Gtk.Window(title='os-pkg')
        mon_w, mon_h = monitor_size()
        win_w = int(mon_w * state.conf.win_w_frac)
        self.win_w = win_w
        self.win.set_default_size(win_w, int(mon_h * state.conf.win_h_frac))
        self.win.set_size_request(int(mon_w * 0.5), int(mon_h * 0.4))
        try:
            self.win.set_icon_name('system-software-install')
        except Exception:
            pass
        self.header = Gtk.HeaderBar(show_close_button=True)
        self.header.set_title('os-pkg — gui frontend for pacman')
        self.win.set_titlebar(self.header)

        self.entry_search = Gtk.SearchEntry(placeholder_text='Search packages…')
        self.entry_search.set_tooltip_text('Search by name, description and source; '
                                           '* and ? wildcards are supported')
        self.entry_search.set_size_request(max(160, int(win_w * state.conf.search_frac)), -1)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        toolbar.set_margin_top(8)
        toolbar.set_margin_bottom(8)
        toolbar.set_margin_start(10)
        toolbar.set_margin_end(10)
        self.btn_view = Gtk.MenuButton()
        self.view_label = Gtk.Label(label='View: All')
        self.btn_view.add(self.view_label)
        self.btn_view.set_tooltip_text('Which packages to show in the list')
        self.btn_view.set_relief(Gtk.ReliefStyle.NONE)
        popover = Gtk.Popover()
        view_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        view_box.set_margin_top(6)
        view_box.set_margin_bottom(6)
        view_box.set_margin_start(10)
        view_box.set_margin_end(10)
        group = None
        self.view_radios = {}
        for key, title in VIEW_MODES:
            radio = Gtk.RadioButton(label=title, group=group)
            group = group or radio
            radio.set_active(key == self.view_mode)
            radio.connect('toggled', self.on_view_toggled, key)
            self.view_radios[key] = radio
            view_box.add(radio)
        view_box.show_all()
        popover.add(view_box)
        self.btn_view.set_popover(popover)
        toolbar.pack_start(self.btn_view, False, False, 0)
        toolbar.pack_start(self.entry_search, False, False, 0)
        helper = state.env.get('helper')
        self.btn_update = Gtk.Button(label='Update system')
        self.btn_update.set_tooltip_text(
            (f'Full update: {helper} -Syu (repositories + AUR)' if helper else
             'Full update: pacman -Syu (repositories only — AUR helper not found)'))
        self.action_buttons.append(self.btn_update)
        toolbar.pack_start(self.btn_update, False, False, 0)

        self.build_tree()
        list_scroll = Gtk.ScrolledWindow()
        list_scroll.add(self.tree)

        self.logpanel = LogPanel(self)
        self.info = InfoPanel(self, self.logpanel)
        toolbar.pack_end(self.info.switcher, False, False, 0)
        self.paned_h = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.paned_h.pack1(list_scroll, resize=True, shrink=False)
        self.paned_h.pack2(self.info.widget, resize=True, shrink=False)

        self.status = Gtk.Label(label='Ready', halign=Gtk.Align.START, xalign=0.0)
        self.status.set_name('status')
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.btn_apply = Gtk.Button(label='Apply', sensitive=False)
        self.btn_cancel = Gtk.Button(label='Cancel', sensitive=False)
        self.btn_abort = Gtk.Button(label='Abort', sensitive=False)
        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        bottom.set_margin_top(4)
        bottom.set_margin_bottom(4)
        bottom.set_margin_start(10)
        bottom.set_margin_end(10)
        bottom.pack_start(self.status, True, True, 0)
        for button in (self.btn_apply, self.btn_cancel, self.btn_abort):
            bottom.pack_start(button, False, False, 0)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.pack_start(toolbar, False, False, 0)
        root.pack_start(self.paned_h, True, True, 0)
        root.pack_start(bottom, False, False, 0)
        self.win.add(root)

    def build_tree(self):
        self.store = Gtk.ListStore(str, str, str, str, bool, object, int)
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self.visible_func)
        self.tree = Gtk.TreeView(model=self.filter)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.tree.set_enable_search(False)

        icon_renderer = Gtk.CellRendererPixbuf()
        icon_renderer.set_property('xpad', 6)
        icon_renderer.set_property('ypad', 6)
        self.icon_column = Gtk.TreeViewColumn('', icon_renderer,
                                              icon_name=self.COL_ICON)
        self.icon_column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
        self.icon_column.set_fixed_width(42)
        self.icon_column.set_alignment(0.5)
        self.tree.append_column(self.icon_column)
        # sort by source — in the repository order from /etc/pacman.conf
        self.repo_rank = self.build_repo_rank()
        self.store.set_sort_func(self.COL_SOURCE, self.source_sort_func, None)

        columns = (
            ('Name', self.COL_NAME, False, True),
            ('Source', self.COL_SOURCE, False, True),
            ('Description', self.COL_DESC, True, True),
        )
        for title, index, expand, ellipsize in columns:
            renderer = Gtk.CellRendererText()
            renderer.set_property('xpad', 8)
            renderer.set_property('ypad', 6)
            if ellipsize:
                renderer.set_property('ellipsize', Pango.EllipsizeMode.END)
            if index == self.COL_NAME:
                column = Gtk.TreeViewColumn(title, renderer, text=index,
                                            weight=self.COL_WEIGHT)
            else:
                column = Gtk.TreeViewColumn(title, renderer, text=index)
            column.set_resizable(True)
            column.set_clickable(True)
            column.set_expand(expand)
            column.connect('clicked', self.on_sort_clicked, index)
            if index == self.COL_NAME:
                column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                col_width = max(160, int(self.win_w * state.conf.pkg_col_frac))
                column.set_fixed_width(col_width)
                column.set_min_width(140)
            elif index == self.COL_SOURCE:
                column.set_min_width(80)
            else:
                column.set_min_width(240)
            self.tree.append_column(column)

    def build_repo_rank(self):
        """Repository rank: order from /etc/pacman.conf; then AUR; others and local — at the end."""
        rank = {name: (0, i, '') for i, name in enumerate(repo_order())}
        rank.setdefault('aur', (1, 0, ''))
        return rank

    def source_sort_func(self, model, iter_a, iter_b, _data=None):
        source_a = model.get_value(iter_a, self.COL_SOURCE) or ''
        source_b = model.get_value(iter_b, self.COL_SOURCE) or ''
        rank_a = self.repo_rank.get(source_a, (2, 0, source_a))
        rank_b = self.repo_rank.get(source_b, (2, 0, source_b))
        if rank_a < rank_b:
            return -1
        if rank_a > rank_b:
            return 1
        return 0

    def on_sort_clicked(self, column, index):
        previous = self.sort_state.get('current')
        ascending = not (previous and previous[0] == index and previous[1])
        self.sort_state['current'] = (index, ascending)
        for col in self.tree.get_columns():
            col.set_sort_indicator(False)
        column.set_sort_indicator(True)
        order = Gtk.SortType.ASCENDING if ascending else Gtk.SortType.DESCENDING
        column.set_sort_order(order)
        self.store.set_sort_column_id(index, order)

    def visible_func(self, model, tree_iter, data=None):
        pkg = model.get_value(tree_iter, self.COL_PKG)
        if pkg is not None:
            mode = self.view_mode
            if mode == 'installed' and not model.get_value(tree_iter, self.COL_INSTALLED):
                return False
            if mode == 'updates' and not self.has_update(pkg):
                return False
            if mode == 'marked' and not pkg.get('pending'):
                return False
        needle = state.query_text.strip().lower()
        if not needle:
            return True
        name = (model.get_value(tree_iter, self.COL_NAME) or '').lower()
        desc = (model.get_value(tree_iter, self.COL_DESC) or '').lower()
        source = (model.get_value(tree_iter, self.COL_SOURCE) or '').lower()
        if '*' in needle or '?' in needle:
            return (fnmatch.fnmatch(name, needle) or fnmatch.fnmatch(desc, needle)
                    or fnmatch.fnmatch(source, needle))
        return needle in name or needle in desc or needle in source

    def connect(self):
        self.entry_search.connect('search-changed', self.on_search_changed)
        self.btn_apply.connect('clicked', self.on_apply)
        self.btn_cancel.connect('clicked', self.on_clear_marks)
        self.btn_abort.connect('clicked', self.on_abort)
        self.btn_update.connect('clicked', self.on_update_system)
        self.tree.get_selection().connect('changed', self.on_selection_changed)
        self.tree.connect('button-press-event', self.on_tree_button_press)
        self.win.connect('destroy', self.on_destroy)
        self.win.connect('key-press-event', self.on_key_press)

    def status_icon(self, pkg, installed):
        pending = pkg.get('pending', '')
        if pending == 'install':
            return 'folder-download-symbolic'
        if pending == 'remove':
            return 'edit-delete-symbolic'
        return 'object-select-symbolic' if installed else 'list-add-symbolic'

    def make_row(self, pkg):
        installed = pkg['name'] in state.installed_map
        return (self.status_icon(pkg, installed), pkg.get('name', ''),
                pkg.get('repo', ''), pkg.get('desc', ''), installed, pkg,
                Pango.Weight.BOLD if pkg.get('pending') else Pango.Weight.NORMAL)

    def on_view_toggled(self, radio, key):
        if not radio.get_active() or self.view_mode == key:
            return
        self.view_mode = key
        self.view_label.set_text('View: ' + dict(VIEW_MODES)[key])
        self.filter.refilter()
        self.update_counts()

    def has_update(self, pkg):
        """Whether the package has a newer version in the repository."""
        installed_version = pkg.get('installed_version', '')
        repo_version = pkg.get('version', '')
        if not installed_version or not repo_version or pkg.get('repo') == 'local':
            return False
        return vercmp(repo_version, installed_version) > 0

    def on_tree_button_press(self, view, event):
        if event.button != 1:
            return False
        hit = view.get_path_at_pos(int(event.x), int(event.y))
        if not hit:
            return False
        path, column, _cell_x, _cell_y = hit
        if column is not self.icon_column:
            return False
        self.toggle_pending(path)
        return True

    def toggle_pending(self, path):
        model = self.filter
        tree_iter = model.get_iter(path)
        pkg = model.get_value(tree_iter, self.COL_PKG)
        installed = model.get_value(tree_iter, self.COL_INSTALLED)
        if not pkg:
            return
        target = 'remove' if installed else 'install'
        if pkg.get('pending') == target:
            pkg['pending'] = ''
            (self.pending_remove if installed else self.pending_install).discard(pkg['name'])
        else:
            pkg['pending'] = target
            if installed:
                self.pending_remove.add(pkg['name'])
                self.pending_install.discard(pkg['name'])
            else:
                self.pending_install.add(pkg['name'])
                self.pending_remove.discard(pkg['name'])
        child_path = model.convert_path_to_child_path(path)
        if child_path:
            child_iter = self.store.get_iter(child_path)
            self.store.set_value(child_iter, self.COL_ICON,
                                 self.status_icon(pkg, installed))
            self.store.set_value(child_iter, self.COL_WEIGHT,
                                 Pango.Weight.BOLD if pkg.get('pending')
                                 else Pango.Weight.NORMAL)
        if self.view_mode == 'marked':
            self.filter.refilter()  # a mark was cleared — in the "Marked" view the row is hidden
        self.update_counts()

    def toggle_pending_name(self, name):
        """Marking a package from "Details": the list row is updated or added."""
        if self.store is None or not name or name in state.installed_map:
            return
        pending = '' if name in self.pending_install else 'install'
        if pending:
            self.pending_install.add(name)
        else:
            self.pending_install.discard(name)
        tree_iter = self.row_iter(name)
        if tree_iter:
            pkg = self.store.get_value(tree_iter, self.COL_PKG)
            pkg['pending'] = pending
            self.store.set_value(tree_iter, self.COL_ICON, self.status_icon(pkg, False))
            self.store.set_value(tree_iter, self.COL_WEIGHT,
                                 Pango.Weight.BOLD if pending else Pango.Weight.NORMAL)
        else:
            item = pkg_by_name(name)
            item['pending'] = pending
            self.store.append(self.make_row(item))
            self.pkg_names.add(name)
        if self.view_mode == 'marked':
            self.filter.refilter()
        self.update_counts()

    def row_iter(self, name):
        tree_iter = self.store.get_iter_first()
        while tree_iter:
            pkg = self.store.get_value(tree_iter, self.COL_PKG)
            if pkg and pkg.get('name') == name:
                return tree_iter
            tree_iter = self.store.iter_next(tree_iter)
        return None

    def on_clear_marks(self, _button=None):
        tree_iter = self.store.get_iter_first()
        while tree_iter:
            pkg = self.store.get_value(tree_iter, self.COL_PKG)
            if pkg and pkg.get('pending'):
                pkg['pending'] = ''
                installed = self.store.get_value(tree_iter, self.COL_INSTALLED)
                self.store.set_value(tree_iter, self.COL_ICON,
                                     self.status_icon(pkg, installed))
                self.store.set_value(tree_iter, self.COL_WEIGHT, Pango.Weight.NORMAL)
            tree_iter = self.store.iter_next(tree_iter)
        self.pending_install.clear()
        self.pending_remove.clear()
        if self.view_mode == 'marked':
            self.filter.refilter()
        self.update_counts()

    def pending_packages(self):
        install_pkgs, remove_pkgs = [], []
        for row in self.store:
            pkg = row[self.COL_PKG]
            if not pkg:
                continue
            if pkg.get('pending') == 'install':
                install_pkgs.append(pkg)
            elif pkg.get('pending') == 'remove':
                remove_pkgs.append(pkg)
        return install_pkgs, remove_pkgs

    def on_apply(self, _button=None):
        install_pkgs, remove_pkgs = self.pending_packages()
        if not install_pkgs and not remove_pkgs:
            self.set_status('no marked packages')
            return
        if any(pkg.get('repo') == 'aur' for pkg in install_pkgs) and not state.env.get('helper'):
            self.set_status('an AUR helper is required to install from AUR (pikaur/yay/paru)')
            return
        install_names = [pkg['name'] for pkg in install_pkgs]
        remove_names = [pkg['name'] for pkg in remove_pkgs]
        try:
            if install_names:
                build_install_argv(install_names)
            if remove_names:
                build_remove_argv(remove_names)
        except OsPkgError as exc:
            self.set_status('error: ' + str(exc))
            return
        if install_names and remove_names:
            title = 'Install and remove'
        elif install_names:
            title = 'Install'
        else:
            title = 'Remove'

        def work(report, abort):
            rc = install(install_names, report, abort) if install_names else 0
            if rc == 0 and remove_names:
                rc = remove(remove_names, report, abort)
            return rc

        self.run_op(title, work)

    def selected_pkgs(self):
        model, paths = self.tree.get_selection().get_selected_rows()
        result = []
        for path in paths:
            tree_iter = model.get_iter(path)
            pkg = model.get_value(tree_iter, self.COL_PKG)
            if pkg:
                result.append(pkg)
        return result

    def first_selected(self):
        pkgs = self.selected_pkgs()
        return pkgs[0] if pkgs else None

    def on_selection_changed(self, _selection=None):
        if self.selection_id:
            GLib.source_remove(self.selection_id)
        self.selection_id = GLib.timeout_add(50, self.apply_selection)

    def apply_selection(self):
        self.selection_id = 0
        pkg = self.first_selected()
        if pkg:
            self.info.show(pkg)
        self.update_counts()
        return GLib.SOURCE_REMOVE

    def update_counts(self):
        shown = self.filter.iter_n_children(None)
        selected = len(self.selected_pkgs())
        marked = len(self.pending_install) + len(self.pending_remove)
        self.counts_text = f'{shown} shown · {selected} selected · {marked} marked'
        self.update_actions()
        self.refresh_status()

    def set_status(self, text):
        self.op_status = text
        self.refresh_status()

    def note_activity(self, line):
        if Ops.busy.locked() and line.strip():
            self.set_status(line.strip())

    def refresh_status(self):
        if Ops.busy.locked():
            parts = [self.op_status or 'running…']
        else:
            parts = [part for part in (self.op_status, self.counts_text, self.env_text) if part]
        self.status.set_text(' · '.join(parts))

    def update_actions(self):
        install, remove = len(self.pending_install), len(self.pending_remove)
        total = install + remove
        busy = Ops.busy.locked()
        if install and remove:
            self.btn_apply.set_label(f'Install and remove ({total})')
        elif install:
            self.btn_apply.set_label(f'Install ({install})')
        elif remove:
            self.btn_apply.set_label(f'Remove ({remove})')
        else:
            self.btn_apply.set_label('Apply')
        self.btn_apply.set_sensitive(bool(total) and not busy)
        self.btn_cancel.set_sensitive(bool(total) and not busy)
        self.btn_abort.set_sensitive(busy)

    def apply_panel_position(self):
        """Left panel — a fraction of the window width (state.conf.list_frac)."""
        width = self.win.get_allocated_width()
        if width > 1:
            self.paned_h.set_position(int(width * state.conf.list_frac))
        return GLib.SOURCE_REMOVE

    def focus_search(self):
        self.entry_search.grab_focus()
        return GLib.SOURCE_REMOVE

    def on_abort(self, _button=None):
        Ops.abort.set()
        if Ops.current is not None:
            Ops.current.abort()
        self.set_status('interrupt requested…')

    def on_search_changed(self, _entry):
        if self.debounce_id:
            GLib.source_remove(self.debounce_id)
        self.debounce_id = GLib.timeout_add(state.conf.search_debounce_ms, self.apply_filter)

    def apply_filter(self):
        self.debounce_id = 0
        state.query_text = self.entry_search.get_text().strip().lower()
        self.filter.refilter()
        self.update_counts()
        self.aur_search_async()
        return GLib.SOURCE_REMOVE

    def on_key_press(self, _widget, event):
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        if event.keyval == Gdk.KEY_F and ctrl:
            self.entry_search.grab_focus()
            return True
        if (event.keyval == Gdk.KEY_r and ctrl) or event.keyval == Gdk.KEY_F5:
            self.on_reload_lists()
            return True
        if event.keyval == Gdk.KEY_u and ctrl:
            self.on_update_system()
            return True
        if event.keyval == Gdk.KEY_q and ctrl:
            self.win.destroy()
            return True
        if event.keyval == Gdk.KEY_Escape and not Ops.busy.locked():
            # during an operation Esc goes to the program in the console; an accidental
            # interruption leaves db.lck — so interruption is only via the "Abort" button
            self.tree.get_selection().unselect_all()
            return True
        return False

    def startup_fill(self):
        self.set_status('loading lists…')

        def load():
            try:
                installed = installed_map()
                installed_desc = installed_descriptions()
            except Exception as exc:
                installed, installed_desc = {}, {}
                GLib.idle_add(self.report_load_error, 'installed: ' + str(exc))
            GLib.idle_add(self.fill_packages, installed, installed_desc)
            try:
                repos = repo_list()
                desc = repo_descriptions()
            except Exception as exc:
                GLib.idle_add(self.report_load_error, str(exc))
                repos, desc = [], {}
            GLib.idle_add(self.merge_packages, repos, desc)
            try:
                state.groups = groups()
            except Exception:
                state.groups = {}

        threading.Thread(target=load, daemon=True).start()
        self.background_sync()
        self.aur_sync()

    def report_load_error(self, message):
        self.logpanel.report('list loading error: ' + message, 'err')
        return GLib.SOURCE_REMOVE

    def background_sync(self):
        """Background database sync on every startup: sudo -n, no console.
        If the sudo password is not cached — the databases will sync at the first
        install or update, where the password is entered in the "Console" tab."""
        if not state.conf.auto_sync:
            return

        def worker():
            if not internet_available():
                GLib.idle_add(self.after_background_sync, 1, '', False)
                return
            GLib.idle_add(self.set_status, 'synchronizing package databases…')
            rc, _out, err = run(['sudo', '-n', 'pacman', '-Sy'], timeout=300)
            GLib.idle_add(self.after_background_sync, rc, err.strip(), True)

        threading.Thread(target=worker, daemon=True).start()

    def aur_sync(self):
        """Compare installed AUR packages against AUR at startup (without updating)."""
        if not state.conf.auto_sync:
            return

        def worker():
            for _ in range(30):  # wait for the installed list to load (up to ~15 s)
                if state.installed_map:
                    break
                time.sleep(0.5)
            if not internet_available():
                return
            try:
                aur_update_check(self.logpanel.report)
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def after_background_sync(self, rc, error, online=True):
        if rc == 0:
            self.logpanel.report('background database sync: done')
            self.set_status('package databases synchronized')

            def reload():
                try:
                    repos = repo_list()
                    desc = repo_descriptions()
                except Exception:
                    return
                GLib.idle_add(self.merge_packages, repos, desc)

            threading.Thread(target=reload, daemon=True).start()
        elif not online:
            self.set_status('internet connection failure')
            self.logpanel.report('internet connection failure — package databases were not synchronized',
                                 'warn')
        else:
            reason = error.splitlines()[-1] if error.strip() else f'code {rc}'
            self.set_status('auto-sync of databases failed: ' + reason
                            + ' — the databases will sync at the first install or update')
            self.logpanel.report('background database sync: ' + reason, 'warn')
        return GLib.SOURCE_REMOVE

    def fill_packages(self, mapping=None, desc=None):
        if mapping is not None:
            state.installed_map = mapping
        if desc is not None:
            state.installed_desc = desc
        self.refresh_store()
        self.set_status('')
        return GLib.SOURCE_REMOVE

    def merge_packages(self, repos=None, desc=None):
        if repos is not None:
            state.repo_list = repos
        if desc is not None:
            state.repo_desc = desc
        self.refresh_store()
        self.set_status('')
        return GLib.SOURCE_REMOVE

    def merged_packages(self):
        by_name = {}
        for pkg in state.repo_list:
            by_name.setdefault(pkg['name'], pkg)
        packages, seen = [], set()
        for name in sorted(state.installed_map):
            version, reason = state.installed_map[name]
            base = by_name.get(name)
            if base:
                item = dict(base)
            else:
                item = {'name': name, 'version': version,
                        'repo': 'aur' if reason == 'foreign' else 'local'}
            item['installed_version'] = version
            item['reason'] = reason
            item['desc'] = (state.installed_desc.get(name)
                            or state.repo_desc.get(name, '') or item.get('desc', ''))
            packages.append(item)
            seen.add(name)
        for pkg in state.repo_list:
            if pkg['name'] in seen:
                continue
            item = dict(pkg)
            item['desc'] = state.repo_desc.get(item['name'], '') or item.get('desc', '')
            packages.append(item)
        return packages

    def refresh_store(self):
        self.fill_store(self.merged_packages())
        self.update_subtitle()

    def fill_store(self, packages):
        """A new ListStore with model swapping: clear() under a filter is too slow."""
        self.fill_gen += 1
        gen = self.fill_gen
        self.pkg_names = set()
        self.pending_install.clear()
        self.pending_remove.clear()
        rows = []
        for pkg in packages:
            pkg['pending'] = ''
            self.pkg_names.add(pkg['name'])
            rows.append(self.make_row(pkg))
        iterator = iter(rows)
        new_store = Gtk.ListStore(str, str, str, str, bool, object, int)
        new_store.set_sort_func(self.COL_SOURCE, self.source_sort_func, None)
        new_filter = new_store.filter_new()
        new_filter.set_visible_func(self.visible_func)

        def step():
            if gen != self.fill_gen:
                return GLib.SOURCE_REMOVE
            for _ in range(2000):
                try:
                    new_store.append(next(iterator))
                except StopIteration:
                    if self.store is not None:
                        old_sort = self.store.get_sort_column_id()
                    else:
                        old_sort = (None, None)
                    self.tree.set_model(new_filter)
                    self.store = new_store
                    self.filter = new_filter
                    if isinstance(old_sort[0], int) and old_sort[0] >= 0:
                        new_store.set_sort_column_id(old_sort[0], old_sort[1])
                    self.update_counts()
                    return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE

        GLib.idle_add(step)

    def update_subtitle(self):
        helper = state.env.get('helper') or 'none'
        self.env_text = (f"{len(state.installed_map)} installed · "
                         f"{len(state.repo_list)} in repositories · AUR helper: {helper}")
        self.refresh_status()

    def clear_aur_results(self):
        tree_iter = self.store.get_iter_first()
        while tree_iter:
            next_iter = self.store.iter_next(tree_iter)
            pkg = self.store.get_value(tree_iter, self.COL_PKG)
            if pkg and pkg.get('is_aur_result'):
                self.pkg_names.discard(pkg['name'])
                self.store.remove(tree_iter)
            tree_iter = next_iter

    def aur_search_async(self):
        term = state.query_text
        self.query_token += 1
        token = self.query_token
        if len(term) < 2:
            self.clear_aur_results()
            self.update_counts()
            return

        def worker():
            try:
                rows = aur_search(term)
                error = ''
            except Exception as exc:
                rows, error = [], str(exc)
            GLib.idle_add(self.fill_aur_results, token, rows, error)

        threading.Thread(target=worker, daemon=True).start()

    def fill_aur_results(self, token, rows, error):
        if token != self.query_token:
            return GLib.SOURCE_REMOVE
        self.clear_aur_results()
        if error:
            self.logpanel.report('AUR: ' + error, 'err')
            self.update_counts()
            return GLib.SOURCE_REMOVE
        for pkg in rows:
            name = pkg.get('name', '')
            if not name or name in self.pkg_names:
                continue
            item = dict(pkg)
            item['pending'] = ''
            item['is_aur_result'] = True
            self.store.append(self.make_row(item))
            self.pkg_names.add(name)
        self.update_counts()
        if len(rows) >= 500:
            self.logpanel.report('AUR: showing the first 500 results — refine the query', 'warn')
        return GLib.SOURCE_REMOVE

    def run_op(self, title, func, after=None):
        if not Ops.busy.acquire(blocking=False):
            self.set_status('another operation is already running')
            return
        Ops.abort.clear()
        Ops.input = False
        self.set_status(title + '…')
        self.logpanel.header(title)
        self.logpanel.begin_op()
        self.info.begin_operation()
        self.set_busy(True)

        def work():
            try:
                rc = func(self.logpanel.report, Ops.abort)
            except Exception as exc:
                self.logpanel.report('error: ' + str(exc), 'err')
                rc = 1
            finally:
                Ops.busy.release()
                Ops.current = None
            GLib.idle_add(self.after_op, rc, after)

        threading.Thread(target=work, daemon=True).start()

    def set_busy(self, busy):
        for button in self.action_buttons:
            button.set_sensitive(not busy)
        self.update_actions()

    def after_op(self, rc, after):
        self.set_busy(False)
        self.logpanel.end_op()
        self.set_status('done' if rc == 0 else f'finished with code {rc}')
        self.logpanel.report('✔ done' if rc == 0 else f'✖ finished with code {rc}',
                             'out' if rc == 0 else 'err')
        if after:
            after()
        else:
            self.reload_installed()
        return GLib.SOURCE_REMOVE

    def reload_installed(self):
        def worker():
            try:
                mapping = installed_map()
                desc = installed_descriptions()
            except Exception as exc:
                self.logpanel.report('list refresh: ' + str(exc), 'err')
                return
            GLib.idle_add(self.fill_packages, mapping, desc)
        threading.Thread(target=worker, daemon=True).start()

    def reload_all(self):
        def worker():
            try:
                mapping = installed_map()
                desc = installed_descriptions()
                repos = repo_list()
                repo_desc = repo_descriptions()
            except Exception as exc:
                self.logpanel.report('lists refresh: ' + str(exc), 'err')
                return
            GLib.idle_add(self.apply_reload, mapping, desc, repos, repo_desc)
        threading.Thread(target=worker, daemon=True).start()

    def apply_reload(self, mapping, desc, repos, repo_desc):
        state.installed_map = mapping
        state.installed_desc = desc
        state.repo_list = repos
        state.repo_desc = repo_desc
        self.repo_rank = self.build_repo_rank()
        self.refresh_store()
        self.set_status('lists re-read')
        return GLib.SOURCE_REMOVE

    def on_reload_lists(self, _button=None):
        """Re-read the package lists from the local databases (Ctrl+R / F5), without -Sy."""
        self.set_status('re-reading package lists…')
        self.reload_all()

    def on_update_system(self, _button=None):
        self.run_op('System update', update_system)

    def open_local_file(self, path):
        self.run_op('File install',
                    lambda report, abort: install_local(path, report, abort))

    def open_rollback(self):
        self.info.show_page('rollback', RollbackPage(self))

    def open_downgrade(self):
        if not shutil.which('downgrade'):
            if not self.ask_install_downgrade():
                return
            self.run_op('Installing downgrade',
                        lambda report, abort: install(['downgrade'], report, abort),
                        after=self.show_downgrade_if_installed)
            return
        self.info.show_page('downgrade', DowngradePage(self))

    def ask_install_downgrade(self):
        if not state.env.get('helper'):
            self.set_status('downgrade not found; an AUR helper is required to install it (pikaur/yay/paru)')
            return False
        dialog = Gtk.MessageDialog(transient_for=self.win, modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.NONE,
                                   text='The downgrade utility was not found')
        dialog.format_secondary_text('Install the downgrade package from AUR?')
        dialog.add_button('Cancel', Gtk.ResponseType.CANCEL)
        dialog.add_button('Install', Gtk.ResponseType.OK)
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.OK

    def show_downgrade_if_installed(self):
        if shutil.which('downgrade'):
            self.info.show_page('downgrade', DowngradePage(self))

    def open_config(self):
        self.info.show_page('config', ConfigPage(self))

    def open_file_search(self):
        self.info.show_page('filesearch', FileSearchPage(self))

    def open_sizes(self):
        self.info.show_page('sizes', SizesPage(self))

    def open_rebuild_aur(self):
        foreign = [name for name, (_v, reason) in state.installed_map.items()
                   if reason == 'foreign']
        if not state.env.get('helper'):
            self.set_status('an AUR helper is required to rebuild AUR (pikaur/yay/paru)')
            return
        if not foreign:
            self.set_status('no AUR packages installed')
            return
        self.info.show_page('rebuild',
                            RebuildAurPage(self, sorted(foreign)))

    def open_history(self):
        self.info.show_page('history', HistoryPage(self))

    def open_pacman_help(self):
        self.info.show_page('pacmanhelp', PacmanHelpPage(self))

    def open_pacman_fix(self):
        self.info.show_page('pacmanfix', PacmanFixPage(self))

    def on_destroy(self, *_args):
        Ops.abort.set()
        if Ops.current is not None:
            Ops.current.abort()
        Gtk.main_quit()
        return False


class RebuildAurPage(Gtk.Box):
    def __init__(self, main, names):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.store = Gtk.ListStore(str)
        for name in names:
            self.store.append([name])
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        self.tree.append_column(Gtk.TreeViewColumn('Package', Gtk.CellRendererText(), text=0))
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.tree)
        self.pack_start(scroll, True, True, 0)
        hint = Gtk.Label(label='Mark packages for rebuilding.', halign=Gtk.Align.START)
        hint.get_style_context().add_class('dim')
        self.pack_start(hint, False, False, 0)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        run = Gtk.Button(label='Rebuild')
        close = Gtk.Button(label='Close')
        run.connect('clicked', self.on_run)
        close.connect('clicked', lambda _b: main.info.close_page('rebuild'))
        actions.pack_end(close, False, False, 0)
        actions.pack_end(run, False, False, 0)
        self.pack_start(actions, False, False, 0)
        self.show_all()

    def on_run(self, _button):
        model, paths = self.tree.get_selection().get_selected_rows()
        names = [model.get_value(model.get_iter(path), 0) for path in paths]
        if not names:
            return
        self.main.run_op('AUR rebuild',
                         lambda report, abort: rebuild_aur(names, report, abort))


class DowngradePage(Gtk.Box):
    """Version downgrade of an arbitrary package with the downgrade utility."""

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.entry = Gtk.Entry(placeholder_text='Package name…')
        self.entry.connect('activate', self.on_run)
        self.pack_start(self.entry, False, False, 0)
        hint = Gtk.Label(halign=Gtk.Align.START)
        hint.set_markup("<span alpha='55%'>The version is chosen in the console; root privileges are required.</span>")
        hint.set_line_wrap(True)
        self.pack_start(hint, False, False, 0)
        self.label = Gtk.Label(label='', halign=Gtk.Align.START)
        self.pack_start(self.label, False, False, 0)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        run = Gtk.Button(label='Run downgrade')
        close = Gtk.Button(label='Close')
        run.connect('clicked', self.on_run)
        close.connect('clicked', lambda _b: main.info.close_page('downgrade'))
        actions.pack_end(close, False, False, 0)
        actions.pack_end(run, False, False, 0)
        self.pack_start(actions, False, False, 0)
        self.show_all()
        GLib.idle_add(lambda: (self.entry.grab_focus(), False)[1])

    def on_run(self, _widget=None):
        name = self.entry.get_text().strip()
        if not name:
            self.label.set_text('Specify a package name')
            return
        if not PKGNAME_RE.match(name):
            self.label.set_text('Invalid package name: ' + name)
            return
        self.main.run_op('downgrade ' + name,
                         lambda report, abort: run_downgrade(name, report, abort))


class RollbackPage(Gtk.Box):
    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.combo = Gtk.ComboBoxText()
        for key, title in (('all', 'All changes'), ('installed', 'Installed'),
                           ('removed', 'Removed'), ('upgraded', 'Upgraded'),
                           ('downgraded', 'Downgraded')):
            self.combo.append(key, title)
        self.combo.set_active_id('all')
        self.combo.connect('changed', lambda _c: self.filter.refilter())
        toolbar.pack_start(self.combo, False, False, 0)
        self.entry = Gtk.SearchEntry(placeholder_text='Package name…')
        self.entry.connect('search-changed', lambda _e: self.filter.refilter())
        toolbar.pack_start(self.entry, True, True, 0)
        self.pack_start(toolbar, False, False, 0)
        self.store = Gtk.ListStore(str, str, str, str, object)
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self.visible)
        self.tree = Gtk.TreeView(model=self.filter)
        self.tree.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
        for index, title in enumerate(('Date', 'Action', 'Package', 'Version')):
            self.tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index))
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.tree)
        self.pack_start(scroll, True, True, 0)
        self.summary = Gtk.Label(halign=Gtk.Align.START)
        self.summary.set_line_wrap(True)
        self.pack_start(self.summary, False, False, 0)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_rollback = Gtk.Button(label='Roll back selected')
        self.btn_rollback.connect('clicked', self.on_rollback)
        self.btn_reload = Gtk.Button(label='Re-read the log')
        self.btn_reload.connect('clicked', lambda _b: self.load())
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('rollback'))
        actions.pack_start(self.btn_rollback, False, False, 0)
        actions.pack_start(self.btn_reload, False, False, 0)
        actions.pack_end(close, False, False, 0)
        self.pack_start(actions, False, False, 0)
        self.show_all()
        self.load()

    def visible(self, model, tree_iter, data=None):
        action = self.combo.get_active_id() or 'all'
        if action != 'all' and model.get_value(tree_iter, 1) != action:
            return False
        needle = self.entry.get_text().strip().lower()
        return not needle or needle in model.get_value(tree_iter, 2).lower()

    def load(self):
        self.summary.set_text('Reading pacman.log…')

        def worker():
            try:
                events = parse_pacman_log()
                error = ''
            except Exception as exc:
                events, error = [], str(exc)
            GLib.idle_add(self.fill, events, error)

        threading.Thread(target=worker, daemon=True).start()

    def fill(self, events, error):
        self.store.clear()
        for event in events:
            self.store.append([event['ts'][:19].replace('T', ' '),
                               event['action'], event['name'], event['detail'], event])
        self.summary.set_text(error or f'changes in the log: {len(events)}')
        self.filter.refilter()
        return GLib.SOURCE_REMOVE

    def on_rollback(self, _button=None):
        model, paths = self.tree.get_selection().get_selected_rows()
        selected = [model.get_value(model.get_iter(path), 4) for path in paths]
        if not selected:
            self.summary.set_text('Select changes')
            return
        plan = plan_rollback(selected)
        total = (len(plan['removes']) + len(plan['installs'])
                 + len(plan['downgrades']) + len(plan['upgrades']))
        skipped = '; '.join(f'{name} — {reason}' for name, reason in plan['skipped'])
        if total == 0:
            self.summary.set_text('No reversible operations for the selected changes'
                                  + (': ' + skipped if skipped else ''))
            return
        text = (f"remove: {len(plan['removes'])} · restore: {len(plan['installs'])} · "
                f"downgrade: {len(plan['downgrades'])} · upgrade: {len(plan['upgrades'])}"
                + (f' · skipped: {skipped}' if skipped else ''))
        self.summary.set_text(text)
        self.main.run_op('System rollback',
                         lambda report, abort: execute_rollback(plan, report, abort),
                         after=self.load)


class ConfigPage(Gtk.Box):
    FILES = (
        '/etc/pacman.conf', '/etc/pacman.d/mirrorlist', '/etc/makepkg.conf',
        '~/.config/paru/paru.conf', '~/.config/yay/config.json',
        '~/.config/pikaur.conf', '/etc/xdg/reflector/reflector.conf',
        '/etc/pacman-mirrors.conf',
    )

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.paths = [path for path in self.FILES if os.path.exists(os.path.expanduser(path))]
        self.store = Gtk.ListStore(str)
        for path in self.paths:
            self.store.append([path])
        self.tree = Gtk.TreeView(model=self.store)
        self.tree.append_column(Gtk.TreeViewColumn('File', Gtk.CellRendererText(), text=0))
        self.tree.connect('row-activated', lambda _v, _p, _c: self.on_open(None))
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.tree)
        self.pack_start(scroll, True, True, 0)
        hint = Gtk.Label(halign=Gtk.Align.START)
        hint.set_markup("<span alpha='55%'>Files are opened with the application assigned "
                        "by the DE; for system files pkexec (polkit) is requested."
                        "</span>")
        hint.set_line_wrap(True)
        self.pack_start(hint, False, False, 0)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        open_button = Gtk.Button(label='Open')
        close = Gtk.Button(label='Close')
        open_button.connect('clicked', self.on_open)
        close.connect('clicked', lambda _b: main.info.close_page('config'))
        actions.pack_end(close, False, False, 0)
        actions.pack_end(open_button, False, False, 0)
        self.pack_start(actions, False, False, 0)
        self.show_all()

    def on_open(self, _button):
        model, tree_iter = self.tree.get_selection().get_selected()
        if tree_iter is None:
            return
        path = os.path.expanduser(model.get_value(tree_iter, 0))
        if not os.path.exists(path):
            self.main.set_status('file not found: ' + path)
            return
        if open_in_gui_editor(path, self.main.logpanel.report):
            self.main.set_status('opened in editor: ' + os.path.basename(path))


class HistoryPage(Gtk.Box):
    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        store = Gtk.ListStore(str, str, str, str)
        for record in hist_read(1000):
            store.append([record.get('ts', ''), record.get('op', ''),
                          str(record.get('rc', '')), ' '.join(record.get('argv', []))])
        tree = Gtk.TreeView(model=store)
        for index, title in enumerate(('Time', 'Operation', 'Code', 'Command')):
            tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index))
        scroll = Gtk.ScrolledWindow()
        scroll.add(tree)
        self.pack_start(scroll, True, True, 0)
        footer = Gtk.Label(label=HIST_PATH, halign=Gtk.Align.START, selectable=True)
        footer.get_style_context().add_class('dim')
        self.pack_start(footer, False, False, 0)
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('history'))
        self.pack_end(close, False, False, 0)
        self.show_all()


class SizesPage(Gtk.Box):
    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.store = Gtk.ListStore(str, str)
        tree = Gtk.TreeView(model=self.store)
        tree.append_column(Gtk.TreeViewColumn('Package', Gtk.CellRendererText(), text=0))
        tree.append_column(Gtk.TreeViewColumn('Size', Gtk.CellRendererText(), text=1))
        scroll = Gtk.ScrolledWindow()
        scroll.add(tree)
        self.pack_start(scroll, True, True, 0)
        self.label = Gtk.Label(label='Loading…', halign=Gtk.Align.START)
        self.pack_start(self.label, False, False, 0)
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('sizes'))
        self.pack_end(close, False, False, 0)
        self.show_all()
        self.load()

    def load(self):
        if not has_tool('expac'):
            self.label.set_text('expac is required (package: expac)')
            return

        def worker():
            try:
                sizes = installed_sizes()
                error = ''
            except Exception as exc:
                sizes, error = {}, str(exc)
            GLib.idle_add(self.fill, sizes, error)

        threading.Thread(target=worker, daemon=True).start()

    def fill(self, sizes, error):
        self.store.clear()
        if error:
            self.label.set_text('Error: ' + error)
            return GLib.SOURCE_REMOVE
        for name, size in sorted(sizes.items(), key=lambda item: item[1], reverse=True):
            self.store.append([name, human_size(size)])
        self.label.set_text(f'packages: {len(sizes)}')
        return GLib.SOURCE_REMOVE


class FileSearchPage(Gtk.Box):
    """Search for the file owner via pacman -Qo; the file must exist."""

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.token = 0
        self.debounce_id = 0
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.entry = Gtk.SearchEntry(
            placeholder_text='/path/to/file — which package owns it (pacman -Qo)')
        self.entry.connect('search-changed', self.on_search_changed)
        self.entry.connect('activate', self.on_search_now)
        self.pack_start(self.entry, False, False, 0)
        self.store = Gtk.ListStore(str, str, str)
        tree = Gtk.TreeView(model=self.store)
        for index, title in enumerate(('Package', 'File', 'Version')):
            tree.append_column(Gtk.TreeViewColumn(title, Gtk.CellRendererText(), text=index))
        copy_selected = make_tree_copyable(tree, (1,))  # the file path is copied
        scroll = Gtk.ScrolledWindow()
        scroll.add(tree)
        self.pack_start(scroll, True, True, 0)
        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.label = Gtk.Label(label='', halign=Gtk.Align.START)
        self.label.set_hexpand(True)
        bottom.pack_start(self.label, True, True, 0)
        btn_copy = Gtk.Button(label='Copy')
        btn_copy.set_tooltip_text('Copy the selected paths (Ctrl+C)')
        btn_copy.connect('clicked', lambda _b: copy_selected())
        bottom.pack_end(btn_copy, False, False, 0)
        self.pack_start(bottom, False, False, 0)
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('filesearch'))
        self.pack_end(close, False, False, 0)
        self.show_all()

    def on_search_changed(self, _entry):
        if self.debounce_id:
            GLib.source_remove(self.debounce_id)
        self.debounce_id = GLib.timeout_add(400, self.start_search)

    def on_search_now(self, *_args):
        if self.debounce_id:
            GLib.source_remove(self.debounce_id)
            self.debounce_id = 0
        self.start_search()

    def start_search(self):
        self.debounce_id = 0
        pattern = self.entry.get_text().strip()
        self.token += 1
        token = self.token
        if not pattern:
            self.store.clear()
            self.label.set_text('')
            return GLib.SOURCE_REMOVE
        self.label.set_text('pacman -Qo…')

        def worker():
            try:
                owner, error = file_owner_query(pattern)
            except Exception as exc:
                owner, error = None, str(exc)
            GLib.idle_add(self.fill, token, owner, error)

        threading.Thread(target=worker, daemon=True).start()
        return GLib.SOURCE_REMOVE

    def fill(self, token, owner, error):
        if token != self.token:
            return GLib.SOURCE_REMOVE
        self.store.clear()
        if error:
            self.label.set_text('Error: ' + error)
            return GLib.SOURCE_REMOVE
        name, version, path = owner
        self.store.append([name, path, version])
        self.label.set_text(f'{path} is owned by {name} {version}'.strip())
        return GLib.SOURCE_REMOVE


# ---------------- pacman help and diagnostics ----------------

PACMAN_HELP = (
    ('Queries (installed packages)', (
        ('pacman -Q', 'list installed packages'),
        ('pacman -Qe', 'explicitly installed (not as dependencies)'),
        ('pacman -Qdt', 'orphaned packages — needed by no installed package'),
        ('pacman -Qs text', 'search among installed'),
        ('pacman -Qi package', 'details about an installed package'),
        ('pacman -Ql package', 'which files a package installed'),
        ('pacman -Qo /path/file', 'which installed package owns a file'),
        ('pacman -Qk', 'check the file integrity of installed packages'),
        ('pacman -Qm', 'packages outside the repositories (AUR, manually built)'),
        ('pacman -Qu', 'packages with available updates'),
    )),
    ('Install and update', (
        ('pacman -Syu', 'FULL update: databases + all packages (the main command)'),
        ('pacman -S package', 'install/reinstall from the repository'),
        ('pacman -S --needed package', 'install only if not yet installed'),
        ('pacman -U ./file.pkg.tar.zst', 'install a local package archive'),
        ('pacman -Ss text', 'search the repositories'),
        ('pacman -Si package', 'details about a package from the repository'),
        ('pacman -Fy', 'download the repository file database (for pacman -F)'),
        ('pacman -F /path/file', 'which REPOSITORY package contains a file (before install)'),
    )),
    ('Remove and cache', (
        ('pacman -R package', 'remove a package'),
        ('pacman -Rs package', 'remove with unneeded dependencies'),
        ('pacman -Rns package', 'remove + dependencies + the package saved configs'),
        ('pacman -Sc', 'clean the cache: keep only the current versions'),
        ('pacman -Scc', 'clean the cache completely'),
        ('paccache -r', 'clean the cache, keeping the 3 latest versions (pacman-contrib)'),
        ('pacman -D --asdeps package', 'mark "installed as a dependency"'),
        ('pacman -D --asexplicit package', 'mark "explicitly installed"'),
    )),
    ('Configuration and diagnostics', (
        ('pacman-conf --repo-list', 'show the repositories from pacman.conf'),
        ('pacman -Sl', 'all packages of all repositories'),
        ('pacman -Sg group', 'group contents (for example: pacman -Sg gnome)'),
        ('pacdiff', 'compare and merge .pacnew/.pacsave (pacman-contrib)'),
        ('checkupdates', 'show updates without touching the databases (pacman-contrib)'),
        ('pactree package', 'dependency tree (pacman-contrib)'),
    )),
)


class PacmanHelpPage(Gtk.Box):
    """A structured cheat sheet of the main pacman commands."""

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        self.entry = Gtk.SearchEntry(placeholder_text='Filter commands…')
        self.entry.connect('search-changed', lambda _e: self.filter.refilter())
        self.pack_start(self.entry, False, False, 0)
        self.store = Gtk.ListStore(str, str, int)
        for section, rows in PACMAN_HELP:
            self.store.append(('', '── ' + section + ' ──', Pango.Weight.BOLD))
            for command, desc in rows:
                self.store.append((command, desc, Pango.Weight.NORMAL))
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self.visible)
        tree = Gtk.TreeView(model=self.filter)
        command_renderer = Gtk.CellRendererText()
        command_renderer.set_property('family', 'monospace')
        column = Gtk.TreeViewColumn('Command', command_renderer, text=0, weight=2)
        column.set_min_width(230)
        tree.append_column(column)
        tree.append_column(Gtk.TreeViewColumn('What it does',
                                              Gtk.CellRendererText(), text=1, weight=2))
        scroll = Gtk.ScrolledWindow()
        scroll.add(tree)
        self.pack_start(scroll, True, True, 0)
        note = Gtk.Label(halign=Gtk.Align.START)
        note.set_markup("<span alpha='55%'>A partial update (pacman -Sy without -u) breaks "
                        "the system — only a full pacman -Syu. AUR operations are handled "
                        "by the installed AUR helper (pikaur/yay/paru) — they take the same flags: "
                        "-S, -Ss, -Syu, -Qua.</span>")
        note.set_line_wrap(True)
        self.pack_start(note, False, False, 0)
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('pacmanhelp'))
        self.pack_end(close, False, False, 0)
        self.show_all()

    def visible(self, model, tree_iter, data=None):
        needle = self.entry.get_text().strip().lower()
        if not needle:
            return True
        command = (model.get_value(tree_iter, 0) or '').lower()
        desc = (model.get_value(tree_iter, 1) or '').lower()
        return needle in command or needle in desc


LOG_SIGNATURE_RE = re.compile(
    r'invalid or corrupted package \(PGP signature\)|signatures are required'
    r'|requires manually importing|could not be locally signed'
    r'|signature from .+ is (invalid|unknown trust|marginally trusted)', re.I)
LOG_CONFLICT_RE = re.compile(r'conflicting files|exists in filesystem', re.I)
LOG_DEP_RE = re.compile(r'could not determine dependencies', re.I)


def pacman_diagnostics():
    """Package management diagnostics: mirrors, keyrings,
    the log, broken cache archives, .pacnew. Each item has a fix button
    that works independently of its status."""
    findings = []

    def add(status, title, detail, fix_title=None, fix=None, paths=None):
        finding = {'status': status, 'title': title, 'detail': detail}
        if fix_title and fix is not None:
            finding['fix_title'] = fix_title
            finding['fix'] = fix
        if paths:
            finding['paths'] = paths
        findings.append(finding)

    # mirrors
    repos = repo_order()
    if not repos:
        add('warn', 'Mirrors', 'pacman.conf contains no repository')
    includes = conf_repo_includes()
    package_repos, unowned, bare = {}, {}, []
    for repo in repos:
        owner = ''
        for path in includes.get(repo, []):
            owner = package_of_file(path)
            if owner:
                entry = package_repos.setdefault(owner, {'repos': []})
                if repo not in entry['repos']:
                    entry['repos'].append(repo)
                break
        if not owner:
            paths = includes.get(repo, [])
            if paths:
                unowned.setdefault(paths[0], []).append(repo)
            else:
                bare.append(repo)
    for package, entry in package_repos.items():
        repos_line = ', '.join(entry['repos'])
        probe = entry['repos'][0]
        servers = repo_servers(probe)
        if not servers:
            add('warn', f'Mirrors [{package}]', f'repositories: {repos_line} · '
                'no Server= found — check the repository section and mirrorlist',
                'Reinstall mirrors', functools.partial(run_mirror_reinstall, package))
            continue
        ok, _seconds, url = mirror_check_one(servers[0], probe, timeout_s=6)
        detail = (f'repositories: {repos_line} · mirrors: {len(servers)}, '
                  f'first responds: {url}' if ok else
                  f'repositories: {repos_line} · mirrors: {len(servers)}, '
                  f'first does not respond: {servers[0]}')
        add('ok' if ok else 'warn', f'Mirrors [{package}]', detail,
            'Reinstall mirrors', functools.partial(run_mirror_reinstall, package))
    for path, repos_list in unowned.items():
        add('warn', f'Mirrors: {os.path.basename(path)}',
            f'repositories: {", ".join(repos_list)} · the file {path} does not belong to '
            'an installed package — mirrors are edited directly in the file')
    for repo in bare:
        servers = repo_servers(repo)
        if not servers:
            add('warn', f'Mirrors [{repo}]',
                'no Server= found — mirrors are set in pacman.conf, edit it')
            continue
        ok, _seconds, url = mirror_check_one(servers[0], repo, timeout_s=6)
        detail = (f'mirrors: {len(servers)}, first responds: {url}' if ok else
                  f'mirrors: {len(servers)}, first does not respond: {servers[0]}; '
                  'mirrors are set in pacman.conf')
        add('ok' if ok else 'warn', f'Mirrors [{repo}]', detail)
    # keyring
    gnupg = '/etc/pacman.d/gnupg/trustdb.gpg'
    keyrings = keyring_names()
    if not os.path.exists(gnupg):
        add('fail', 'Keyrings', f'{gnupg} not found — keyring not initialized',
            'Update all keys', run_keyring_fix)
    if not keyrings:
        add('fail', 'Keyrings', 'no keyring in /usr/share/pacman/keyrings',
            'Update all keys', run_keyring_fix)
    for keyring in keyrings:
        package = keyring_package(keyring)
        title = f'Keys [{keyring}]'
        if not package:
            add('fail', title,
                f'no installed package owns /usr/share/pacman/keyrings/{keyring}.gpg',
                'Update keys', functools.partial(run_keyring_fix_for, keyring))
            continue
        rc, out, _ = run(['pacman', '-Qi', package], timeout=30)
        if rc != 0:
            add('fail', title, f'package {package} is not installed',
                'Update keys', functools.partial(run_keyring_fix_for, keyring))
            continue
        installed_ver = parse_pacman_info(out).get('Version', '')
        rc2, out2, _ = run(['pacman', '-Si', package], timeout=30)
        repo_ver = parse_pacman_info(out2).get('Version', '') if rc2 == 0 else ''
        if repo_ver and installed_ver and vercmp(repo_ver, installed_ver) > 0:
            add('info', title,
                f'{package} {installed_ver} → {repo_ver} in the repository — will update with the system; '
                'on signature errors, update this keyring keys',
                'Update keys', functools.partial(run_keyring_fix_for, keyring))
        else:
            add('ok', title, f'{package} {installed_ver} is up to date',
                'Update keys', functools.partial(run_keyring_fix_for, keyring))
    if keyrings:
        add('info', 'Keys: all keyrings',
            'full key update: init → all keyring packages → populate → refresh-keys '
            '(order per ArchWiki, Pacman/Package signing)',
            'Update all keys', run_keyring_fix)
    # log: signature errors, file conflicts, dependencies
    try:
        recent = read_log_tail(log_file(), 512 * 1024).splitlines()[-500:]
    except OSError:
        recent = []
    if recent:
        sig = [line for line in recent if LOG_SIGNATURE_RE.search(line)]
        conflict = [line for line in recent if LOG_CONFLICT_RE.search(line)]
        dep = [line for line in recent if LOG_DEP_RE.search(line)]
        if sig:
            add('warn', 'Signature errors in pacman.log', sig[-1].strip(),
                'Update all keys', run_keyring_fix)
        if conflict:
            add('warn', 'File conflicts in pacman.log', conflict[-1].strip(),
                'Open .pacnew', open_pacnew_pairs)
        if dep:
            add('warn', 'Dependency errors in pacman.log', dep[-1].strip(),
                'Full update', update_system)
    else:
        add('info', 'pacman log', 'not readable: ' + log_file())
    # cache: broken archives
    broken = broken_cache_files()
    if broken:
        add('warn', 'Broken cache archives',
            f'broken archives: {len(broken)} (for example, {os.path.basename(broken[0])})',
            'Remove broken', functools.partial(run_clean_broken_cache, broken), paths=broken)
    else:
        add('ok', 'Broken cache archives', 'no broken archives found')
    # .pacnew
    files = pacnew_files()
    if files:
        add('info', '.pacnew/.pacsave files',
            f'{len(files)} item(s) — compare and merge by hand (first: {files[0]})',
            'Open in editor', open_pacnew_pairs)
    else:
        add('ok', '.pacnew/.pacsave files', 'no such files',
            'Open in editor', open_pacnew_pairs)
    return findings


class PacmanFixPage(Gtk.Box):
    MARKS = {'ok': ('✔', STATUS_COLORS['ok']), 'info': ('ℹ', STATUS_COLORS['info']),
             'warn': ('!!', STATUS_COLORS['warn']), 'fail': ('✖', STATUS_COLORS['fail'])}

    def __init__(self, main):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.main = main
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(8)
        self.set_margin_end(8)
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_check = Gtk.Button(label='Check')
        btn_check.set_tooltip_text('Run all checks again')
        btn_check.connect('clicked', lambda _b: self.load())
        top.pack_start(btn_check, False, False, 0)
        self.label = Gtk.Label(label='', halign=Gtk.Align.START)
        self.label.set_hexpand(True)
        top.pack_start(self.label, True, True, 0)
        close = Gtk.Button(label='Close')
        close.connect('clicked', lambda _b: main.info.close_page('pacmanfix'))
        top.pack_end(close, False, False, 0)
        self.pack_start(top, False, False, 0)
        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        scroll = Gtk.ScrolledWindow()
        scroll.add(self.rows_box)
        self.pack_start(scroll, True, True, 0)
        hint = Gtk.Label(halign=Gtk.Align.START)
        hint.set_markup("<span alpha='55%'>The recovery order is checked against pacman(8), "
                        "pacman-key(8), pacdiff(8) and ArchWiki. Fixes require sudo — "
                        "the password is entered in the \"Console\" tab.</span>")
        hint.set_line_wrap(True)
        self.pack_start(hint, False, False, 0)
        self.show_all()
        self.load()

    def load(self):
        self.label.set_text('Diagnostics…')

        def worker():
            try:
                findings = pacman_diagnostics()
                error = ''
            except Exception as exc:
                findings, error = [], str(exc)
            GLib.idle_add(self.fill, findings, error)

        threading.Thread(target=worker, daemon=True).start()

    def fill(self, findings, error):
        for child in self.rows_box.get_children():
            self.rows_box.remove(child)
        if error:
            self.label.set_text('Error: ' + error)
        else:
            problems = sum(1 for f in findings if f['status'] in ('warn', 'fail'))
            self.label.set_text(f'items: {len(findings)} · need attention: {problems}')
        for finding in findings:
            self.rows_box.pack_start(self.make_row(finding), False, False, 0)
        self.rows_box.show_all()
        return GLib.SOURCE_REMOVE

    def make_row(self, finding):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mark, color = self.MARKS.get(finding['status'], ('·', '#6a6a6a'))
        mark_label = Gtk.Label(halign=Gtk.Align.END, valign=Gtk.Align.START, width_chars=2)
        mark_label.set_markup(f'<span foreground="{color}"><b>{mark}</b></span>')
        row.pack_start(mark_label, False, False, 0)
        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        title = Gtk.Label(halign=Gtk.Align.START)
        title.set_markup('<b>' + GLib.markup_escape_text(finding['title']) + '</b>')
        detail = Gtk.Label(label=finding['detail'] or ' ', halign=Gtk.Align.START)
        detail.get_style_context().add_class('dim')
        detail.set_ellipsize(Pango.EllipsizeMode.END)
        detail.set_max_width_chars(90)
        detail.set_tooltip_text(finding['detail'])
        text_box.pack_start(title, False, False, 0)
        text_box.pack_start(detail, False, False, 0)
        row.pack_start(text_box, True, True, 0)
        if finding.get('fix_title'):
            button = Gtk.Button(label=finding['fix_title'])
            button.set_valign(Gtk.Align.CENTER)
            button.set_tooltip_text('Fix this item — regardless of its status')
            button.connect('clicked', lambda _b, f=dict(finding): self.main.run_op(
                f['fix_title'], f['fix'], after=self.load))
            row.pack_end(button, False, False, 0)
        return row


def report_startup_problems(window, problems):
    for problem in problems:
        window.logpanel.report(problem, 'warn')
    if problems:
        window.set_status(problems[0])
        window.info.begin_operation()


# ---------------- selfcheck ----------------

def selfcheck_run():
    checks = []
    state.env = detect_environment()

    def add(level, desc, ok, result=''):
        checks.append((level, desc, ok, result))

    add('hard', 'Python ≥ 3.10',
        sys.version_info >= (3, 10), sys.version.split()[0])
    add('hard' if GTK_OK else 'skip', 'GTK 3 available', GTK_OK, '')
    add('hard', 'pacman found', bool(state.env.get('pacman')), state.env.get('pacman'))
    cache_values = pacman_conf('CacheDir')
    add('hard', 'pacman-conf CacheDir', bool(cache_values), ' '.join(cache_values))
    rc, out, _ = run(['pacman-conf', '-r', 'core', 'Server'], timeout=15)
    add('hard', 'pacman-conf -r core Server', rc == 0 and bool(out.strip()),
        f'{len(out.splitlines())} mirrors' if rc == 0 else 'none — check pacman.conf')
    add('hard', 'Cache directory exists', os.path.isdir(cache_dir()), cache_dir())
    core_db = os.path.join(db_path(), 'sync', 'core.db')
    add('hard', 'sync/core.db database exists', os.path.exists(core_db), core_db)
    add('warn', 'pacman log is readable', os.access(log_file(), os.R_OK), log_file())
    add('info', 'sudo found', bool(shutil.which('sudo')),
        'without password' if sudo_ready() else 'password will be required')
    add('info', 'AUR helper', True, state.env.get('helper') or 'none')
    add('info', 'Version comparison', _ALPM is not None,
        'libalpm' if _ALPM is not None else 'fallback algorithm')
    missing = [tool for tool in OPTIONAL_TOOLS if not has_tool(tool)]
    add('info', 'Optional tools', True,
        'missing: ' + ', '.join(missing) if missing else 'all found')
    if state.conf.block_root:
        add('hard', 'Not running as root', os.geteuid() != 0, str(os.geteuid()))
    else:
        add('info', 'Running as root', True, 'allowed (block_root=false)')

    rc, out, _ = run(['pacman', '-Q'], timeout=30)
    add('hard', 'pacman -Q', rc == 0 and len(out.splitlines()) > 0,
        f'{len(out.splitlines())} lines' if rc == 0 else 'error')
    rc, out, _ = run(['pacman', '-Sl', '--color=never'], timeout=120)
    add('hard', 'pacman -Sl', rc == 0 and len(out.splitlines()) > 0,
        f'{len(out.splitlines())} lines' if rc == 0 else 'error')
    rc, out, _ = run(['pacman', '-Sgg'], timeout=60)
    parsed = sum(1 for line in out.splitlines() if len(line.split()) == 2)
    add('warn', 'pacman -Sgg', rc == 0 and parsed > 0, f'{parsed} lines')
    rc, out, _ = run(['pacman', '-Qi', 'pacman'], timeout=30)
    info = parse_pacman_info(out) if rc == 0 else {}
    add('hard', 'pacman -Qi pacman parses', bool(info.get('Name') and info.get('Version')),
        info.get('Version', 'none'))
    rc, out, _ = run(['pacman', '-Qu'], timeout=60)
    # code 1 means "no updates" — this is not an error
    add('hard', 'pacman -Qu', rc in (0, 1), f'{len(out.splitlines())} updates')
    helper = state.env.get('helper')
    if helper:
        rc, out, err = run([helper, '-Qua', '--color=never'], timeout=60)
        text = (out + err).lower()
        ok = rc in (0, 1) and 'invalid option' not in text
        add('warn', f'{helper} -Qua', ok, f'code {rc}')
    else:
        add('skip', 'AUR helper -Qua check', True, 'AUR helper not found')
    try:
        rows = aur_rpc({'v': '5', 'type': 'search', 'arg': 'paru', 'by': 'name'})
        add('warn', 'AUR RPC', len(rows) > 0, f'{len(rows)} results')
    except NetworkError as exc:
        add('skip', 'AUR RPC', True, str(exc))
    size_text = info.get('Installed Size', '')
    add('warn', 'pacman package size', bool(re.search(r'[0-9]', size_text)), size_text)
    try:
        count = len(os.listdir(cache_dir()))
        add('hard', 'Package cache accessible', True, f'{count} files')
    except OSError as exc:
        add('hard', 'Package cache accessible', False, str(exc))
    try:
        events = parse_pacman_log(50)
        add('hard', 'pacman.log parsing', True, f'{len(events)} events')
    except OsPkgError as exc:
        add('hard', 'pacman.log parsing', False, str(exc))
    try:
        os.makedirs(os.path.dirname(HIST_PATH), exist_ok=True)
        with open(HIST_PATH, 'a', encoding='utf-8'):
            pass
        add('warn', 'Operation history is writable', True, HIST_PATH)
    except OSError as exc:
        add('warn', 'Operation history is writable', False, str(exc))
    if has_tool('pacdiff'):
        rc, _out, _ = run(['pacdiff', '-o'], timeout=60)
        add('info', 'pacdiff -o', rc == 0, f'code {rc}')
    else:
        add('skip', 'pacdiff -o', True, 'not found')

    print(f'{"ID":4} {"STATUS":7} DESCRIPTION')
    print('-' * 76)
    hard_fail = 0
    for index, (level, desc, ok, result) in enumerate(checks, 1):
        if ok:
            status = 'SKIP' if level == 'skip' else 'PASS'
        else:
            status = 'FAIL' if level == 'hard' else 'WARN'
        if status == 'FAIL':
            hard_fail += 1
        print(f'{index:02d}   {status:7} {desc}' + (f' — {result}' if result else ''))
    print('-' * 76)
    print('all checks passed' if hard_fail == 0 else f'errors: {hard_fail}')
    return 0 if hard_fail == 0 else 3


# ---------------- entry points ----------------

USAGE = '''os-pkg.py — gui frontend for pacman

Usage:
  os-pkg.py                       open the window
  os-pkg.py update                full system update
  os-pkg.py maintain OPTION…      orphans|unlock|cache|keyring|pacnew
  os-pkg.py rollback [--yes]      rollback from pacman.log (without --yes — plan only)
  os-pkg.py selfcheck             environment check
  os-pkg.py PACKAGE.pkg.tar.zst   install a local file

Flags:
  --flag FLAG        pass a flag to pacman/AUR helper (may be repeated)
  --yes              execute the rollback (default — preview only)
  --help, -h         this help
'''

CLI_COMMANDS = ('gui', 'update', 'maintain', 'rollback', 'selfcheck')


def acquire_instance_lock():
    path = f'/tmp/{APP}-{os.getuid()}.lock'
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def parse_cli(argv):
    options = {'command': '', 'flags': [], 'items': [], 'file': '',
               'help': False, 'yes': False, 'error': ''}
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ('--help', '-h'):
            options['help'] = True
        elif arg == '--yes':
            options['yes'] = True
        elif arg == '--flag':
            index += 1
            if index < len(argv):
                options['flags'].append(argv[index])
            else:
                options['error'] = '--flag requires a value'
        elif arg.startswith('--flag='):
            options['flags'].append(arg.split('=', 1)[1])
        elif not options['command'] and arg in CLI_COMMANDS:
            options['command'] = arg
        elif options['command'] == 'maintain':
            options['items'].append(arg)
        elif not options['command'] and not options['file'] \
                and os.path.isfile(os.path.expanduser(arg)) \
                and '.pkg.tar' in os.path.basename(arg):
            options['file'] = os.path.expanduser(arg)
        elif '.pkg.tar' in os.path.basename(arg):
            options['error'] = f'package file not found: {arg}'
        else:
            options['error'] = f'unknown command or argument: {arg}'
        index += 1
    return options


def apply_cli_flags(options):
    if options['flags']:
        state.conf.extra_flags = [part for flag in options['flags']
                                  for part in shlex.split(flag)]


def cli_main(options):
    state.mode = 'cli'
    apply_cli_flags(options)
    state.env = detect_environment()
    command = options['command']
    if command != 'selfcheck':
        problems = startup_guards()
        if problems:
            print('\n'.join(problems), file=sys.stderr)
            return 3
    if command == 'update':
        return update_system(print_report, threading.Event())
    if command == 'selfcheck':
        return selfcheck_run()
    if command == 'maintain':
        runners = {key: func for key, _label, func in OPTION_ACTIONS}
        ids = [item for item in options['items'] if item in runners]
        unknown = [item for item in options['items'] if item not in runners]
        if unknown or not ids:
            if unknown:
                print('unknown options: ' + ', '.join(unknown), file=sys.stderr)
            print(f'available: {", ".join(runners)}', file=sys.stderr)
            return 2
        rc = 0
        for sid in ids:
            rc = max(rc, runners[sid](print_report, threading.Event()))
        return rc
    if command == 'rollback':
        state.installed_map = installed_map()
        events = parse_pacman_log()
        if not events:
            print('No suitable changes in the pacman log.')
            return 0
        plan = plan_rollback(events)
        print(f"remove: {len(plan['removes'])} · restore: {len(plan['installs'])} · "
              f"downgrade: {len(plan['downgrades'])} · upgrade: {len(plan['upgrades'])} · "
              f"skipped: {len(plan['skipped'])}")
        for name in plan['removes']:
            print(f'  remove    {name}')
        for label, items in (('restore', plan['installs']), ('downgrade', plan['downgrades']),
                             ('upgrade', plan['upgrades'])):
            for name, path in items:
                print(f'  {label:9} {name}' + (f'  {path}' if path else '  (not in cache)'))
        for name, reason in plan['skipped']:
            print(f'  skipped   {name}  {reason}')
        if not options['yes']:
            print('Preview. Add --yes to execute.')
            return 0
        return execute_rollback(plan, print_report, threading.Event())
    return 2


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    options = parse_cli(argv)
    if options['help']:
        print(USAGE)
        return 0
    if options['error']:
        print(options['error'], file=sys.stderr)
        print('Help: os-pkg.py --help', file=sys.stderr)
        return 2
    command = options['command']
    lock = acquire_instance_lock()
    if lock is None:
        print(f'Another instance of {APP} is already running', file=sys.stderr)
        return 9
    if command and command != 'gui':
        return cli_main(options)
    apply_cli_flags(options)
    state.env = detect_environment()
    problems = startup_guards()
    if any('root' in problem for problem in problems):
        print('\n'.join(problems), file=sys.stderr)
        return 3
    if not GTK_OK:
        print('The graphical mode requires python-gobject and GTK 3.\n'
              'CLI: os-pkg.py update|maintain|rollback|selfcheck', file=sys.stderr)
        return 3
    state.mode = 'gui'
    apply_css()
    window = MainWindow()
    state.main = window
    window.startup_fill()
    report_startup_problems(window, problems)
    if options['file']:
        GLib.idle_add(lambda: (window.open_local_file(options['file']), GLib.SOURCE_REMOVE)[1])
    add_signal = GLibUnix.signal_add if GLibUnix is not None else GLib.unix_signal_add
    add_signal(GLib.PRIORITY_DEFAULT, signal.SIGINT,
               lambda: (window.win.destroy(), False)[1])
    add_signal(GLib.PRIORITY_DEFAULT, signal.SIGTERM,
               lambda: (window.win.destroy(), False)[1])
    Gtk.main()
    return 0


if __name__ == '__main__':
    sys.exit(main())
