// Cliente del daemon local (socket Unix + token). Arranca el daemon si no está en marcha.

import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";

const HERE = path.dirname(new URL(import.meta.url).pathname);
export const ROOT = path.resolve(HERE, "..");
// CDC_DESKTOP=claude → «escritorio de Claude» (GNOME aparte con su propio ratón), en vez del escritorio del usuario.
export const CLAUDE_DESKTOP = process.env.CDC_DESKTOP === "claude";
const BASE_CONFIG = path.join(os.homedir(), ".config", "claude-desktop-control");
const CONFIG_DIR = process.env.CDC_CONFIG_DIR || (CLAUDE_DESKTOP ? path.join(BASE_CONFIG, "escritorio") : BASE_CONFIG);
const RUN_DIR = path.join(
  process.env.XDG_RUNTIME_DIR || `/run/user/${process.getuid()}`,
  CLAUDE_DESKTOP ? "claude-desktop-control-escritorio" : "claude-desktop-control",
);
export const SOCK_PATH = path.join(RUN_DIR, "cdcd.sock");

function token() {
  return JSON.parse(fs.readFileSync(path.join(CONFIG_DIR, "config.json"), "utf8")).token;
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

export function startDaemon() {
  if (CLAUDE_DESKTOP) {
    const r = spawnSync("systemctl", ["--user", "start", "claude-desktop-control-escritorio.service"], { encoding: "utf8" });
    if (r.status !== 0) throw new Error(`no pude abrir el escritorio de Claude: ${r.stderr || r.stdout}`);
    return "systemd";
  }
  // 1) servicio de systemd del usuario (instalado con scripts/instalar.sh)
  let r = spawnSync("systemctl", ["--user", "start", "claude-desktop-control.service"], { encoding: "utf8" });
  if (r.status === 0) return "systemd";
  // 2) sin servicio instalado: unidad temporal, fuera del árbol de procesos de Claude
  r = spawnSync(
    "systemd-run",
    ["--user", "--unit=claude-desktop-control-tmp", "--collect", "--quiet", "python3", path.join(ROOT, "daemon", "cdcd.py")],
    { encoding: "utf8" },
  );
  if (r.status !== 0) throw new Error(`no pude arrancar el daemon: ${r.stderr || r.stdout}`);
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
        if (i === 39) throw new Error(`el daemon no responde en ${SOCK_PATH}: ${e.message}`);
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
      for (const p of this.pending.values()) p({ ok: false, error: `conexión con el daemon perdida: ${err}` });
      this.pending.clear();
      this.sock = null;
    };
    this.sock.on("close", () => fail("cerrada"));
    this.sock.on("error", (e) => fail(e.message));
  }

  // Sin límite de tiempo por defecto: si el usuario pausa, la orden espera a que reanude.
  async call(cmd, args = {}, timeoutMs = 0) {
    await this.connect();
    const id = this.nextId++;
    const msg = await new Promise((resolve) => {
      const t = timeoutMs
        ? setTimeout(() => {
            this.pending.delete(id);
            resolve({ ok: false, error: "el daemon tardó demasiado" });
          }, timeoutMs)
        : null;
      this.pending.set(id, (m) => {
        if (t) clearTimeout(t);
        resolve(m);
      });
      this.sock.write(JSON.stringify({ id, token: token(), cmd, args, client: this.clientName }) + "\n");
    });
    if (!msg.ok) throw new Error(msg.error);
    return msg.result;
  }

  close() {
    this.sock?.end();
  }
}
