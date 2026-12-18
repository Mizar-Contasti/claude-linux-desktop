#!/usr/bin/env python3
"""Root helper for Claude Desktop Control.

The daemon starts it with `pkexec` (the user types their password in the GNOME dialog) and it only
accepts commands on its standard input, a private pipe from the daemon: no other program can talk
to it. It exits as soon as that pipe closes (the daemon closes it when "Close sudo" is pressed,
when the Claude app closes, or when the daemon shuts down).

Protocol: one JSON line per command {"id", "command", "timeout"} → {"id", "rc", "stdout", "stderr"}.
Every command is also logged to /var/log/claude-desktop-control-root.log.
"""
import json
import os
import signal
import subprocess
import sys
import time

LOG = "/var/log/claude-desktop-control-root.log"
MAX_OUT = 20000


def log(entry):
    try:
        fd = os.open(LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main():
    if os.geteuid() != 0:
        print(json.dumps({"error": "rootd must run as root (pkexec)"}), flush=True)
        return 1
    user = os.environ.get("PKEXEC_UID", "?")
    log({"evento": "inicio", "pkexec_uid": user, "pid": os.getpid()})
    print(json.dumps({"ready": True, "pid": os.getpid()}), flush=True)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin",
           "DEBIAN_FRONTEND": "noninteractive", "LANG": os.environ.get("LANG", "C.UTF-8"), "HOME": "/root"}
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        cmd = str(req.get("command", ""))
        timeout = max(1, min(3600, int(req.get("timeout", 600))))
        t0 = time.time()
        try:
            p = subprocess.run(["/bin/bash", "-c", cmd], stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=timeout, env=env, cwd="/root", start_new_session=True)
            rc, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired as e:
            rc, out, err = 124, e.stdout or b"", (e.stderr or b"") + f"\n[killed after {timeout} s]".encode()
        out_s = out.decode("utf-8", "replace")
        err_s = err.decode("utf-8", "replace")
        log({"orden": cmd, "rc": rc, "s": round(time.time() - t0, 1)})
        print(json.dumps({"id": req.get("id"), "rc": rc, "stdout": out_s[-MAX_OUT:], "stderr": err_s[-MAX_OUT:],
                          "truncated": len(out_s) > MAX_OUT or len(err_s) > MAX_OUT}, ensure_ascii=False), flush=True)
    log({"evento": "fin"})
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    sys.exit(main())
