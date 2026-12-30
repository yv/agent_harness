// The chat pane: one agent per project, started with a command (`harness acp` by default) in
// the project's folder. What the agent sends arrives as `chat` events.

import { absorb, fresh, pieces } from "./transcript.js";

const COMMAND = "agentCommand";
const DEFAULT_COMMAND = "harness acp";

export const agentCommand = () => localStorage.getItem(COMMAND) ?? DEFAULT_COMMAND;
export const setAgentCommand = (command) => localStorage.setItem(COMMAND, command.trim() || DEFAULT_COMMAND);

let host; // what main.js provides
const chats = new Map(); // project key -> its chat
let drawing = false;

function h(tag, properties = {}, ...children) {
  const element = document.createElement(tag);
  for (const [name, value] of Object.entries(properties)) {
    if (name.startsWith("on")) element.addEventListener(name.slice(2), value);
    else if (value === true) element.setAttribute(name, "");
    else if (value !== false && value != null) element.setAttribute(name, value);
  }
  element.append(...children.filter((c) => c != null));
  return element;
}

/** A reply: code blocks as they are, and paragraphs with `code` in them. */
function blocks(text) {
  return pieces(text).flatMap(({ code, text: part }) => {
    if (code) return [h("pre", {}, h("code", {}, part))];
    return part.split(/\n{2,}/).map((paragraph) =>
      h("p", {}, ...paragraph.split(/(`[^`\n]+`)/).map((bit) =>
        bit.length > 2 && bit.startsWith("`") && bit.endsWith("`") ? h("code", {}, bit.slice(1, -1)) : bit)));
  });
}

const chatOf = (key) => {
  if (!chats.has(key)) chats.set(key, fresh());
  return chats.get(key);
};

/** Draw again soon: a reply comes in many small pieces. */
function redraw() {
  if (drawing) return;
  drawing = true;
  requestAnimationFrame(() => {
    drawing = false;
    draw();
    const tab = document.getElementById("tab-chat");
    if (tab) {
      tab.querySelector(".badge")?.remove();
      const shown = badge(host.project()?.key);
      if (shown) tab.append(shown);
    }
  });
}

async function run(chat, work) {
  try {
    chat.error = null;
    return await work();
  } catch (error) {
    chat.error = String(error);
    return undefined;
  } finally {
    redraw();
  }
}

async function start(project) {
  const chat = chatOf(project.key);
  const command = agentCommand();
  chat.status = "starting";
  chat.stale = false;
  redraw();
  const opened = await run(chat, () =>
    host.invoke("chat_start", { project: project.key, folder: project.path, command }),
  );
  if (!opened) {
    chat.status = "idle";
    return;
  }
  if (chat.items.length) chat.items.push({ type: "note", text: "A new session started." });
  Object.assign(chat, { status: "ready", opened, plan: [], usage: null });
}

async function send(project, text) {
  const chat = chatOf(project.key);
  if (!text.trim() || chat.status !== "ready") return;
  chat.items.push({ type: "user", text });
  chat.status = "working";
  redraw();
  const reason = await run(chat, () => host.invoke("chat_prompt", { project: project.key, text }));
  if (chat.status === "working") chat.status = "ready";
  if (reason === "cancelled") chat.items.push({ type: "note", text: "Stopped." });
  else if (reason && reason !== "end_turn") chat.items.push({ type: "note", text: `The turn ended: ${reason}.` });
}

async function stop(project) {
  const chat = chatOf(project.key);
  await run(chat, () => host.invoke("chat_stop", { project: project.key }));
  chat.status = "idle";
  chat.items.push({ type: "note", text: "The agent was ended." });
}

function answer(project, item, option) {
  const chat = chatOf(project.key);
  item.answered = option?.name ?? "Cancelled";
  run(chat, () =>
    host.invoke("chat_answer", { project: project.key, id: item.id, option: option?.id ?? null }),
  );
}

// --- drawing --------------------------------------------------------------------------------

function choose(label, choices, current, onchange) {
  if (choices.length < 2) return null;
  return h("label", { class: "pick" }, label, " ",
    h("select", { onchange: (e) => onchange(e.target.value) },
      ...choices.map((c) => h("option", { value: c.id, selected: c.id === current, title: c.description }, c.name))));
}

function top(project, chat) {
  const opened = chat.opened;
  const live = chat.status === "ready" || chat.status === "working";
  const mode = live
    ? choose("Mode", opened.modes, opened.mode, (mode) => {
        opened.mode = mode;
        run(chat, () => host.invoke("chat_mode", { project: project.key, mode }));
      })
    : null;
  const profile = live
    ? choose("Models", opened.profiles, opened.profile, async (profile) => {
        const shown = await run(chat, () => host.invoke("chat_profile", { project: project.key, profile }));
        if (shown) absorb(chat, shown);
      })
    : null;
  const status = { idle: "Not started", starting: "Starting…", ready: "Ready", working: "Working…", ended: "Ended" }[chat.status];
  return h("div", { class: "chat-top" },
    h("h2", {}, "Agent"),
    h("span", { class: `status ${chat.status}` }, status),
    h("span", { class: "grow" }),
    mode,
    profile,
    live ? h("button", { type: "button", id: "chat-end", title: "End the agent process", onclick: () => stop(project) }, "End") : null);
}

function item(project, entry) {
  switch (entry.type) {
    case "user":
      return h("div", { class: "msg user" }, entry.text);
    case "agent":
      return h("div", { class: "msg agent" }, ...blocks(entry.text));
    case "thought":
      return h("details", { class: "thought" }, h("summary", {}, "Thinking"), h("div", {}, entry.text));
    case "tool":
      return h("details", { class: `tool ${entry.status ?? ""}` },
        h("summary", {}, h("span", { class: "dot" }), entry.title ?? "Tool call"),
        entry.input != null ? h("pre", {}, JSON.stringify(entry.input, null, 2)) : null,
        entry.output != null ? h("pre", {}, typeof entry.output === "string" ? entry.output : JSON.stringify(entry.output, null, 2)) : null);
    case "ask":
      return h("div", { class: `ask${entry.answered ? " answered" : ""}`, "data-ask": entry.id },
        h("b", {}, entry.title),
        entry.detail ? h("pre", {}, entry.detail) : null,
        entry.answered
          ? h("p", { class: "answer" }, entry.answered)
          : h("div", { class: "options" },
              ...entry.options.map((option) =>
                h("button", {
                  type: "button",
                  class: option.description === "allow_once" ? "primary" : null,
                  "data-option": option.id,
                  onclick: () => answer(project, entry, option),
                }, option.name))));
    default:
      return h("p", { class: "note-line" }, entry.text);
  }
}

function plan(chat) {
  if (!chat.plan.length) return null;
  return h("ol", { class: "plan" }, ...chat.plan.map((e) => h("li", { class: e.status }, e.content)));
}

function idle(project, chat) {
  const field = h("input", {
    id: "chat-command", value: agentCommand(),
    "aria-label": "Command that starts the agent", spellcheck: "false", autocomplete: "off",
    onchange: (e) => localStorage.setItem(COMMAND, e.target.value.trim() || DEFAULT_COMMAND),
  });
  return h("form", { class: "chat-start", onsubmit: (e) => { e.preventDefault(); setAgentCommand(field.value); start(project); } },
    h("p", {}, "Start the agent in ", h("b", {}, host.short(project.path)), ". It uses the saved scope.yaml."),
    host.unsaved(project.key) ? h("p", { class: "warn" }, "The changes on the Permissions tab are not saved yet, so this agent would not get them.") : null,
    h("label", {}, "Command", field),
    h("button", { class: "primary", id: "chat-start", disabled: chat.status === "starting" }, chat.status === "starting" ? "Starting…" : "Start"));
}

function composer(project, chat) {
  const working = chat.status === "working";
  const area = h("textarea", {
    id: "chat-input", rows: "3", placeholder: "Message the agent", "aria-label": "Message",
    onkeydown: (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        e.target.form.requestSubmit();
      }
    },
    oninput: (e) => { chat.draft = e.target.value; },
  });
  area.value = chat.draft;
  return h("form", { class: "composer", onsubmit: (e) => {
      e.preventDefault();
      if (working) return;
      const text = chat.draft;
      chat.draft = "";
      send(project, text);
    } },
    area,
    working
      ? h("button", { type: "button", id: "chat-cancel", onclick: () => run(chat, () => host.invoke("chat_cancel", { project: project.key })) }, "Stop")
      : h("button", { class: "primary", id: "chat-send" }, "Send"));
}

export function draw() {
  const pane = document.getElementById("chat");
  const project = host?.project();
  if (!pane || !project || !host.open()) return undefined;
  const chat = chatOf(project.key);
  const old = pane.querySelector(".transcript");
  const atEnd = !old || old.scrollHeight - old.scrollTop - old.clientHeight < 40;
  const focused = document.activeElement?.id;
  const live = chat.status === "ready" || chat.status === "working";
  const transcript = h("div", { class: "transcript", "aria-live": "polite" },
    ...chat.items.map((entry) => item(project, entry)),
    plan(chat));
  pane.replaceChildren(...[
    top(project, chat),
    chat.stale && live
      ? h("p", { class: "warn bar" }, "scope.yaml changed. This agent still uses what it read when it started. ",
          h("button", { type: "button", onclick: () => start(project) }, "Restart"))
      : null,
    chat.error ? h("p", { class: "warn bar", role: "alert" }, chat.error) : null,
    transcript,
    chat.usage ? h("p", { class: "usage" }, chat.usage) : null,
    live ? composer(project, chat) : idle(project, chat),
    chat.logs.length
      ? h("details", { class: "log" }, h("summary", {}, `Agent log (${chat.logs.length})`), h("pre", {}, chat.logs.join("\n")))
      : null,
  ].filter(Boolean));
  if (atEnd) transcript.scrollTop = transcript.scrollHeight;
  else if (old) transcript.scrollTop = old.scrollTop;
  if (focused) document.getElementById(focused)?.focus();
}

/** On the Chat tab: whether the agent of this project waits for an answer or works. */
export function badge(key) {
  const chat = chats.get(key);
  if (!chat) return null;
  if (chat.items.some((i) => i.type === "ask" && !i.answered)) return h("span", { class: "badge ask", title: "The agent asks something" }, "?");
  if (chat.status === "working") return h("span", { class: "badge working", title: "The agent works" });
  return null;
}

/** After a save: agents that run already go on with what they read. */
export function scopeSaved(key) {
  const chat = chats.get(key);
  if (chat?.status === "ready" || chat?.status === "working") chat.stale = true;
  redraw();
}

export async function setUp(provided) {
  host = provided;
  await window.__TAURI__.event.listen("chat", ({ payload }) => {
    const chat = chatOf(payload.project);
    absorb(chat, payload.event);
    redraw();
  });
}
