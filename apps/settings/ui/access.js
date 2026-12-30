// What a place may be, from the rules of a project. The same as `PathRules` in the harness: the
// rule closest to a path decides, and the project itself is writable if no rule says otherwise.

export const isBelow = (path, root) =>
  path === root || path.startsWith(root.endsWith("/") ? root : `${root}/`);

const parent = (path) => path.slice(0, path.lastIndexOf("/")) || "/";

export const ruleFor = (project, path) => project.rules.find((r) => r.path === path);

/** The access of a path, or null for a place that the project does not reach. */
export function accessAt(project, path) {
  for (let at = path; ; at = parent(at)) {
    const rule = ruleFor(project, at);
    if (rule) return rule.access;
    if (at === project.path) return "write";
    if (at === "/") return null;
  }
}

/** The access that a path has from what is around it. */
export const inherited = (project, path) =>
  path === project.path ? "write" : path === "/" ? null : accessAt(project, parent(path));

/** The project with another access for one path. */
export function withAccess(project, path, access) {
  const rules = project.rules.filter((r) => r.path !== path);
  const general = project.general.find((r) => r.path === path);
  if (general?.access === access) rules.push(general);
  else if (general || inherited({ ...project, rules }, path) !== access)
    rules.push({ path, access, source: "project" });
  return { ...project, rules };
}

export function withHost(project, name, access) {
  const hosts = project.hosts.filter((h) => h.name !== name);
  const general = project.general_hosts.find((h) => h.name === name);
  hosts.push(general?.access === access ? general : { name, access, source: "project" });
  return { ...project, hosts: hosts.sort((a, b) => (a.name < b.name ? -1 : 1)) };
}

/** Take a place outside the project out of it, with everything that is set inside. */
export function withoutRoot(project, root) {
  const kept = (r) => !isBelow(r.path, root) || isBelow(r.path, project.path);
  return { ...project, rules: project.rules.filter(kept) };
}

/** The places outside the project that no other rule is around, in order. */
export const outside = (project) =>
  project.rules
    .map((r) => r.path)
    .filter((p) => !isBelow(p, project.path))
    .filter((p) => !project.rules.some((r) => r.path !== p && isBelow(p, r.path)))
    .sort();

/** How many rules there are inside a folder that say something else than the folder. */
export function exceptions(project, path) {
  const access = accessAt(project, path);
  return project.rules.filter((r) => r.path !== path && isBelow(r.path, path) && r.access !== access)
    .length;
}

const said = (project) =>
  JSON.stringify([
    project.rules.map((r) => [r.path, r.access]).sort(),
    project.hosts.map((h) => [h.name, h.access]).sort(),
    project.repositories ?? null,
  ], (_key, value) => value && typeof value === "object" && !Array.isArray(value)
    ? Object.fromEntries(Object.entries(value).sort(([a], [b]) => a.localeCompare(b)))
    : value);

/** Whether two states give the same access, wherever in the file it comes from. */
export const isSame = (a, b) => said(a) === said(b);
