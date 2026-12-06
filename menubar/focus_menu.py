#!/usr/bin/env python3
"""SwiftBar plugin for Focus. install.sh puts a small wrapper script
(focus.5s.sh) in the SwiftBar plugin folder that runs this every 5 seconds.
"""

import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, REPO)
import focuslib as fl  # noqa: E402

PY = sys.executable
CLI = os.path.join(REPO, "focus")


def q(s):
    return '"' + s.replace('"', '\\"') + '"'


def action(label, *args, terminal=False, extra=""):
    params = " ".join(f"param{i}={q(a)}" for i, a in enumerate((CLI, *args), 1))
    term = "true" if terminal else "false"
    return f"{label} | bash={q(PY)} {params} terminal={term} refresh=true {extra}".rstrip()


def plural(n):
    return f"{n} site" if n == 1 else f"{n} sites"


def main():
    state = fl.load_state()
    now = time.time()
    blocking = fl.is_blocking(state, now)
    h = fl.health(timeout=0.7)
    domains = fl.read_blocklist()

    # Keep the block page certificate in step with hand edits to the blocklist.
    # Runs as the user, which is what mkcert needs.
    if fl.find_mkcert() and fl.cert_is_stale(domains):
        fl.generate_cert(domains)

    if h:
        svc = "running"
    elif not os.path.exists(fl.PLIST_PATH):
        svc = "not-installed"
    elif fl.launchctl_disabled():
        svc = "quit"
    else:
        svc = "down"

    # ---- title --------------------------------------------------------------
    if svc == "running" and blocking:
        until = state.get("until")
        print(f"🎯 {fl.format_remaining(until - now)}" if until else "🎯 ∞")
    elif svc == "running":
        print("Focus off | color=#8a8a8e")
    elif svc == "quit":
        print("Focus quit | color=#8a8a8e")
    elif svc == "not-installed":
        print("Focus not installed | color=#8a8a8e")
    else:
        print("⚠️ Focus server down | color=#d70015")

    print("---")

    # ---- status lines -------------------------------------------------------
    if svc == "running":
        if blocking:
            until = state.get("until")
            print(f"Blocking {plural(len(domains))}"
                  + (f" until {fl.format_clock(until)}" if until else " (no end time)")
                  + " | color=#2f6f5e")
        else:
            print(f"Not blocking — {plural(len(domains))} on the list | color=#8a8a8e")
        if h.get("error"):
            print(f"Error: {h['error'][:80]} | color=#d70015 size=11")
        print(f"Service running (pid {h.get('pid')}) | size=11 color=#8a8a8e")
    elif svc == "quit":
        print("Focus service is stopped. Nothing is blocked. | color=#8a8a8e")
    elif svc == "down":
        print("Focus service isn't responding | color=#d70015")
        print("Nothing is being served for blocked sites. | size=11 color=#8a8a8e")
    else:
        print("Run ./install.sh in the Focus repo | color=#8a8a8e")

    print("---")

    # ---- actions ------------------------------------------------------------
    if svc == "running":
        if blocking:
            print(action("Turn off…", "off", terminal=True))
            base = state.get("until")
            if base:
                print("Extend")
                for d in ("25m", "50m", "90m"):
                    total = int((base - now) // 60) + int(d[:-1])
                    if total * 60 > fl.MAX_SESSION_SECONDS:
                        continue  # `focus on` would refuse it, silently
                    print(action(f"--+{d} (until {fl.format_clock(base + int(d[:-1]) * 60)})",
                                 "on", f"{total}m"))
                print(action("--No end time", "on"))
        else:
            print("Start focus")
            for d in ("25m", "50m", "90m", "2h"):
                print(action(f"--{d}", "on", d))
            print(action("--No end time", "on"))
        print("---")
        # During a session, editing needs friction (it can unblock), so use a Terminal.
        print(action("Edit blocklist…", "edit", terminal=blocking))
        print(action("Status in Terminal", "status", terminal=True))
        print("---")
        print(action("Restart Focus service", "restart", terminal=True))
        print(action("Quit Focus…", "quit", terminal=True))
    elif svc == "quit":
        print(action("Start Focus", "start", terminal=True))
        print(action("Edit blocklist…", "edit"))
    elif svc == "down":
        print(action("Restart Focus service", "restart", terminal=True))
        print(action("Status in Terminal", "status", terminal=True))
        print(f"Open log | bash=/usr/bin/open param1=-a param2=Console param3={q(fl.LOG_PATH)} terminal=false")
        print(action("Quit Focus…", "quit", terminal=True))

    print("---")
    print(action("Uninstall Focus…", "uninstall", terminal=True, extra="color=#8a8a8e size=11"))


if __name__ == "__main__":
    main()
