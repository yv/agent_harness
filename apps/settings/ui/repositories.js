const ACCESS = { closed: "Off limits", readonly: "Read only", durable: "Durable" };
const LEVELS = Object.keys(ACCESS);
const own = (map, key) => key != null && map && Object.hasOwn(map, key) ? map[key] : undefined;
const named = (map) => Object.keys(map ?? {});
const sorted = (values) => [...new Set(values)].sort((a, b) => a.localeCompare(b));

export function repositoryAccess(tree, host, account, repo) {
  const place = own(tree?.hosts, host);
  const group = own(place?.accounts, account);
  return own(group?.repos, repo) ?? group?.default ?? place?.default ?? tree?.default ?? "durable";
}

function normalized(tree) {
  if (!tree) return {};
  const hosts = Object.fromEntries(Object.entries(tree.hosts ?? {}).map(([host, place]) => [
    host.toLowerCase(), {
      ...place,
      accounts: Object.fromEntries(Object.entries(place.accounts ?? {}).map(([account, group]) => [
        account.toLowerCase(), {
          ...group,
          repos: Object.fromEntries(Object.entries(group.repos ?? {}).map(([repo, level]) => [
            repo.toLowerCase(), level,
          ])),
        },
      ])),
    },
  ]));
  return { ...tree, hosts };
}

function withValue(entries, key, value) {
  const result = { ...entries };
  if (value) return { ...result, [key]: value };
  delete result[key];
  return result;
}

export function withRepositoryAccess(tree, { host, account, name }, access) {
  if (!host) return withValue(tree, "default", access);
  const place = own(tree.hosts, host) ?? {};
  let updated = withValue(place, "default", access);
  if (account) {
    const group = own(place.accounts, account) ?? {};
    const edited = name
      ? { ...group, repos: withValue(group.repos, name, access) }
      : withValue(group, "default", access);
    updated = { ...place, accounts: { ...place.accounts, [account]: edited } };
  }
  return { ...tree, hosts: { ...tree.hosts, [host]: updated } };
}

export function narrowedRepositories(remotes) {
  return remotes.filter(({ host }) => host).reduce(
    (tree, remote) => withRepositoryAccess(tree, remote, "durable"),
    { default: "closed" },
  );
}

function compact(tree) {
  const hosts = Object.fromEntries(Object.entries(tree.hosts ?? {}).flatMap(([host, place]) => {
    const accounts = Object.fromEntries(Object.entries(place.accounts ?? {}).flatMap(([account, group]) => {
      const { repos, ...settings } = group;
      if (named(repos).length) settings.repos = repos;
      return Object.keys(settings).length ? [[account, settings]] : [];
    }));
    const settings = place.default ? { default: place.default } : {};
    if (named(accounts).length) settings.accounts = accounts;
    return Object.keys(settings).length ? [[host, settings]] : [];
  }));
  const settings = tree.default ? { default: tree.default } : {};
  if (named(hosts).length) settings.hosts = hosts;
  return settings;
}

export function repositoryTree(h, data, project, edit) {
  const tree = normalized(project.repositories ?? project.general_repositories);
  const ceilings = data.repository_ceilings ?? [];
  const remotes = data.checkout_remotes ?? [];
  const known = remotes.filter(({ host }) => host);
  const hosts = sorted(["github.com", "huggingface.co", ...named(tree.hosts), ...known.map(({ host }) => host),
    ...ceilings.flatMap((limit) => named(limit.hosts))]);
  function row(label, target, setting, aliases = []) {
    const { host, account, name } = target;
    const chosen = repositoryAccess(tree, host, account, name);
    const inherited = repositoryAccess(withRepositoryAccess(tree, target, ""), host, account, name);
    const effective = [chosen, ...ceilings.map((limit) => repositoryAccess(limit, host, account, name))]
      .reduce((a, b) => LEVELS.indexOf(a) <= LEVELS.indexOf(b) ? a : b);
    const choice = edit ? h("select", {
      "aria-label": `Access for ${[host, account, name, !name && label].filter(Boolean).join(" / ")}`,
      onchange: (event) => edit(compact(withRepositoryAccess(tree, target, event.target.value))),
    }, h("option", { value: "", selected: !setting }, `Inherit · ${ACCESS[inherited]}`),
    ...LEVELS.map((level) => h("option", { value: level, selected: level === setting }, ACCESS[level]))) : null;
    return h("div", { class: "repository-row" },
      h("span", { class: "repository-label" }, label,
        aliases.length ? h("small", {}, aliases.join(", ")) : null),
      effective !== chosen ? h("span", { class: "hint" }, `Limited to ${ACCESS[effective].toLowerCase()}`) : null,
      choice ?? h("span", {}, ACCESS[effective]));
  }
  function group(host, account, place, entries) {
    const limits = ceilings.map((limit) => own(own(limit.hosts, host)?.accounts, account));
    const repos = sorted([...named(place?.repos), ...entries.map(({ name }) => name),
      ...limits.flatMap((limit) => named(limit?.repos))]);
    return h("div", { class: "repository-group" }, h("h4", {}, account),
      row("Other repositories", { host, account }, place?.default),
      ...repos.map((name) => row(name, { host, account, name }, own(place?.repos, name),
        sorted(entries.filter((entry) => entry.name === name).map((entry) => entry.remote)))));
  }
  function hostView(host) {
    const place = own(tree.hosts, host);
    const found = known.filter((remote) => remote.host === host);
    const accounts = sorted([...named(place?.accounts), ...found.map(({ account }) => account),
      ...ceilings.flatMap((limit) => named(own(limit.hosts, host)?.accounts))]);
    return h("div", { class: "repository-host" },
      h("h3", {}, host === "github.com" ? "GitHub" : host === "huggingface.co" ? "Hugging Face" : host),
      row("Other accounts and organizations", { host }, place?.default),
      ...accounts.map((account) => group(host, account, own(place?.accounts, account),
        found.filter((remote) => remote.account === account))));
  }
  const add = (event) => {
    event.preventDefault();
    const fields = event.target.elements;
    const [host, account, name] = ["host", "account", "repo"].map((key) => fields[key].value.trim().toLowerCase());
    const validName = (value) => /^[\w.-]+$/.test(value) && value !== "." && value !== "..";
    if (!/^[\w.-]+(?::\d+)?$/.test(host) || host.includes("_") ||
        !validName(account) || (name && !validName(name))) {
      fields.account.setCustomValidity("Enter a host, an account or organization, and optionally a repository name.");
      fields.account.reportValidity();
      fields.account.setCustomValidity("");
      return;
    }
    const setting = repositoryAccess(tree, host, account, name);
    edit(withRepositoryAccess(tree, { host, account, name }, setting));
  };
  return h("section", { class: "repository-scope" },
    h("h2", {}, "Repository permissions"),
    h("p", { class: "hint" }, "Durable repositories can be edited where the session mode and service rules allow. Enforced statically on git, gh, hf, and recognized repository API curl calls (not a network-level sandbox filter). Destructive operations still follow the permission policy."),
    edit ? h("div", { class: "repository-actions" },
      h("button", { type: "button", disabled: !known.length,
        onclick: () => edit(narrowedRepositories(known)) }, "Narrow permissions"),
      project.repositories ? h("button", { type: "button", onclick: () => edit(null) }, "Use defaults") : null,
      h("span", { class: "hint" }, known.length ? "Keep the checkout’s remotes writable and close other repositories." : "No supported checkout remotes found.")) : null,
    known.length !== remotes.length
      ? h("p", { class: "hint" }, "Some checkout remotes have no recognizable hosted repository address.") : null,
    row("Default for all repositories", {}, tree.default),
    ...hosts.map(hostView),
    edit ? h("form", { class: "repository-add", onsubmit: add },
      h("input", { name: "host", value: "github.com", placeholder: "Git host", "aria-label": "Git host", required: true }),
      h("input", { name: "account", placeholder: "Account or organization", "aria-label": "Account or organization", required: true }),
      h("input", { name: "repo", placeholder: "Repository (optional)", "aria-label": "Repository name" }),
      h("button", { type: "submit" }, "Add rule")) : null,
  );
}
