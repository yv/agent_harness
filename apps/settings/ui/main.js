import {
  accessAt,
  effectiveAccessAt,
  effectiveHostAccess,
  exceptions,
  isBelow,
  isProtectedLoginPath,
  isSame,
  isStricter,
  outside,
  ruleFor,
  withAccess,
  withHost,
  withoutRoot,
} from "./access.js";
import * as chat from "./chat.js";
import { servicesPanel } from "./services.js";

const { invoke } = window.__TAURI__.core;
const { open: chooseFolder } = window.__TAURI__.dialog;

const NAMES = { deny: "Off limits", read: "Read only", write: "Writable" };
const $ = (id) => document.getElementById(id);

const state = {
  home: "",
  overview: { projects: [], version: "", file: "" },
  key: null, // of the chosen project
  drafts: new Map(), // key -> project with changes that are not saved
  open: new Map(), // key -> the paths that are expanded
  listings: new Map(), // path -> what is in it, or an error
  inspections: new Map(), // project path -> { version, report }
  knownHosts: [],
  tab: localStorage.getItem("tab"),
  services: null,
};

/** An element with properties and children. Text is always set as text. */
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

const saved = (key) => state.overview.projects.find((p) => p.key === key);
const current = () => state.drafts.get(state.key) ?? saved(state.key);
const baseName = (path) => path.slice(path.lastIndexOf("/") + 1) || path;
const short = (path) =>
  isBelow(path, state.home) ? `~${path.slice(state.home.length)}` : path;

function change(project) {
  if (isSame(project, saved(project.key))) state.drafts.delete(project.key);
  else state.drafts.set(project.key, project);
  render();
}

function say(text, action) {
  $("message").hidden = !text;
  if (!text) return $("message").replaceChildren();
  const buttons = [action, { name: "Dismiss", run: () => say(null) }].filter(Boolean);
  return $("message").replaceChildren(
    h("span", {}, text),
    ...buttons.map((b) => h("button", { type: "button", onclick: b.run }, b.name)),
  );
}

/** Run something that can fail, and show why it did. */
async function attempt(work, action) {
  try {
    say(null);
    return await work();
  } catch (error) {
    say(String(error), action);
    return undefined;
  }
}

function ask(text, yes) {
  const dialog = $("ask");
  dialog.querySelector("p").textContent = text;
  dialog.querySelector("[value=yes]").textContent = yes;
  dialog.returnValue = "no";
  dialog.showModal();
  return new Promise((done) =>
    dialog.addEventListener("close", () => done(dialog.returnValue === "yes"), { once: true }),
  );
}

// --- the tree -------------------------------------------------------------------------------

function light(name, access, isOwn, what, choose) {
  const lamps = Object.keys(NAMES).map((value) =>
    h("input", {
      type: "radio",
      name,
      value,
      checked: access === value,
      title: NAMES[value],
      "aria-label": NAMES[value],
      onchange: () => choose(value),
    }),
  );
  const label = `Access to ${what}`;
  return h("fieldset", { class: `light${isOwn ? " own" : ""}`, "aria-label": label }, ...lamps);
}

function openPaths(project) {
  if (!state.open.has(project.key)) {
    // Show the way to what is set, but do not look into what is off limits.
    const open = new Set([project.path]);
    for (const rule of project.rules) {
      let at = rule.path;
      while (isBelow(at, project.path) && at !== project.path) {
        at = at.slice(0, at.lastIndexOf("/"));
        if (accessAt(project, at) !== "deny") open.add(at);
      }
    }
    state.open.set(project.key, open);
  }
  return state.open.get(project.key);
}

async function load(path) {
  try {
    state.listings.set(path, await invoke("list_dir", { path }));
  } catch (error) {
    state.listings.set(path, { error: String(error) });
  }
  render();
}

function toggle(path) {
  const open = openPaths(current());
  if (open.delete(path)) return render();
  open.add(path);
  state.listings.delete(path); // it may have changed since
  render();
}

function choose(path, access) {
  const project = current();
  if (access === "deny") openPaths(project).delete(path);
  change(withAccess(project, path, access));
}

function ensureInspection(project) {
  if (!project.exists) return null;
  const cached = state.inspections.get(project.path);
  if (cached && cached.version === state.overview.version) return cached.report;
  if (cached?.loading && cached.version === state.overview.version) return null;
  const version = state.overview.version;
  state.inspections.set(project.path, { version, loading: true, report: null });
  invoke("inspect_permissions", { folder: project.path, command: chat.agentCommand() })
    .then((received) => {
      if (state.overview.version !== version) return;
      state.inspections.set(project.path, { version, loading: false, report: received.report });
      render();
    })
    .catch(() => {
      if (state.overview.version !== version) return;
      state.inspections.set(project.path, { version, loading: false, report: null });
    });
  return null;
}

function describe(project, path, report) {
  const inside = exceptions(project, path);
  const rule = ruleFor(project, path);
  const chosen = accessAt(project, path);
  const effective = effectiveAccessAt(report, path, project.path);
  const parts = [];
  if (inside && !openPaths(project).has(path)) parts.push(`${inside} set differently inside`);
  if (rule) parts.push(NAMES[rule.access] + (rule.source === "default" ? ", for all projects" : ""));
  if (isStricter(effective, chosen)) {
    parts.push(
      effective === null
        ? "Not granted by workspace/governance scope"
        : `Limited to ${NAMES[effective].toLowerCase()} by workspace/governance`,
    );
  }
  if (chosen !== "deny" && isProtectedLoginPath(report, path)) {
    parts.push("Hidden by sandbox (protected login path)");
  }
  return h("span", { class: `state${rule ? " own" : ""}` }, parts.join(" · "));
}

/** The rows of a folder or file and, if it is open, of what is in it. */
function rows(project, entry, depth, extra, report) {
  const { path, name, is_dir: isFolder, is_link: isLink } = entry;
  const access = accessAt(project, path);
  const isOpen = isFolder && openPaths(project).has(path);
  const kind = isLink ? "link" : isFolder ? "folder" : "file";
  const row = h(
    "li",
    { class: `row ${kind}`, "data-access": access, "data-path": path },
    isFolder
      ? h("button", {
          type: "button",
          class: "twist",
          "aria-expanded": String(isOpen),
          "aria-label": `Contents of ${name}`,
          onclick: () => toggle(path),
        })
      : null,
    h("span", { class: "label", title: path }, name),
    isLink
      ? h("span", { class: "state" }, "Link: the place it leads to decides")
      : describe(project, path, report),
    extra,
    isLink
      ? null
      : light(`access:${path}`, access, Boolean(ruleFor(project, path)), name, (value) =>
          choose(path, value),
        ),
  );
  row.style.setProperty("--depth", depth);
  if (!isOpen) return [row];
  const listing = state.listings.get(path);
  const note = (text) => {
    const item = h("li", { class: "row quiet" }, h("span", { class: "label" }, text));
    item.style.setProperty("--depth", depth + 2);
    return item;
  };
  if (!listing) {
    if (listing === undefined) {
      state.listings.set(path, null);
      load(path);
    }
    return [row, note("Loading…")];
  }
  if (listing.error) return [row, note(listing.error)];
  const inside = listing.entries.flatMap((e) => rows(project, e, depth + 1, null, report));
  // Something with a rule can be missing: it was removed, or is on a disk that is not there.
  const names = new Set(listing.entries.map((e) => e.path));
  for (const { path: missing } of project.rules) {
    if (missing.slice(0, missing.lastIndexOf("/")) === path && !names.has(missing))
      inside.push(...rows(project, { path: missing, name: `${baseName(missing)} (not there now)` }, depth + 1, null, report));
  }
  if (listing.left_out) inside.push(note(`${listing.left_out} more are not shown`));
  if (!inside.length) inside.push(note("Empty"));
  return [row, ...inside];
}

// --- the page -------------------------------------------------------------------------------

function elsewhere(project, report, isContainer) {
  const items = outside(project).flatMap((path) => {
    const rule = ruleFor(project, path);
    // A general rule that closes something cannot be taken out here, only answered.
    const fixed = project.general.some((r) => r.path === path && r.access === "deny");
    const remove = fixed
      ? null
      : h("button", {
          type: "button", class: "remove", title: "Remove from this project", "aria-label": `Remove ${path}`,
          onclick: () => change(withoutRoot(project, path)),
        }, "✕");
    return rows(project, { path, name: short(path), is_dir: true, is_link: false, rule }, 0, remove, report);
  });
  const toolchains = !isContainer ? (report?.toolchain_read_roots ?? []) : [];
  return h(
    "section",
    {},
    h("h2", {}, "Elsewhere on this computer"),
    isContainer
      ? h("p", { class: "note" }, "Container sessions do not mount extra host folders. Entries here apply only to local sessions.")
      : null,
    h("p", { class: "hint" }, "Other projects and folders that the agent may use here. Discovered CLI toolchains are also readable in shell and file tools; the rest of the disk stays closed and the agent has to ask."),
    items.length ? h("ul", { class: "tree" }, ...items) : null,
    toolchains.length
      ? h("details", { class: "service-program" },
          h("summary", {}, `Discovered CLI toolchain read roots (${toolchains.length})`),
          h("ul", { class: "service-arguments" },
            ...toolchains.map((root) => h("li", {}, h("code", {}, short(root))))))
      : null,
    h("div", { class: "add" }, h("button", { type: "button", id: "add-folder", onclick: addFolder }, "Add folder…")),
  );
}

function hosts(project, report, isContainer) {
  const items = project.hosts.map((host) => {
    const isGeneral = project.general_hosts.some((g) => g.name === host.name);
    const effective = effectiveHostAccess(report, host.name);
    const stateParts = [
      NAMES[host.access] + (host.source === "default" ? ", for all projects" : ""),
    ];
    if (isStricter(effective, host.access)) {
      stateParts.push(
        effective === null
          ? "Removed by workspace/governance scope"
          : `Limited to ${NAMES[effective].toLowerCase()} by workspace/governance`,
      );
    }
    return h(
      "li",
      { class: "row file", "data-access": host.access, "data-host": host.name },
      h("span", { class: "label" }, host.name),
      h("span", { class: "state own" }, stateParts.join(" · ")),
      isGeneral
        ? null
        : h("button", {
            type: "button", class: "remove", title: "Remove from this project", "aria-label": `Remove ${host.name}`,
            onclick: () => change({ ...project, hosts: project.hosts.filter((x) => x !== host) }),
          }, "✕"),
      light(`host:${host.name}`, host.access, true, host.name, (value) =>
        change(withHost(project, host.name, value)),
      ),
    );
  });
  const known = state.knownHosts.filter((n) => !project.hosts.some((x) => x.name === n));
  const add = (event) => {
    event.preventDefault();
    const name = event.target.elements.host.value.trim();
    if (!/^(\w[\w.-]*@)?[A-Za-z0-9][\w.:-]*$/.test(name))
      return say(`“${name}” is not a host name or user@host.`);
    say(null);
    event.target.reset(); // before the page is made anew with what was typed
    if (!project.hosts.some((x) => x.name === name)) change(withHost(project, name, "read"));
    return $("host").focus();
  };
  return h(
    "section",
    {},
    h("h2", {}, "SSH hosts"),
    isContainer
      ? h("p", { class: "note" }, "Container sessions cannot run host SSH commands. Entries here apply only to local sessions.")
      : null,
    h("p", { class: "hint" }, "Named as in the ssh command. Read only: commands that only read run without a question, and anything not provably read only is refused. Writable: simple changes run too, if the mode allows edits. Off limits: refused. For anything else, and for other hosts, the agent asks."),
    items.length ? h("ul", { class: "tree" }, ...items) : null,
    h("form", { class: "add", onsubmit: add },
      h("input", { id: "host", name: "host", list: "known-hosts", placeholder: "host or user@host", "aria-label": "SSH host", autocomplete: "off", autocapitalize: "off", spellcheck: "false" }),
      h("datalist", { id: "known-hosts" }, ...known.map((name) => h("option", { value: name }))),
      h("button", {}, "Add host")),
  );
}

function page(project) {
  const legend = [
    ["deny", "the agent cannot look inside"],
    ["read", "it can read, not change"],
    ["write", "it can read and change"],
  ].map(([access, text]) => h("li", {}, h("b", { class: access }, NAMES[access]), ` ${text}`));
  const root = { path: project.path, name: baseName(project.path), is_dir: true, is_link: false };
  const top = [
    h("header", {},
      h("div", {}, h("h1", {}, baseName(project.path)), h("p", { class: "path" }, short(project.path))),
      h("button", { type: "button", id: "remove-project", onclick: () => removeProject(project) }, "Remove project")),
    tabs(),
  ];
  if (state.tab === "chat") {
    // Kept from one drawing to the next, so that the transcript keeps its place.
    return [...top, $("chat") ?? h("section", { id: "chat", role: "tabpanel", "aria-labelledby": "tab-chat" })];
  }
  if (state.tab === "services") {
    if (state.services?.path !== project.path) {
      state.services = {
        path: project.path,
        ...servicesPanel(h, {
          inspect: () => invoke("inspect_permissions", { folder: project.path, command: chat.agentCommand() }),
          project: current,
          edit: (repositories) => change({ ...current(), repositories }),
          launcher: chat.agentCommand,
          async chooseCheckout() {
            const folder = await chooseFolder({ directory: true, title: "Choose the Agent Harness checkout" });
            if (!folder) return false;
            chat.setAgentCommand(await invoke("checkout_launcher", { folder }));
            return true;
          },
          resetLauncher: () => chat.setAgentCommand(""),
        }),
      };
    }
    state.services.draw();
    return [...top, state.services.panel];
  }
  const report = ensureInspection(project);
  const isContainer = report ? report.environment === "container" : project.container;
  return [
    ...top,
    isContainer
      ? h("p", { class: "note" },
        project.container
          ? "Sessions of this project run in a container. Off-limits and read-only parts are not enforced there yet, so they cannot be saved for it."
          : "Workspace or governance scope runs this project in a container. Off-limits and read-only parts are not enforced there yet and will prevent sessions from starting.")
      : null,
    h("ul", { class: "legend" }, ...legend),
    h("p", { class: "hint" }, "Credential files (such as .env and keys), .git hooks and config, and .agent-harness/scope.yaml stay protected even inside writable folders."),
    project.exists
      ? h("ul", { class: "tree" }, ...rows(project, root, 0, null, report))
      : h("p", { class: "note" }, "This folder is not there now. Its settings are kept."),
    elsewhere(project, report, isContainer),
    hosts(project, report, isContainer),
  ].filter(Boolean);
}

const TABS = [["chat", "Chat"], ["permissions", "Permissions"], ["services", "Services"]];
if (!TABS.some(([id]) => id === state.tab)) state.tab = "permissions";

function showTab(tab) {
  if (state.tab !== tab) state.services = null;
  state.tab = tab;
  localStorage.setItem("tab", tab);
  render();
  $(`tab-${tab}`)?.focus();
}

function tabs() {
  return h("div", {
      role: "tablist", class: "tabs", "aria-label": "View",
      onkeydown: (e) => {
        const at = TABS.findIndex(([id]) => id === state.tab);
        const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
        if (step) showTab(TABS[(at + step + TABS.length) % TABS.length][0]);
      },
    },
    ...TABS.map(([id, name]) =>
      h("button", {
        type: "button", role: "tab", id: `tab-${id}`, "aria-selected": String(state.tab === id),
        tabindex: state.tab === id ? "0" : "-1", onclick: () => showTab(id),
      }, name, id === "chat" ? chat.badge(current()?.key) : null)));
}

function render() {
  // The page is made anew, so remember what had the focus and what was typed.
  const active = document.activeElement;
  const focus = active?.name && [active.name, active.value, active.type];
  const typed = $("host")?.value ?? "";
  const { projects, file } = state.overview;
  $("projects").replaceChildren(
    ...projects.map((p) =>
      h("button", { type: "button", "aria-current": p.key === state.key ? "page" : null, onclick: () => pick(p.key) },
        h("span", { class: `name${state.drafts.has(p.key) ? " unsaved" : ""}` }, baseName(p.path)),
        h("span", { class: "where" }, short(p.path)))),
  );
  $("file").textContent = file && `Saved in ${short(file)}`;
  const project = current();
  $("content").replaceChildren(
    ...(project
      ? page(project)
      : [h("div", { class: "empty" }, h("h1", {}, "Choose what the agent may reach"),
          h("p", {}, "Add the folder of a project. Then set for each part of it whether it is off limits, read only or writable."))]),
  );
  $("save-bar").hidden = !state.drafts.has(state.key);
  document.body.classList.toggle("chatting", Boolean(project) && state.tab === "chat");
  chat.draw();
  if ($("host")) $("host").value = typed;
  if (focus) {
    const [name, value, type] = focus;
    const same = [...document.getElementsByName(name)];
    (type === "radio" ? same.find((e) => e.checked) ?? same.find((e) => e.value === value) : same[0])?.focus();
  }
}

// --- what the buttons do --------------------------------------------------------------------

function pick(key) {
  state.key = key;
  say(null);
  render();
  document.querySelector("main").scrollTop = 0;
}

async function refresh() {
  const overview = await invoke("overview");
  if (overview.version !== state.overview.version) {
    state.services = null;
    state.inspections.clear();
  }
  state.overview = overview;
  for (const key of state.drafts.keys()) if (!saved(key)) state.drafts.delete(key);
  if (!saved(state.key)) state.key = state.overview.projects[0]?.key ?? null;
}

async function reload() {
  state.drafts.clear();
  state.listings.clear();
  state.inspections.clear();
  await attempt(refresh);
  render();
}

async function addProject() {
  const folder = await chooseFolder({ directory: true, title: "Choose the folder of a project" });
  if (!folder) return;
  await attempt(async () => {
    const key = await invoke("add_project", { folder });
    await refresh();
    state.key = key;
  });
  render();
}

async function removeProject(project) {
  const question = `Remove the settings of ${short(project.path)} from scope.yaml? The folder itself stays as it is.`;
  if (!(await ask(question, "Remove"))) return;
  await attempt(async () => {
    await invoke("remove_project", { key: project.key, version: state.overview.version });
    await invoke("chat_stop", { project: project.key });
    state.drafts.delete(project.key);
    state.open.delete(project.key);
    await refresh();
  }, { name: "Reload", run: reload });
  render();
}

async function addFolder() {
  const chosen = await chooseFolder({ directory: true, title: "Choose a folder that the agent may read" });
  if (!chosen) return;
  const path = await attempt(() => invoke("real_folder", { folder: chosen }));
  if (!path) return;
  const project = current();
  if (accessAt(project, path) !== null) {
    say(isBelow(path, project.path)
      ? "This folder is part of the project. Set its light in the tree above."
      : "This folder is inside one that is listed here already. Open that one to set its light.");
    return;
  }
  change(withAccess(project, path, "read"));
}

async function save() {
  const project = current();
  await attempt(async () => {
    await invoke("save_project", { project, version: state.overview.version });
    state.drafts.delete(project.key);
    await refresh();
    chat.scopeSaved(project.key);
  }, { name: "Reload", run: reload });
  render();
}

$("add-project").addEventListener("click", addProject);
$("save").addEventListener("click", save);
$("revert").addEventListener("click", () => {
  state.drafts.delete(state.key);
  render();
});
document.addEventListener("keydown", (event) => {
  const tab = TABS.find((_, index) => event.key === String(index + 1))?.[0];
  if ((event.metaKey || event.ctrlKey) && tab && current()) {
    event.preventDefault();
    showTab(tab);
  }
  if ((event.metaKey || event.ctrlKey) && event.key === "s") {
    event.preventDefault();
    if (state.drafts.has(state.key)) save();
  }
});
// The file may have been edited in the meantime. With changes here, saving says so.
window.addEventListener("focus", async () => {
  if (state.drafts.size) return;
  const before = state.overview.version;
  try {
    await refresh();
  } catch {
    return; // half-written by an editor; the next look tells
  }
  if (state.overview.version !== before) render();
});
const appWindow = window.__TAURI__.window.getCurrentWindow();
appWindow.onCloseRequested(async (event) => {
  if (!state.drafts.size) return;
  event.preventDefault();
  if (await ask("Close without saving your changes?", "Close without saving")) appWindow.destroy();
});

await chat.setUp({
  invoke,
  short,
  project: () => saved(state.key),
  open: () => state.tab === "chat",
  unsaved: (key) => state.drafts.has(key),
});
state.home = await invoke("home");
state.knownHosts = await invoke("known_hosts");
await attempt(refresh, { name: "Reload", run: reload });
render();
