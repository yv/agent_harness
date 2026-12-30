import { repositoryTree } from "./repositories.js";

const EFFECTS = {
  read: "Read",
  write: "Write",
  destructive: "Destructive",
  unknown: "Unknown",
  http: "Depends on request",
};

function facts(h, entries) {
  return h("dl", { class: "service-facts" }, ...entries.flatMap(([label, value]) => [
    h("dt", {}, label), h("dd", {}, value),
  ]));
}

function names(h, values, empty = "None") {
  return values.length ? h("span", { class: "service-names" },
    ...values.map((value) => h("code", {}, value))) : empty;
}

function repositoryScope(h, label, scope) {
  return h("section", {},
    h("h2", {}, label),
    scope.configured ? facts(h, [
      ["Repository patterns", names(h, scope.repos)],
      ["Scoped reads", scope.allow_read ? "Enabled" : "Disabled"],
      ["Scoped writes", scope.allow_write ? "Enabled" : "Disabled"],
      ["Public exposure", scope.governance_forbid_public ? "Forbidden by governance" :
        scope.allow_public ? "Enabled in scope" : "Outside scope"],
      ...(scope.governance_repos.length ?
        [["Governance repository patterns", names(h, scope.governance_repos)]] : []),
    ]) : h("p", { class: "hint" }, "No repository scope is configured."));
}

function argument(h, name, rule) {
  const detail = [
    rule.kind,
    rule.pattern && `pattern ${rule.pattern}`,
    rule.raises && `raises effect to ${EFFECTS[rule.raises] ?? rule.raises}`,
  ].filter(Boolean).join(" · ");
  return h("li", {}, h("code", {}, name), " ", detail);
}

function programRules(h, program) {
  const commands = Object.entries(program.commands).sort(([a], [b]) => a.localeCompare(b));
  const options = (rules) => Object.values(rules ?? {}).map(
    (rule) => argument(h, rule.names.join(", "), rule));
  return h("details", { class: "service-program" },
    h("summary", {}, h("code", {}, program.program), ` · ${commands.length} commands`),
    facts(h, [
      ["Tested versions", names(h, program.tested_with ?? [], "Unspecified")],
      ["Environment variable patterns", names(h, program.variables ?? [])],
    ]),
    ...(program.options && Object.keys(program.options).length ? [
      h("p", { class: "hint" }, "Program-wide options"),
      h("ul", { class: "service-arguments" }, ...options(program.options)),
    ] : []),
    ...commands.map(([name, rule]) =>
      h("details", { class: "service-command" },
        h("summary", {}, h("code", {}, name),
          ` · ${EFFECTS[rule.effect] ?? rule.effect}`,
          rule.secret ? (rule.secret === true ? " · Exposes credentials" : " · May expose credentials") : "",
          rule.writes_here ? " · Writes locally" : ""),
        rule.hint ? h("p", { class: "hint" }, rule.hint) : null,
        h("ul", { class: "service-arguments" },
          ...(rule.words ?? []).map((word) => argument(h, word.name, word)),
          ...(rule.rest ? [argument(h, `${rule.rest.name}…`, rule.rest)] : []),
          ...options(rule.options)),
      )),
  );
}

function report(h, data) {
  return [
    h("p", { class: "hint" }, `Environment for a new session · ${data.environment === "container" ? "Container" : "Local"}`),
    data.repository_services.github.configured
      ? repositoryScope(h, "GitHub service settings", data.repository_services.github)
      : null,
    repositoryScope(h, "Hugging Face", data.repository_services.huggingface),
    h("section", {},
      h("h2", {}, "CLI plugins"),
      h("p", { class: "hint" }, "Command effects come from plugin declarations. Permission mode, scope, and environment also affect approval."),
      ...data.plugins.map((plugin) => h("div", { class: "service-plugin" },
        h("h3", {}, plugin.name),
        facts(h, [
          ["Source", plugin.packaged ? "Packaged" : "User plugin"],
          ["Classification", plugin.enabled ? "Enabled" : "Disabled"],
          ["Protected login paths", names(h, plugin.login_paths)],
        ]),
        ...plugin.programs.map((program) => programRules(h, program)),
      ))),
  ];
}

export function servicesPanel(h, { inspect, project, edit, launcher, chooseCheckout, resetLauncher }) {
  const tree = h("div");
  const body = h("div");
  const status = h("p", { class: "hint", role: "status" });
  const refresh = h("button", { type: "button", onclick: load }, "Refresh");
  const command = h("code", { class: "service-launcher" });
  const browse = h("button", { type: "button", onclick: selectCheckout }, "Choose agent checkout…");
  const panel = h("section", { class: "services-panel", role: "tabpanel", "aria-labelledby": "tab-services" },
    h("div", { class: "service-launcher-settings" }, command, browse,
      h("button", { type: "button", onclick: () => { resetLauncher(); void load(); } }, "Use default launcher"),
      refresh),
    status, tree, body);
  let data;
  let editable;
  let drawn;
  let request = 0;

  function draw() {
    if (!data) return;
    const shown = editable ? project() : { repositories: data.repositories };
    const snapshot = JSON.stringify([shown.repositories, shown.general_repositories]);
    if (drawn === snapshot) return;
    drawn = snapshot;
    tree.replaceChildren(
      ...(editable ? [] : [h("p", { class: "note" }, "This launcher reads a different scope file. The repository permissions below are read only.")]),
      repositoryTree(h, data, shown, editable ? updateRepositories : null));
  }

  function updateRepositories(repositories) {
    const active = document.activeElement;
    const label = tree.contains(active) && active.getAttribute("aria-label");
    edit(repositories);
    if (label) {
      [...tree.querySelectorAll("select")].find((item) => item.getAttribute("aria-label") === label)?.focus();
    }
  }

  async function selectCheckout() {
    try {
      if (await chooseCheckout()) await load();
    } catch (error) {
      status.textContent = String(error);
    }
  }

  async function load() {
    const id = ++request;
    command.textContent = launcher();
    refresh.disabled = true;
    status.textContent = "Reading agent permissions…";
    data = undefined;
    drawn = undefined;
    tree.replaceChildren();
    body.replaceChildren();
    try {
      const received = await inspect();
      if (id !== request) return;
      ({ report: data, editable } = received);
      draw();
      body.replaceChildren(...report(h, data).filter(Boolean));
      status.textContent = "";
    } catch (error) {
      if (id !== request) return;
      status.textContent = "Could not read agent permissions.";
      body.replaceChildren(h("p", { class: "note" }, String(error)));
    } finally {
      if (id === request) refresh.disabled = false;
    }
  }

  void load();
  return { panel, draw };
}
