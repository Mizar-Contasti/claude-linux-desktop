#!/usr/bin/env node
// Prueba de punta a punta por MCP (igual que la usaría Claude Code):
// abre el Editor de texto con un archivo de prueba, escribe, abre el menú principal, toma una captura
// y lo deja todo como estaba. ¡Mueve el ratón y teclea de verdad! No toques nada mientras corre (~30 s).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const STATE = path.join(os.homedir(), ".local", "state", "claude-desktop-control");
const FILE = path.join(STATE, `prueba-e2e-${Date.now()}.txt`);
const TEXT = "Hola desde Claude: prueba de punta a punta con ñ, acentos (áéíóú) y ¿signos?";
let ok = 0;
let fail = 0;

function check(name, cond, extra = "") {
  if (cond) ok++;
  else fail++;
  console.log(`${cond ? "OK  " : "FALLO"} ${name}${extra ? " — " + extra : ""}`);
}

const client = new Client({ name: "test-e2e", version: "1" });
await client.connect(new StdioClientTransport({ command: "node", args: [path.join(ROOT, "server", "index.js")] }));

async function call(name, args = {}) {
  const r = await client.callTool({ name, arguments: args });
  const t = r.content.filter((c) => c.type === "text").map((c) => c.text).join("\n");
  if (r.isError) throw new Error(`${name}: ${t}`);
  return { r, t, json: (() => { try { return JSON.parse(t); } catch { return null; } })() };
}
const sleep = (s) => call("wait", { seconds: s });

try {
  const tools = (await client.listTools()).tools.map((t) => t.name);
  check("el MCP expone las herramientas", ["screenshot", "click", "type_text", "a11y_tree", "app_launch"].every((n) => tools.includes(n)), `${tools.length} herramientas`);

  const st = (await call("status")).json;
  check("daemon en marcha y sin pausa", st && st.paused === false, `extensión=${st?.extension} uinput=${st?.uinput_access}`);

  fs.writeFileSync(FILE, "");
  await call("app_launch", { app: "org.gnome.TextEditor", files: [FILE] });
  const base = path.basename(FILE, ".txt");
  let win = null;
  for (let i = 0; i < 20 && !win; i++) {
    await sleep(0.5);
    const w = (await call("windows_list")).json;
    win = w.windows.find((x) => (x.title || "").includes(base));
  }
  check("se abrió el Editor de texto con el archivo de prueba", !!win, win?.title);

  await call("window_focus", win.id !== undefined ? { id: win.id } : { title: base });
  await sleep(1);

  // Busca el área de texto de esa ventana y le da el foco.
  let found = "";
  // El Editor da el foco al documento al abrirlo; esperamos a que el área de texto lo tenga.
  for (let i = 0; i < 16 && !/focused/.test(found); i++) {
    found = (await call("a11y_find", { window: base, role: "text" })).t;
    if (!/focused/.test(found)) await sleep(0.5);
  }
  const line = found.split("\n").find((l) => l.includes("focused")) || found.split("\n")[0];
  const ref = (line.match(/ref_\d+/) || [])[0];
  check("encontré el área de texto con el foco por accesibilidad", !!ref && line.includes("focused"), line.slice(0, 60));
  await call("a11y_focus", { ref });
  await sleep(0.3);

  await call("type_text", { text: TEXT });
  await sleep(0.5);
  const got = (await call("a11y_get_text", { ref })).json;
  check("el texto escrito con el teclado virtual llegó entero", got?.text === TEXT, JSON.stringify(got?.text));

  await call("press_key", { keys: "ctrl+s" });
  await sleep(1);
  check("ctrl+s guardó el archivo", fs.readFileSync(FILE, "utf8").startsWith(TEXT));

  // Menú principal: clic físico si la extensión da la posición; si no, por accesibilidad.
  const menuBtn = (await call("a11y_find", { window: base, query: "Main Menu", role: "toggle button" })).t;
  const mref = (menuBtn.match(/ref_\d+/) || [])[0];
  check("encontré el botón del menú principal", !!mref, menuBtn.split("\n")[0]);
  if (st.extension) await call("a11y_click", { ref: mref });
  else await call("a11y_action", { ref: mref });
  await sleep(0.8);
  const items = (await call("a11y_find", { app: "text-editor", role: "menu item", max_results: 50 })).t;
  check("el menú se abrió (hay elementos de menú visibles)", /menu item/.test(items), items.split("\n").slice(0, 3).join(" | "));

  const shot = await call("screenshot", {});
  const img = shot.r.content.find((c) => c.type === "image");
  check("captura recibida como imagen PNG", img && Buffer.from(img.data, "base64").subarray(1, 4).toString() === "PNG", shot.t.split(". Archivo")[0]);
  const shotPath = (shot.t.match(/Archivo: (.*)$/) || [])[1];
  if (shotPath) console.log(`     captura en ${shotPath} (se borra sola al cabo de una hora)`);

  await call("press_key", { keys: "esc" });
  await sleep(0.3);
  await call("press_key", { keys: "ctrl+w" });
  await sleep(1);
  const after = (await call("windows_list")).json.windows.some((x) => (x.title || "").includes(base));
  check("la ventana de prueba se cerró", !after);

  const log = (await call("action_log", { lines: 40 })).t;
  check("las acciones quedaron en el registro", log.includes('"orden": "type"') && log.includes("mcp pid"));
} catch (e) {
  fail++;
  console.log(`FALLO ${e.message}`);
} finally {
  try {
    fs.unlinkSync(FILE);
  } catch {}
  await client.close();
  console.log(`\n${ok} OK, ${fail} fallos`);
  process.exit(fail ? 1 : 0);
}
