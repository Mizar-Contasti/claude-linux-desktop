// Client for the local daemon (Unix socket + token). Starts the daemon if it is not running.

import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";

const HERE = path.dirname(new URL(import.meta.url).pathname);
export const ROOT = path.resolve(HERE, "..");
// CDC_DESKTOP=claude → "Claude's desktop" (a separate GNOME session with its own mouse) instead of the user's desktop.
export const CLAUDE_DESKTOP = process.env.CDC_DESKTOP === "claude";
// Direct connection to one of Claude's own desktops (CDC_DESKTOP=claude): CDC_INSTANCE picks which one.
const INSTANCE = (process.env.CDC_INSTANCE || "default").replace(/[^a-zA-Z0-9_-]/g, "") || "default";
const BASE_CONFIG = path.join(os.homedir(), ".config", "claude-desktop-control");
const CONFIG_DIR = process.env.CDC_CONFIG_DIR || (CLAUDE_DESKTOP ? path.join(BASE_CONFIG, "escritorio", INSTANCE) : BASE_CONFIG);
const RUN_DIR = path.join(
  process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`,
  CLAUDE_DESKTOP ? `claude-desktop-control-escritorio-${INSTANCE}` : "claude-desktop-control",
);
// Which Claude Code session this server belongs to: the daemon gives each session its own desktop
// and shows the user which sessions are connected.
const SESSION = {
  host_id: process.env.CLAUDE_CODE_HOST_SESSION_ID || "",
  id: process.env.CLAUDE_CODE_SESSION_ID || "",
  cwd: process.env.CLAUDE_PROJECT_DIR || process.cwd(),
};
export const SOCK_PATH = path.join(RUN_DIR, "cdcd.sock");

function token() {
  return JSON.parse(fs.readFileSync(path.join(CONFIG_DIR, "config.json"), "utf8")).token;
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

export function startDaemon() {
  if (CLAUDE_DESKTOP) {
    const r = spawnSync("systemctl", ["--user", "start", `claude-desktop-control-escritorio@${INSTANCE}.service`], { encoding: "utf8" });
    if (r.status !== 0) throw new Error(`could not open Claude's desktop: ${r.stderr || r.stdout}`);
    return "systemd";
  }
  // 1) systemd user service (installed by scripts/instalar.sh)
  let r = spawnSync("systemctl", ["--user", "start", "claude-desktop-control.service"], { encoding: "utf8" });
  if (r.status === 0) return "systemd";
  // 2) no service installed: transient unit, outside Claude's process tree
  r = spawnSync(
    "systemd-run",
    ["--user", "--unit=claude-desktop-control-tmp", "--collect", "--quiet", "python3", path.join(ROOT, "daemon", "cdcd.py")],
    { encoding: "utf8" },
  );
  if (r.status !== 0) throw new Error(`could not start the daemon: ${r.stderr || r.stdout}`);
  return "systemd-run";
}

export class DaemonClient {
  constructor(clientName) {
    this.clientName = clientName;
    this.sock = null;
    this.buf = "";
    this.pending = new Map();
    this.nextId = 1;
  }

  async connect() {
    if (this.sock && !this.sock.destroyed) return;
    let started = false;
    for (let i = 0; i < 40; i++) {
      try {
        await new Promise((resolve, reject) => {
          const s = net.createConnection(SOCK_PATH);
          s.once("connect", () => {
            this.sock = s;
            resolve();
          });
          s.once("error", reject);
        });
        break;
      } catch (e) {
        if (!started) {
          startDaemon();
          started = true;
        }
        if (i === 39) throw new Error(`daemon not responding at ${SOCK_PATH}: ${e.message}`);
        await sleep(250);
      }
    }
    this.sock.setEncoding("utf8");
    this.sock.on("data", (d) => {
      this.buf += d;
      let nl;
      while ((nl = this.buf.indexOf("\n")) >= 0) {
        const line = this.buf.slice(0, nl);
        this.buf = this.buf.slice(nl + 1);
        let msg;
        try {
          msg = JSON.parse(line);
        } catch {
          continue;
        }
        const p = this.pending.get(msg.id);
        if (p) {
          this.pending.delete(msg.id);
          p(msg);
        }
      }
    });
    const fail = (err) => {
      for (const p of this.pending.values()) p({ ok: false, error: `lost connection to the daemon: ${err}` });
      this.pending.clear();
      this.sock = null;
    };
    this.sock.on("close", () => fail("closed"));
    this.sock.on("error", (e) => fail(e.message));
  }

  // No timeout by default: if the user pauses, the command waits until they resume.
  async call(cmd, args = {}, timeoutMs = 0) {
    await this.connect();
    const id = this.nextId++;
    const msg = await new Promise((resolve) => {
      const t = timeoutMs
        ? setTimeout(() => {
            this.pending.delete(id);
            resolve({ ok: false, error: "the daemon took too long" });
          }, timeoutMs)
        : null;
      this.pending.set(id, (m) => {
        if (t) clearTimeout(t);
        resolve(m);
      });
      this.sock.write(JSON.stringify({ id, token: token(), cmd, args, client: this.clientName, session: SESSION }) + "\n");
    });
    if (!msg.ok) throw new Error(msg.error);
    return msg.result;
  }

  close() {
    this.sock?.end();
  }
}
