#!/usr/bin/env node
// End-to-end test over MCP (the same way Claude Code would use it):
// opens Text Editor with a test file, types, opens the main menu, takes a screenshot,
// and leaves everything as it was. It really moves the mouse and types! Don't touch anything while it runs (~30 s).

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";

const ROOT = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const STATE = path.join(os.homedir(), ".local", "state", "claude-desktop-control");
const FILE = path.join(STATE, `test-e2e-${Date.now()}.txt`);
const TEXT = "Hello from Claude: end-to-end test with ñ, accents (áéíóú) and ¿inverted? ¡marks!";
let ok = 0;
let fail = 0;

function check(name, cond, extra = "") {
  if (cond) ok++;
  else fail++;
  console.log(`${cond ? "OK  " : "FAIL"} ${name}${extra ? " — " + extra : ""}`);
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
  check("MCP exposes the tools", ["screenshot", "click", "type_text", "a11y_tree", "app_launch"].every((n) => tools.includes(n)), `${tools.length} tools`);

  const st = (await call("status")).json;
  check("daemon running and not paused", st && st.paused === false, `extension=${st?.extension} uinput=${st?.uinput_access}`);

  fs.writeFileSync(FILE, "");
  await call("app_launch", { app: "org.gnome.TextEditor", files: [FILE] });
  const base = path.basename(FILE, ".txt");
  let win = null;
  for (let i = 0; i < 20 && !win; i++) {
    await sleep(0.5);
    const w = (await call("windows_list")).json;
    win = w.windows.find((x) => (x.title || "").includes(base));
  }
  check("Text Editor opened with the test file", !!win, win?.title);

  await call("window_focus", win.id !== undefined ? { id: win.id } : { title: base });
  await sleep(1);

  // Find that window's text area and give it focus.
  let found = "";
  // The editor focuses the document on open; wait until the text area has focus.
  for (let i = 0; i < 16 && !/focused/.test(found); i++) {
    found = (await call("a11y_find", { window: base, role: "text" })).t;
    if (!/focused/.test(found)) await sleep(0.5);
  }
  const line = found.split("\n").find((l) => l.includes("focused")) || found.split("\n")[0];
  const ref = (line.match(/ref_\d+/) || [])[0];
  check("found the focused text area via accessibility", !!ref && line.includes("focused"), line.slice(0, 60));
  await call("a11y_focus", { ref });
  await sleep(0.3);

  await call("type_text", { text: TEXT });
  await sleep(0.5);
  const got = (await call("a11y_get_text", { ref })).json;
  check("text typed with the virtual keyboard arrived intact", got?.text === TEXT, JSON.stringify(got?.text));

  await call("press_key", { keys: "ctrl+s" });
  await sleep(1);
  check("ctrl+s saved the file", fs.readFileSync(FILE, "utf8").startsWith(TEXT));

  // Main menu: physical click if the extension provides the position; otherwise via accessibility.
  const menuBtn = (await call("a11y_find", { window: base, query: "Main Menu", role: "toggle button" })).t;
  const mref = (menuBtn.match(/ref_\d+/) || [])[0];
  check("found the main menu button", !!mref, menuBtn.split("\n")[0]);
  if (st.extension) await call("a11y_click", { ref: mref });
  else await call("a11y_action", { ref: mref });
  await sleep(0.8);
  const items = (await call("a11y_find", { app: "text-editor", role: "menu item", max_results: 50 })).t;
  check("menu opened (menu items are visible)", /menu item/.test(items), items.split("\n").slice(0, 3).join(" | "));

  const shot = await call("screenshot", {});
  const img = shot.r.content.find((c) => c.type === "image");
  check("screenshot received as a PNG image", img && Buffer.from(img.data, "base64").subarray(1, 4).toString() === "PNG", shot.t.split(". File")[0]);
  const shotPath = (shot.t.match(/File: (.*)$/) || [])[1];
  if (shotPath) console.log(`     screenshot at ${shotPath} (deleted automatically after an hour)`);

  await call("press_key", { keys: "esc" });
  await sleep(0.3);
  await call("press_key", { keys: "ctrl+w" });
  await sleep(1);
  const after = (await call("windows_list")).json.windows.some((x) => (x.title || "").includes(base));
  check("test window closed", !after);

  const log = (await call("action_log", { lines: 40 })).t;
  check("actions were recorded in the log", log.includes('"orden": "type"') && log.includes("mcp pid"));
} catch (e) {
  fail++;
  console.log(`FAIL ${e.message}`);
} finally {
  try {
    fs.unlinkSync(FILE);
  } catch {}
  await client.close();
  console.log(`\n${ok} OK, ${fail} failed`);
  process.exit(fail ? 1 : 0);
}
