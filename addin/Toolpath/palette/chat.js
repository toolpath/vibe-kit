"use strict";
// The Toolpath Chat palette's page. It asks Python (Toolpath.py) for its state with `ready`,
// sends `send`, `stop`, `new` and `context`, and draws the turn events Python pushes as `events`.
// The agent's text is drawn with textContent only, through a small Markdown subset.

const el = (id) => document.getElementById(id);
const messages = el("messages");
const input = el("input");
// `applied` is the number of the last event drawn; events come numbered (`seq`) so a repaint and
// the pushes around it are each drawn once. While a `ready` is answered, pushes wait in `held`.
const ui = { running: false, turn: null, segment: null, steps: new Map(), pinned: true, applied: 0, readying: 0, held: [] };
// Lines longer than this are drawn as plain text, never parsed as Markdown; a segment of agent text
// longer than this many characters is closed and the text goes on in a new one, so no delta
// re-parses more than that.
const MAX_LINE = 2000;
const MAX_SEGMENT = 20000;
// Text segments whose Markdown is to be drawn again, once per batch.
const dirty = new Set();

window.fusionJavaScriptHandler = {
  handle(action, data) {
    try {
      if (action === "events") {
        const batch = JSON.parse(data);
        if (ui.readying) ui.held.push(...batch);
        else applyBatch(batch);
      }
      else if (action === "context") drawChips(JSON.parse(data));
      else if (action === "repaint") ready();
    } catch (e) {
      console.error(e);
    }
    return "OK";
  },
};

async function send(action, data = {}) {
  try {
    return JSON.parse((await window.adsk.fusionSendData(action, JSON.stringify(data))) || "{}");
  } catch (e) {
    return { error: String(e) };
  }
}

function node(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text !== undefined) n.textContent = text;
  return n;
}

// --- Markdown subset: paragraphs, headings as bold, **bold**, `code`, fences, lists, pipe tables

function inline(parent, text) {
  for (const part of text.split(/(`[^`]+`|\*\*[^*]+\*\*)/)) {
    if (!part) continue;
    if (part.startsWith("`") && part.endsWith("`") && part.length > 1) parent.append(node("code", "", part.slice(1, -1)));
    else if (part.startsWith("**") && part.endsWith("**") && part.length > 3) parent.append(node("strong", "", part.slice(2, -2)));
    else parent.append(document.createTextNode(part));
  }
  return parent;
}

const cells = (line) => line.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
const LIST = { ul: /^\s*[-*]\s+/, ol: /^\s*\d+[.)]\s+/ };

// A table's separator row: short, made of `|`, `:`, `-` and spaces only, with a `-`. One
// character class under one quantifier, so the test is linear.
const isSeparator = (line) => line.length < 500 && line.includes("-") && /^[\s:|-]+$/.test(line.trim());
const isPlain = (line) => line.length > MAX_LINE;

function markdown(text) {
  const out = document.createDocumentFragment();
  const lines = text.split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (isPlain(line)) {
      out.append(node("p", "", line));
      i++;
    } else if (/^\s*```/.test(line)) {
      const code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      i++;
      out.appendChild(node("pre")).append(node("code", "", code.join("\n")));
    } else if (line.trim().startsWith("|") && isSeparator(lines[i + 1] || "")) {
      const table = node("table");
      const head = table.appendChild(node("thead")).appendChild(node("tr"));
      cells(line).forEach((c) => head.append(inline(node("th"), c)));
      const body = table.appendChild(node("tbody"));
      for (i += 2; i < lines.length && !isPlain(lines[i]) && lines[i].trim().startsWith("|"); i++) {
        const row = body.appendChild(node("tr"));
        cells(lines[i]).forEach((c) => row.append(inline(node("td"), c)));
      }
      out.appendChild(node("div", "table")).append(table);
    } else if (LIST.ul.test(line) || LIST.ol.test(line)) {
      const tag = LIST.ul.test(line) ? "ul" : "ol";
      const list = node(tag);
      for (; i < lines.length && !isPlain(lines[i]) && LIST[tag].test(lines[i]); i++) list.append(inline(node("li"), lines[i].replace(LIST[tag], "")));
      out.append(list);
    } else if (!line.trim()) {
      i++;
    } else {
      // A paragraph takes its first line whatever it is, then lines until a blank or another block.
      const p = node("p");
      const start = i;
      for (; i < lines.length && lines[i].trim() && !(i > start && isPlain(lines[i])) && (i === start || !/^\s*(```|\|)/.test(lines[i]) && !LIST.ul.test(lines[i]) && !LIST.ol.test(lines[i])); i++) {
        if (i > start) p.append(node("br"));
        const heading = lines[i].match(/^#{1,6}\s+(.*)$/);
        if (heading) p.append(inline(node("strong"), heading[1]));
        else inline(p, lines[i]);
      }
      out.append(p);
    }
  }
  return out;
}

// --- the conversation

function scroll() {
  if (ui.pinned) messages.scrollTop = messages.scrollHeight;
}
messages.addEventListener("scroll", () => {
  ui.pinned = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 24;
});

function startTurn(text) {
  messages.querySelector(".empty")?.remove();
  messages.append(node("div", "mine", text));
  ui.turn = messages.appendChild(node("article", "agent"));
  ui.segment = null;
  ui.steps = new Map();
  ui.pinned = true;
  scroll();
}

function turn() {
  if (!ui.turn) ui.turn = messages.appendChild(node("article", "agent"));
  return ui.turn;
}

function apply(event) {
  switch (event.kind) {
    case "user":
      startTurn(event.text);
      break;
    case "session":
      drawDot(event.mcp === "connected", `Fusion connection: ${event.mcp}`);
      break;
    case "text":
      if (!ui.segment || ui.segment.raw.length > MAX_SEGMENT) ui.segment = turn().appendChild(Object.assign(node("div", "text"), { raw: "" }));
      ui.segment.raw += event.delta;
      dirty.add(ui.segment);
      break;
    case "tool": {
      ui.segment = null;
      let step = ui.steps.get(event.id);
      if (!step && event.state === "start") {
        step = turn().appendChild(node("div", "step running"));
        step.append(node("span", "mark"), node("span", "", event.label), node("span", "detail muted"));
        step.firstChild.setAttribute("aria-hidden", "true");
        ui.steps.set(event.id, step);
      }
      if (!step) break;
      if (event.detail) step.querySelector(".detail").textContent = event.detail;
      if (event.state === "done") step.className = "step done";
      break;
    }
    case "denied":
      turn().append(node("div", "denied", `Not allowed here: ${event.tools.join(", ")}`));
      break;
    case "error":
      turn().append(node("div", "error", event.message));
      break;
    case "done":
      finish(event);
      break;
    case "problems":
      drawProblems(event.lines);
      drawDot(event.mcp, event.mcp ? "Fusion connection is answering" : "Fusion connection is not answering");
      break;
  }
}

// Pushed events not yet drawn, then the Markdown of the text they added, drawn once.
function applyBatch(batch) {
  for (const event of batch) {
    if (event.seq != null && event.seq <= ui.applied) continue;
    apply(event);
    if (event.seq != null) ui.applied = event.seq;
  }
  flush();
}

function flush() {
  for (const segment of dirty) segment.replaceChildren(markdown(segment.raw));
  dirty.clear();
  scroll();
}

function finish(event) {
  const t = turn();
  for (const step of ui.steps.values()) step.className = "step done";
  if (!event.ok) t.append(node("div", "error", [event.error, event.stderr].filter(Boolean).join("\n")));
  const meta = [
    event.seconds != null && `${Math.round(event.seconds)} s`,
    event.cost != null && `$${event.cost.toFixed(2)}`,
  ].filter(Boolean);
  if (meta.length) t.append(node("div", "meta", meta.join(" · ")));
  ui.turn = null;
  ui.segment = null;
  setRunning(false);
}

function setRunning(running) {
  ui.running = running;
  el("stop").hidden = !running;
  el("send").disabled = running;
  el("new").disabled = running;
}

function drawDot(on, label) {
  const dot = el("dot");
  dot.className = `dot ${on ? "on" : "off"}`;
  dot.title = label;
  dot.setAttribute("aria-label", label);
}

function drawProblems(lines) {
  const panel = el("problems");
  panel.hidden = !lines.length;
  panel.replaceChildren();
  if (!lines.length) return;
  panel.append(node("h2", "", "Before you start"));
  const list = panel.appendChild(node("ul"));
  lines.forEach((line) => list.append(inline(node("li"), line)));
}

function drawChips(chips) {
  el("chips").replaceChildren(...chips.map((c) => Object.assign(node("span", "chip", c), { title: c })));
}

function drawEmpty() {
  messages.replaceChildren(node("p", "empty", "Ask about the part open in Fusion, or ask to plan a STEP file."));
}

// --- controls

async function submit() {
  const text = input.value.trim();
  if (!text || ui.running) return;
  // Drawn before Fusion answers: the turn's first events may come before the reply does.
  startTurn(text);
  setRunning(true);
  input.value = "";
  const reply = await send("send", { text });
  if (reply.error) {
    turn().append(node("div", "error", reply.error === "busy" ? "A turn is still running." : reply.error));
    ui.turn = null;
    setRunning(reply.error === "busy");
  }
}

el("send").addEventListener("click", submit);
el("stop").addEventListener("click", () => send("stop"));
el("new").addEventListener("click", async () => {
  const reply = await send("new");
  if (!reply.error) {
    ui.turn = null;
    drawEmpty();
  }
});
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    submit();
  }
});

// The whole conversation drawn again from Python's transcript, then the pushes that came while it
// was asked for and are newer than it: a snapshot older than a push never undoes the push.
async function ready() {
  ui.readying++;
  let reply;
  try {
    reply = await send("ready");
  } finally {
    ui.readying--;
  }
  const held = ui.held;
  if (!ui.readying) ui.held = [];
  if (reply.error) {
    drawProblems([reply.error]);
    applyBatch(held);
    return;
  }
  document.documentElement.classList.toggle("dark", reply.theme === "dark");
  drawProblems(reply.problems || []);
  drawChips(reply.chips || []);
  ui.turn = null;
  ui.segment = null;
  dirty.clear();
  if ((reply.transcript || []).length) {
    messages.replaceChildren();
    reply.transcript.forEach(apply);
  } else {
    drawEmpty();
  }
  ui.applied = reply.seq || 0;
  setRunning(Boolean(reply.running));
  ui.pinned = true;
  applyBatch(held);
}

// Fusion's theme can change while the palette is hidden; it is asked again on showing.
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && window.adsk) ready();
});

// Fusion injects `adsk` once the page has loaded, at a moment of its choosing.
(function waitForFusion(tries) {
  if (window.adsk && window.adsk.fusionSendData) return ready();
  if (tries > 100) {
    drawProblems(["This page belongs in Fusion's Toolpath Chat palette."]);
    return;
  }
  setTimeout(() => waitForFusion(tries + 1), 100);
})(0);
drawEmpty();
