## os-pkg.py — frontend for pacman

Another controversial frontend for the indisputable pacman and its
AUR wrappers (pikaur/yay/paru). With a minimum of third-party dependencies
and a built-in terminal emulator adapted to the needs of package management.
The package list, detailed information, search, dependencies, dependency
navigation, package selection and operations on them are clearly displayed
in a regular graphical window. Confirmation of most operations, their progress
and results — in the built-in console. The following options are optionally
available right from the interface: unlocking pacman; clearing the package cache;
finding and removing orphaned packages; rebuilding AUR packages; operation history
and rollback; downgrading packages to an arbitrary version; finding which package
a file belongs to; package sizes in the system; a list of package manager
configuration files with quick access for viewing and editing; and a brief
reference on pacman flags and keys. The “Troubleshooting” option separately
checks the availability of repository mirrors and the validity of their keyring,
with the option to update them; it reminds you to manually compare package
configuration files “.pacnew/.pacsave” before replacing or merging them,
and provides quick opening of “.pacnew/.pacsave” pairs in an editor for
viewing and editing. On startup, wait for the package databases to auto-refresh.

> Status **Alpha** (v26.12). Interfaces and CLI flags may change.

#### Demo
![screenshot](demo/os-pkg.png)

#### Run
```shell
cd /tmp
curl -O https://raw.githubusercontent.com/pcpropalo/os-pkg/main/os-pkg.py
chmod +x os-pkg.py
./os-pkg.py
```
By default run as a normal user with sudo configured; to run as root,
turn the root-block off (see Configuration).

#### Dependencies

Not all of them are in your distribution's base set; install the missing
ones separately:

Required:

- `python` (≥ 3.10)
- `python-gobject`, `gtk3`, `vte3`
- `pacman`
- `sudo` — for privileged operations when run as a normal user (the
  default)

Optional:

- `pikaur`, `yay` or `paru` — AUR support; the first one found is used,
  override with `OS_PKG_HELPER`.
- `expac` — package descriptions and installed sizes.
- `pacman-contrib` — `pacdiff` for the .pacnew listing.
- `downgrade` (AUR) — the per-package downgrade page.
- `curl` — mirror reachability checks (falls back to Python's urllib).
- `pkexec` (polkit) — editing system config files from the GUI.

#### Usage / Options

```
os-pkg.py                       open the window
os-pkg.py update                full system update
os-pkg.py maintain OPTION…      orphans | unlock | cache | keyring | pacnew
os-pkg.py rollback [--yes]      rollback from pacman.log (without --yes — preview only)
os-pkg.py selfcheck             environment check
os-pkg.py PACKAGE.pkg.tar.zst   install a local package
```

Flags:

- `--flag FLAG` — pass a flag to pacman / the AUR helper (may be repeated).
- `--yes` — execute the rollback (default is a preview).

#### Desktop integration

To launch from the menu, save the text below as
`~/.local/share/applications/os-pkg.desktop` and replace
**`/absolute/path/to/...`** with the real full path — `~` and relative
paths are not expanded in `Exec`. If the entry does not appear, log out
and back in.

```ini
[Desktop Entry]
Type=Application
Name=os-pkg
Comment=Manage packages with pacman and an AUR helper
Exec=/absolute/path/to/os-pkg.py
Icon=system-software-update
Terminal=false
Categories=System;PackageManager;
```

#### Configuration

No config file — the AUR helper priority, the root block, window and
panel proportions, and the console palette are in the `CONFIGURATION`
block at the top of the script; edit in place. The AUR helper can also be
forced at runtime through an environment variable.

#### License
MIT — see [LICENSE](LICENSE).
