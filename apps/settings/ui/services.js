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

function repositoryScope(h, label, scope, containerNote = null) {
  return h("section", {},
    h("h2", {}, label),
    containerNote && scope.configured ? h("p", { class: "note" }, containerNote) : null,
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

function networkSection(h, network) {
  if (!network) return null;
  const rules = Object.entries(network.rules ?? {});
  return h("section", {},
    h("h2", {}, "Network"),
    facts(h, [
      ["Mode", network.mode === "allowlist" ? "Allowlist" : "Closed"],
      ["Allowed hosts", names(h, network.hosts ?? [])],
      ["Denied hosts", names(h, network.deny_hosts ?? [])],
      ...((network.governance_deny_hosts ?? []).length
        ? [["Governance denied hosts", names(h, network.governance_deny_hosts)]] : []),
      ...(rules.length ? [["Host HTTP rules", names(h, rules.map(([host, rule]) => {
        const parts = [];
        if (rule.methods?.length) parts.push(rule.methods.join(","));
        if (rule.paths?.length) parts.push(rule.paths.join(","));
        return `${host} (${parts.join(" ") || "restricted"})`;
      }))]] : []),
    ]));
}

function containerSection(h, container) {
  if (!container) return null;
  const source = container.image
    ? ["Image", h("code", {}, container.image)]
    : container.compose_file
      ? ["Compose file", h("code", {}, container.compose_file)]
      : container.devcontainer
        ? ["Devcontainer", h("code", {}, container.devcontainer)]
        : null;
  const limits = container.limits;
  const limitText = limits
    ? `${limits.memory} memory · ${limits.cpus} CPUs · ${limits.pids} PIDs · ${limits.wall_seconds}s wall`
    : "Default";
  return h("section", {},
    h("h2", {}, "Container"),
    facts(h, [
      ["Runtime", container.runtime ?? "auto"],
      ...(source ? [source] : []),
      ...(container.service ? [["Service", h("code", {}, container.service)]] : []),
      ["Working directory", h("code", {}, container.workdir ?? "/workspace")],
      ["Resource limits", limitText],
    ]));
}

function kubernetesSection(h, k8s) {
  if (!k8s?.configured) return null;
  return h("section", {},
    h("h2", {}, "Kubernetes"),
    facts(h, [
      ["Contexts", names(h, k8s.contexts ?? [])],
      ["Namespaces", names(h, k8s.namespaces ?? [])],
      ["Verbs", names(h, k8s.verbs ?? [])],
      ...((k8s.governance_contexts ?? []).length ? [["Governance contexts", names(h, k8s.governance_contexts)]] : []),
      ...((k8s.governance_namespaces ?? []).length ? [["Governance namespaces", names(h, k8s.governance_namespaces)]] : []),
      ...((k8s.governance_verbs ?? []).length ? [["Governance verbs", names(h, k8s.governance_verbs)]] : []),
    ]));
}

function awsSection(h, aws) {
  if (!aws?.configured) return null;
  return h("section", {},
    h("h2", {}, "AWS"),
    facts(h, [
      ["Profiles", names(h, aws.profiles ?? [])],
      ["Regions", names(h, aws.regions ?? [])],
      ...(aws.role_arn ? [["Role ARN", h("code", {}, aws.role_arn)]] : []),
      ["Verbs", names(h, aws.verbs ?? [])],
      ...((aws.governance_profiles ?? []).length ? [["Governance profiles", names(h, aws.governance_profiles)]] : []),
      ...((aws.governance_regions ?? []).length ? [["Governance regions", names(h, aws.governance_regions)]] : []),
      ...((aws.governance_verbs ?? []).length ? [["Governance verbs", names(h, aws.governance_verbs)]] : []),
    ]));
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

export function report(h, data) {
  const isContainer = data.environment === "container";
  const cacheMode = data.filesystem?.cache_mode;
  const summary = [
    `Environment for a new session · ${isContainer ? "Container" : "Local"}`,
    cacheMode && `Cache mode · ${cacheMode}`,
    data.governance_enforced && "Governance scope enforced",
  ].filter(Boolean).join(" · ");
  return [
    h("p", { class: "hint" }, summary),
    isContainer ? containerSection(h, data.container) : null,
    networkSection(h, data.network),
    data.repository_services.github.configured
      ? repositoryScope(
        h,
        "GitHub service settings",
        data.repository_services.github,
        isContainer ? "Host-side GitHub CLI commands are unavailable in container sessions." : null,
      )
      : null,
    repositoryScope(
      h,
      "Hugging Face",
      data.repository_services.huggingface,
      isContainer
        ? "Host-side Hugging Face commands are unavailable in container sessions; anonymous hf download works when huggingface.co is in the container network allowlist."
        : null,
    ),
    kubernetesSection(h, data.services?.kubernetes),
    awsSection(h, data.services?.aws),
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
