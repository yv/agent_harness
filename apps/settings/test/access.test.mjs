import assert from "node:assert/strict";
import { test } from "node:test";
import { accessAt, exceptions, isSame, outside, withAccess, withoutRoot } from "../ui/access.js";

const rule = (path, access, source = "project") => ({ path, access, source });
const app = (...rules) => ({ path: "/src/app", rules, hosts: [], general: [], general_hosts: [] });

test("the closest rule decides", () => {
  const project = app(rule("/src/app/p", "deny"), rule("/src/app/p/n", "read"));
  assert.equal(accessAt(project, "/src/app/x"), "write");
  assert.equal(accessAt(project, "/src/app/p/x"), "deny");
  assert.equal(accessAt(project, "/src/app/p/n/x"), "read");
  assert.equal(accessAt(project, "/src/app/pp"), "write");
  assert.equal(accessAt(project, "/src/other"), null);
  assert.equal(exceptions(project, "/src/app"), 2);
});

test("a place that is as what is around it needs no rule", () => {
  let project = withAccess(app(), "/src/app/p", "deny");
  assert.deepEqual(project.rules, [rule("/src/app/p", "deny")]);
  project = withAccess(project, "/src/app/p", "write");
  assert.deepEqual(project.rules, []);
  project = withAccess(project, "/src/app", "read");
  assert.deepEqual(project.rules, [rule("/src/app", "read")]);
});

test("a general rule is overruled by name, and comes back", () => {
  const general = rule("/src/app/p", "deny", "default");
  let project = withAccess({ ...app(general), general: [general] }, general.path, "write");
  assert.deepEqual(project.rules, [rule("/src/app/p", "write")]);
  project = withAccess(project, general.path, "deny");
  assert.deepEqual(project.rules, [general]);
});

test("places outside the project", () => {
  const project = app(rule("/lib", "read"), rule("/lib/x", "deny"), rule("/src", "deny"));
  assert.deepEqual(outside(project), ["/lib", "/src"]);
  assert.deepEqual(outside(withoutRoot(project, "/lib")), ["/src"]);
  const own = app(rule("/src", "deny"), rule("/src/app/p", "read"));
  assert.deepEqual(withoutRoot(own, "/src").rules, [rule("/src/app/p", "read")]);
});

test("the order of rules makes no change", () => {
  const [a, b] = [rule("/a", "read"), rule("/b", "read")];
  assert.ok(isSame(app(a, b), app(b, a)));
  assert.ok(!isSame(app(a), app(rule("/a", "write"))));
  assert.ok(isSame(app(a), app(rule("/a", "read", "default"))));
});
