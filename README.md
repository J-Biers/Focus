# Focus

A small website blocker for macOS that works by editing `/etc/hosts`. When you open a blocked site, you get a local page telling you it's blocked and how to turn blocking off. The page works over HTTPS too, with no certificate warnings.

- Python 3 standard library only, plus [mkcert](https://github.com/FiloSottile/mkcert) for the local HTTPS certificate.
- Timed sessions (`focus on 50m`), or sessions with no end time.
- Turning blocking off deliberately takes effort: you type a phrase, then wait through a 60-second countdown.
- Always visible: a menu bar indicator (via [SwiftBar](https://swiftbar.app)) and `focus status`.

## Install

```sh
git clone git@github.com:J-Biers/Focus.git && cd Focus
./install.sh
```

Run the installer as yourself, not with `sudo`; it asks for your password when it needs it.

**Before installing, run `xcode-select --install`.** The Focus service runs as root, so it needs a Python that only root can modify. Apple's Command Line Tools Python qualifies. The python.org and Homebrew Pythons usually don't: your account can modify them, so anything running as you could get code run as root. If no root-owned Python is found, the installer explains this and asks before using yours.

The installer:

1. Installs `mkcert` with Homebrew if needed, plus `nss` if Firefox is installed. It then creates and trusts a local certificate authority, or reuses one you already have.
2. Creates `~/Library/Application Support/Focus/`, sets up your blocklist there (see below) and issues the block page certificate.
3. Backs up `/etc/hosts` to `/etc/hosts.focus-backup` and checks that ports 80 and 443 are free.
4. Installs the Focus service. It copies the service files to `/usr/local/libexec/focus/` and registers the `com.focus.blocker` launchd service, which runs as root and starts at boot.
5. Links `/usr/local/bin/focus` to the `focus` script in this repo.
6. Optionally installs SwiftBar and adds the 🎯 menu bar plugin.

Re-run `./install.sh` at any time. It updates the install in place and never overwrites your blocklist, so re-run it after pulling changes to `focusd.py`, `focuslib.py` or `blocked.html`.

## Usage

```sh
focus on 50m            # block for 50 minutes (also: 25m, 2h, 1h30m, 90)
focus on                # block with no end time
focus off               # stop blocking (type the phrase, then wait 60s)
focus status            # service state, time left, /etc/hosts sync, certificate

focus add news.ycombinator.com
focus remove x.com      # needs the phrase and countdown during a session
focus list
focus edit              # open blocklist.txt in a text editor
```

Your blocklist is `~/Library/Application Support/Focus/blocklist.txt`: one domain per line, with `#` comments. `focus list` prints its path and `focus edit` opens it. Keep it a plain file: the service won't read it through a symlink, and `focus status` shows an error if it's one. A `www.` variant of each domain is blocked automatically. Other subdomains such as `m.` or `old.` need their own line, because `/etc/hosts` has no wildcards.

The first install creates it from the starter list, [blocklist.default.txt](blocklist.default.txt). Editing the starter list afterwards doesn't change yours. If you installed an older version that kept your list in the repo as `blocklist.txt`, re-running `./install.sh` moves it.

Changes take effect within about 2 seconds, without a restart.

**These need the phrase and the 60s countdown during a session:**
- `focus off`
- `focus remove`
- `focus on` with an earlier end time than the current session
- `focus edit` (and **Edit blocklist…** in the menu), because editing the file can unblock sites. `focus add` never needs the countdown.
- `focus quit`
- uninstalling

Ctrl-C during the countdown cancels.

### Menu bar

| Menu bar shows | Meaning |
|---|---|
| `🎯 42m` | Blocking, 42 minutes left |
| `🎯 ∞` | Blocking, no end time |
| `Focus off` | Service running, not blocking |
| `Focus quit` | You stopped the service with `focus quit` |
| `⚠️ Focus server down` | The service should be running but isn't responding |

The dropdown can:
- start a session, or extend the current one
- turn blocking off
- edit the blocklist
- restart, quit or uninstall Focus

Actions that need friction or your password open a Terminal window.

## How it works

```
focus CLI / menu bar ──writes──▶ ~/Library/Application Support/Focus/
                                   state.json, blocklist.txt
                                        │ read every 2s
                                        ▼
                 focusd.py  (root, launchd: com.focus.blocker)
                   ├─ keeps the managed block in /etc/hosts in sync
                   └─ serves the block page on 127.0.0.1 and ::1, ports 80 and 443
```

- **No `sudo` for everyday commands.** The CLI only writes `state.json` and `blocklist.txt`. The root service compares those with `/etc/hosts` every 2 seconds and updates the file to match.
- **Timed sessions end without your help.** The service treats a session past its end time as off, even if the terminal was closed or the Mac restarted in between.
- **Only its own block is touched.** Focus edits only the lines between `# >>> FOCUS BLOCK (managed) >>>` and `# <<< FOCUS BLOCK <<<`, plus the blank line it puts before them and any stray marker line.
  - Each domain points to `127.0.0.1` and `::1`.
  - Writes are atomic. If another program changes `/etc/hosts` while Focus is updating it, Focus leaves that change alone and tries again 2 seconds later.
  - The DNS cache is flushed after every change.
- **Blocking only happens while the service runs.** When the service stops (quit, uninstall, shutdown or a restart), it removes its block from `/etc/hosts` before exiting. When it starts again, it puts the block back if a session is still active.
  - A hard kill (`kill -9`, or macOS force-terminating it) skips that cleanup. launchd restarts the service within seconds and it fixes `/etc/hosts` then. If Focus has been quit, `focus quit` and `uninstall.sh` clean up any leftovers.
- **The page loads over HTTPS without warnings.** `mkcert` issues a certificate for every blocked domain and its `*.` wildcard, using a certificate authority your Mac trusts.
  - The certificate is reissued when the blocklist changes. The menu bar plugin also does this when you edit the file by hand.
  - The service picks up the new certificate without a restart.

## Turning it off, quitting, uninstalling

There are three levels, from lightest to heaviest:

| | Command | What happens |
|---|---|---|
| Stop blocking | `focus off` | Ends the session. The service keeps running, idle. |
| Quit | `focus quit` (menu: **Quit Focus…**) | Stops the service and keeps it off across restarts. `/etc/hosts` is left clean. `focus start` brings it back. |
| Uninstall | `./uninstall.sh` (or `focus uninstall`) | Removes everything the installer added. |

`uninstall.sh` is plain bash, so it works even if the install is half broken, and it's safe to run more than once. It removes:

- the service and its files
- the Focus lines in `/etc/hosts`
- the `focus` link
- the menu bar plugin
- the settings folder (it asks whether to keep your blocklist there for a future install; the default is to keep it)
- the log

It asks before deleting `/etc/hosts.focus-backup`.

It only removes what Focus itself added, using a record the installer keeps in `install-manifest`:
- If you already had mkcert and its certificate authority, they're left alone.
- If Focus installed SwiftBar, mkcert or nss, it asks before removing each one.

The repo folder is kept.

### Manual uninstall (if the repo is gone)

```sh
sudo launchctl bootout system/com.focus.blocker      # the service removes its own hosts entries
sudo launchctl enable system/com.focus.blocker       # clear the "disabled" flag left by `focus quit`
sudo rm -f /Library/LaunchDaemons/com.focus.blocker.plist
sudo rm -rf /usr/local/libexec/focus
sudo sed -i '' '/# >>> FOCUS BLOCK/,/# <<< FOCUS BLOCK/d' /etc/hosts
sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder
sudo rm -f /usr/local/bin/focus /var/log/focus.log
d="$(defaults read com.ameba.SwiftBar PluginDirectory)"; rm -f "${d/#\~/$HOME}/focus.5s.sh"
rm -rf ~/Library/Application\ Support/Focus   # includes your blocklist
# Only if Focus created your mkcert CA (you didn't use mkcert before):
mkcert -uninstall && rm -rf "$(mkcert -CAROOT)"
```

### Emergency: unblock right now

If the `focus` command is broken, run:

```sh
sudo launchctl bootout system/com.focus.blocker
```

If any lines are left between the `FOCUS BLOCK` markers in `/etc/hosts`, delete them (`sudo nano /etc/hosts`).

## Caveats

- **Already-open sites.** Browsers keep their own DNS caches and open connections, so a site that's already open may keep working for up to a minute.
- **Secure DNS.** "Secure DNS" (DNS over HTTPS) in Chrome, Firefox or Edge can skip `/etc/hosts` in some setups. If blocking doesn't work in one browser, turn that setting off there.
- **Firefox certificates.** Firefox uses its own certificate store. The installer adds `nss` if Firefox is installed; if you install Firefox later, run `brew install nss && mkcert -install`.
- **Ports.** The service needs ports 80 and 443 on localhost. A local web server already using them will conflict; `install.sh` checks for this.
- **Self-imposed limits.** This is a commitment device, not a security boundary, and there are ways around the friction:
  - Editing `blocklist.txt` or `state.json` in `~/Library/Application Support/Focus/` by hand takes effect within 2 seconds, with no phrase and no `sudo`. That's the cost of not needing `sudo` for everyday commands.
  - Anyone with admin rights can edit `/etc/hosts` or stop the service.

  The friction is there to make you pause, not to stop you.
- **Root-run code.**
  - The service runs `python3 -I -S` against root-owned copies of its files in `/usr/local/libexec/focus/`, not the files in this repo, so editing the repo can't change what runs as root.
  - It does read files you control: `blocklist.txt`, `state.json` and the certificate. It reads them only if each one is a regular file (not a symlink, folder or pipe), owned by you and under 1 MB. That stops it from being tricked into reading other files as root.
  - Their contents are validated strictly: only `[a-z0-9.-]` hostnames ever reach `/etc/hosts`, and `state.json` contributes only a true/false flag and timestamps.
  - The installer refuses to install if any folder above `/usr/local/libexec/focus` isn't root-only.
  - Re-running `./install.sh` during a session restarts the service, and the session resumes once it's back.

## Development

```sh
python3 -m unittest discover -s tests
```

[tests/test_daemon.py](tests/test_daemon.py) runs the real service as an unprivileged process, against a scratch hosts file on high ports. It covers:
- blocking and unblocking
- the HTTP and HTTPS block page
- live blocklist and certificate reloads
- timed expiry
- cleanup on SIGTERM

Logs go to `/var/log/focus.log`.

| File | Purpose |
|---|---|
| `focus` | CLI |
| `focusd.py` | root service: syncs `/etc/hosts`, serves the block page |
| `focuslib.py` | shared helpers (blocklist, hosts block, state, friction, certs, plist) |
| `blocked.html` | block page template |
| `blocklist.default.txt` | starter blocklist, copied to your settings folder on first install |
| `menubar/focus_menu.py` | menu bar plugin (`install.sh` adds a small `focus.5s.sh` wrapper to SwiftBar's plugin folder) |
| `install.sh`, `uninstall.sh` | setup and teardown |
