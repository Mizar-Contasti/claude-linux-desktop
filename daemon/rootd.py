#!/usr/bin/env python3
"""Ayudante con permisos de root para Claude Desktop Control.

Lo arranca el daemon con `pkexec` (el usuario escribe su contraseña en el diálogo de GNOME) y solo
atiende órdenes por su entrada estándar, que es una tubería privada del daemon: ningún otro programa
puede hablarle. Termina en cuanto esa tubería se cierra (el daemon lo cierra al pulsar «Cerrar sudo»,
al cerrarse la app de Claude o al apagarse el daemon).

Protocolo: una línea JSON por orden {"id", "command", "timeout"} → {"id", "rc", "stdout", "stderr"}.
Cada orden queda también en /var/log/claude-desktop-control-root.log.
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
        print(json.dumps({"error": "rootd debe ejecutarse como root (pkexec)"}), flush=True)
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
            rc, out, err = 124, e.stdout or b"", (e.stderr or b"") + f"\n[cortado tras {timeout} s]".encode()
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
