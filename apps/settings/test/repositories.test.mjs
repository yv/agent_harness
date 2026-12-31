import assert from "node:assert/strict";
import { test } from "node:test";
import { isSame } from "../ui/access.js";
import { narrowedRepositories, repositoryAccess, repositoryTree, withRepositoryAccess } from "../ui/repositories.js";

const remotes = [
  { host: "github.com", account: "example", name: "app", remote: "origin" },
  { host: "forge.example:2222", account: "team", name: "mirror", remote: "backup" },
];

test("narrowing stages durable checkout remotes and closes every other repository", () => {
  const project = { repositories: null, rules: [], hosts: [] };
  const h = (tag, properties, ...children) => ({ tag, properties, children });
  const nodes = (node) => !node?.children ? [] : [node, ...node.children.flatMap(nodes)];
  let edited;
  const view = repositoryTree(h, { checkout_remotes: remotes }, project, (tree) => { edited = tree; });
  nodes(view).find(({ children }) => children.includes("Narrow permissions")).properties.onclick();
  assert.deepEqual(edited, narrowedRepositories(remotes));
  assert.equal(isSame(project, { ...project, repositories: edited }), false);
  assert.equal(repositoryAccess(edited, "github.com", "example", "app"), "durable");
  assert.equal(repositoryAccess(edited, "forge.example:2222", "team", "mirror"), "durable");
  assert.equal(repositoryAccess(edited, "github.com", "example", "other"), "closed");
  assert.equal(repositoryAccess(edited, "other.example", "team", "mirror"), "closed");
});

test("a named repository inherits the account default when its own rule is cleared", () => {
  assert.equal(repositoryAccess({}, "github.com", "example", "app"), "durable");
  let tree = narrowedRepositories(remotes);
  tree = withRepositoryAccess(tree, { host: "github.com", account: "example" }, "readonly");
  assert.equal(repositoryAccess(tree, "github.com", "example", "app"), "durable");
  assert.equal(repositoryAccess(tree, "github.com", "example", "other"), "readonly");
  tree = withRepositoryAccess(tree, remotes[0], "");
  assert.equal(repositoryAccess(tree, "github.com", "example", "app"), "readonly");
});

test("repository tree shows Hugging Face alongside GitHub by default", () => {
  const project = { repositories: null, rules: [], hosts: [] };
  const h = (tag, properties, ...children) => ({ tag, properties, children });
  const nodes = (node) => !node?.children ? [] : [node, ...node.children.flatMap(nodes)];
  const view = repositoryTree(h, { checkout_remotes: [] }, project, () => {});
  const headings = nodes(view).filter(({ tag }) => tag === "h3").flatMap(({ children }) => children);
  assert.ok(headings.includes("GitHub"));
  assert.ok(headings.includes("Hugging Face"));
});
