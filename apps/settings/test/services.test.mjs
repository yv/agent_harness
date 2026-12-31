import assert from "node:assert/strict";
import { test } from "node:test";
import { report } from "../ui/services.js";

const h = (tag, properties, ...children) => ({ tag, properties, children });
const texts = (node) => {
  if (node == null || typeof node === "boolean") return [];
  if (typeof node === "string") return [node];
  if (Array.isArray(node)) return node.flatMap(texts);
  return (node.children ?? []).flatMap(texts);
};

test("services report renders network, kubernetes, aws, cache mode, and container notes", () => {
  const data = {
    environment: "container",
    governance_enforced: true,
    filesystem: { cache_mode: "workspace" },
    container: {
      runtime: "docker",
      image: "python:3.13",
      workdir: "/workspace",
      limits: { memory: "4g", cpus: 2, pids: 512, wall_seconds: 3600 },
    },
    network: {
      mode: "allowlist",
      hosts: ["api.example.com"],
      deny_hosts: ["bad.example"],
      governance_deny_hosts: ["blocked.example"],
      rules: { "api.example.com": { methods: ["GET"], paths: ["/v1"] } },
    },
    repository_services: {
      github: { configured: true, repos: ["org/app"], allow_read: true, allow_write: false, allow_public: false, governance_forbid_public: false, governance_repos: [] },
      huggingface: { configured: true, repos: ["org/model"], allow_read: true, allow_write: false, allow_public: false, governance_forbid_public: true, governance_repos: [] },
    },
    services: {
      kubernetes: { configured: true, contexts: ["staging"], namespaces: ["app"], verbs: ["get"], governance_contexts: [], governance_namespaces: [], governance_verbs: [] },
      aws: { configured: true, profiles: ["dev"], regions: ["eu-west-1"], role_arn: null, verbs: ["s3:ls"], governance_profiles: [], governance_regions: [], governance_verbs: [] },
    },
    plugins: [],
  };
  const all = texts(report(h, data)).join(" ");
  assert.match(all, /Container/);
  assert.match(all, /Cache mode · workspace/);
  assert.match(all, /Governance scope enforced/);
  assert.match(all, /python:3\.13/);
  assert.match(all, /api\.example\.com/);
  assert.match(all, /blocked\.example/);
  assert.match(all, /Host-side GitHub CLI commands are unavailable in container sessions/);
  assert.match(all, /anonymous hf download works/);
  assert.match(all, /Kubernetes/);
  assert.match(all, /staging/);
  assert.match(all, /AWS/);
  assert.match(all, /eu-west-1/);
});
