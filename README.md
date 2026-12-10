## os-pkg

os-pkg is a GTK and CLI frontend for pacman: search, install, remove and
update with real pacman output streaming in an embedded terminal you can
read, respond to, and cancel. Beyond the basics, it rolls back selected
changes from `pacman.log` using the packages still in the cache, and runs
a diagnostics page that checks mirrors, keyrings, broken cache archives
and `.pacnew` files and offers one-click fixes for the problems it finds.
One Python file, no install — the same script works from the command line.

> Status **Alpha** (v26.12). Interfaces and CLI flags may change.

#### Features

- Search, install, remove and update: browse installed packages,
  repositories, updates and selected packages (wildcards `*`/`?` search
  name, description and source); select multiple packages and apply the
  changes; full system update through pacman or your AUR helper.
- A real terminal for every operation: full output, yes/no prompts and
  choices, scroll and cancel.
- AUR support: auto-detects pikaur, yay or paru (the first one found; can
  be overridden with `OS_PKG_HELPER`), with AUR search, an update check
  and a rebuild page.
- Rollback from pacman.log: reverse selected changes by restoring the
  versions still cached in `/var/cache/pacman/pkg`.
- Diagnostics with one-click fixes where possible: mirror reachability,
  keyring state, signature and conflict errors in the log, broken cache
  archives and `.pacnew` files — including full keyring recovery in
  ArchWiki order: init → keyring packages → populate → refresh-keys.
- Also a CLI: `update`, `maintain` (orphans/unlock/cache/keyring/pacnew),
  `rollback [--yes]`, `selfcheck`, or install a local `.pkg.tar.zst`.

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
