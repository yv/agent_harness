import assert from "node:assert/strict";
import test from "node:test";

import { absorb, fresh, pieces } from "../ui/transcript.js";

test("a reply that comes in pieces is one message", () => {
  const chat = fresh();
  absorb(chat, { kind: "text", text: "Hel" });
  absorb(chat, { kind: "text", text: "lo" });
  absorb(chat, { kind: "thought", text: "hm" });
  absorb(chat, { kind: "text", text: "again" });
  assert.deepEqual(chat.items.map((i) => [i.type, i.text]), [["agent", "Hello"], ["thought", "hm"], ["agent", "again"]]);
});

test("a tool call is changed where it is, not added again", () => {
  const chat = fresh();
  absorb(chat, { kind: "tool", id: "t", title: "Read `a.py`", status: "in_progress", input: { path: "a.py" } });
  absorb(chat, { kind: "text", text: "meanwhile" });
  absorb(chat, { kind: "tool", id: "t", title: null, status: "completed", output: "ok" });
  assert.equal(chat.items.length, 2);
  assert.deepEqual(chat.items[0], { type: "tool", id: "t", title: "Read `a.py`", status: "completed", input: { path: "a.py" }, output: "ok" });
});

test("when the agent ends, its questions cannot be answered any more", () => {
  const chat = fresh();
  chat.status = "working";
  absorb(chat, { kind: "ask", id: "q", title: "Write", detail: "", options: [] });
  absorb(chat, { kind: "ended", code: 1 });
  assert.equal(chat.status, "ended");
  assert.equal(chat.items[0].answered, "Not answered");
  assert.match(chat.items[1].text, /exit code 1/);
});

test("usage is shown in thousands of tokens", () => {
  const chat = fresh();
  absorb(chat, { kind: "usage", used: 12400, size: 200000, cost: "0.02 USD" });
  assert.equal(chat.usage, "12k of 200k tokens of context · 0.02 USD");
});

test("code fences are kept apart from the text around them", () => {
  assert.deepEqual(pieces("Run this:\n```sh\nls -l\n```\nThen look."), [
    { code: false, text: "Run this:" },
    { code: true, text: "ls -l" },
    { code: false, text: "Then look." },
  ]);
  assert.deepEqual(pieces("```\nnot closed"), [{ code: true, text: "not closed" }]);
});
