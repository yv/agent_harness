// What a chat holds, and how an event from the agent changes it. No DOM here, so that it can be
// tested with `node --test`.

export const fresh = () => ({
  status: "idle", // idle, starting, ready, working, ended
  opened: null, // what the session offers: modes, profiles
  items: [], // user, agent, thought, tool, ask, note
  plan: [],
  usage: null,
  logs: [],
  error: null,
  stale: false, // scope.yaml was saved after the agent started
  draft: "",
});

const LOG_LINES = 400;

function addText(chat, type, text) {
  const last = chat.items.at(-1);
  if (last?.type === type) last.text += text;
  else chat.items.push({ type, text });
}

const tokens = (n) => (n >= 1000 ? `${Math.round(n / 1000)}k` : String(n));

/** Take in one event from the agent. */
export function absorb(chat, event) {
  switch (event.kind) {
    case "text":
      return addText(chat, "agent", event.text);
    case "thought":
      return addText(chat, "thought", event.text);
    case "tool": {
      const known = chat.items.find((i) => i.type === "tool" && i.id === event.id);
      const changes = Object.fromEntries(
        ["title", "status", "input", "output"].filter((k) => event[k] != null).map((k) => [k, event[k]]),
      );
      if (known) Object.assign(known, changes);
      else chat.items.push({ type: "tool", id: event.id, ...changes });
      return;
    }
    case "ask":
      return chat.items.push({ type: "ask", id: event.id, title: event.title, detail: event.detail, options: event.options, answered: null });
    case "plan":
      chat.plan = event.entries;
      return;
    case "usage": {
      const parts = [];
      if (event.used != null && event.size) parts.push(`${tokens(event.used)} of ${tokens(event.size)} tokens of context`);
      if (event.cost) parts.push(event.cost);
      chat.usage = parts.join(" · ") || null;
      return;
    }
    case "profiles":
      if (chat.opened) Object.assign(chat.opened, { profiles: event.choices, profile: event.current });
      return;
    case "mode":
      if (chat.opened) chat.opened.mode = event.current;
      return;
    case "log":
      chat.logs.push(event.line);
      if (chat.logs.length > LOG_LINES) chat.logs.splice(0, chat.logs.length - LOG_LINES);
      return;
    case "ended":
      if (chat.status !== "idle") {
        chat.status = "ended";
        chat.items.push({ type: "note", text: event.code ? `The agent stopped with exit code ${event.code}. Its log is below.` : "The agent stopped." });
      }
      for (const item of chat.items) if (item.type === "ask" && !item.answered) item.answered = "Not answered";
      return;
    default:
  }
}

/** A reply in pieces: code blocks between ``` fences, and the text around them. */
export function pieces(text) {
  const out = [];
  const parts = text.split(/^```[^\n]*\n?/m);
  parts.forEach((part, index) => {
    const code = index % 2 === 1;
    const kept = code ? part.replace(/\n$/, "") : part.trim();
    if (kept) out.push({ code, text: kept });
  });
  return out;
}
