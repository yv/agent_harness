---
title: User documentation and GitHub Pages
kind: plan
status: active
created: 2026-12-30
updated: 2026-12-30
related: [implementation_stages.md]
---

# User documentation and GitHub Pages

Status: The README, documentation site, and publishing workflow are ready for review. GitHub Pages is configured to publish through Actions. The first deployment and hosted link check await the workflow reaching `main`.

## First-run README [review]

Keep the project summary, prerequisites, setup with `uv`, provider key setup, and a short Verre walkthrough ending with a read-only task on a checkout. Immediately below the Verre walkthrough, show one command for trying the same task from the terminal. Give each path a success check and link to troubleshooting for common launch failures. Keep links to the documentation, `SPEC.md`, and the license. Move optional integrations, configuration tables, platform-specific setup details, and contributor instructions to the site.

Verre exposes the permission prompts, current plan, and session cost. The terminal example gives readers who already have a checkout and a working sandbox a second entry point. The site should explain the difference between interactive approvals and headless permission settings before users run unattended tasks.

## Site navigation [review]

| Section | Pages and the questions they answer |
| --- | --- |
| **Start here** | **Install and run your first task** covers supported hosts, prerequisites, key setup, and the Verre walkthrough. **Other ACP clients and the CLI** covers the stdio launcher, working directory, and headless runs. **Troubleshooting** starts with launch logs, missing tools, and sandbox setup on MacOS and Linux. |
| **Use the harness** | **Work in a session** explains the explorer and worker, approvals for delegated edits, session history, budgets, and what happens during long tasks and context compaction. **Choose models and profiles** covers model tags, fallback, and bundle selection. **Inspect a run** covers trace files, costs, replay, and scrubbing before sharing logs. |
| **Permissions and environments** | **Choose a mode and environment** explains what actions are allowed or prompted for and how to choose between local, container, and networked development. **Set project scope** walks through observing effective scope, narrowing it for a workspace, and diagnosing a request. **Run in a container** covers local images, live and disposable workspaces, Compose or devcontainer setups, and egress. **Use package registries and remote tools** explains toolchain caches, private registries, credentials, and scoped services. |
| **Extensions** | **Use skills, MCP, and web tools** covers discovery, OAuth, opt-outs, optional Exa setup, and which agents get each capability. **Use or write a CLI plugin** covers shipped plugins, scope requirements, declarations, and validation. |
| **Reference** | **CLI** covers commands, flags, and defaults. **Configuration** covers bundle and model settings, user files, and where each setting takes effect. **Scope and permission rules** gives the `scope.yaml` schema and precedence, the mode decision tables, credential handling, and platform-specific limits. |
| **Contribute and evaluate** | **Architecture and development** gives the repository map, test command, and links to the spec and proposal board. **Benchmark the explorer** covers the localization suite, dataset setup, split selection, scoring, reproducibility, and experiment outputs. |

For the first publication, prioritize getting a local session running and helping users understand or change what it may access. Make container setup the next complete walkthrough. Use the existing README material to give trace inspection and the other sections a usable first pass. Add deeper coverage where a concrete user task or reference question calls for it.

## Migration and verification

| Existing material | Where to take it and what to verify |
| --- | --- |
| README setup, Verre, ACP, CLI, and models | Move the extended walkthroughs and examples into **Start here**, **Use the harness**, and **Reference**. Check launcher arguments and platform prerequisites against `bin/harness-acp`, CLI help, and ACP tests. |
| README command rules and `docs/permissions.md` | Use the permissions scenarios to organize the how-to pages. Rebuild the decision table from `permissions/policy.yaml` and runtime tests. Verify old examples about out-of-scope commands, trials and retries, local read roots, and `gh`/`hf` access before reusing them. |
| README scope, containers, and package tooling | Check examples against the scope parser and the scope, sandbox, container, and registry tests. Use the containment, local sandbox, closed-world Docker, registry, and Java proposals for rationale, setup cases, and known limits. Verify behavior for each service before describing it as supported. |
| README long sessions, worker, extensions, and traces | Check current defaults and behavior against the bundle, CLI, and tests. Use the worker, compaction, skills/MCP, and content-filter proposals to identify useful examples and limits. |
| README benchmarks, repository map, and tests | Move them to **Contribute and evaluate**. Use `harness eval --help` and the runner to verify suites and outputs. The CLI currently exposes the localization suite. Explain what it measures and what the results contain. |

Use the implementation, tests, and shipped configuration to establish current behavior. Use `SPEC.md` and proposals for design rationale and work status. Link to those from contributor pages when useful. Review examples and excerpts before publication for real infrastructure details, account identifiers, and trace data.

## Compiler and publishing [review]

Use **Sphinx with MyST-Parser**. The project already uses Python and `uv`, and MyST lets the site reuse Markdown while adding cross-references for commands, settings, and permission rules. Sphinx can build searchable HTML and fail CI on documentation warnings. Zensical is a credible option for a straightforward Markdown site. Sphinx fits the amount of structured reference material anticipated here. [Sphinx Markdown support](https://www.sphinx-doc.org/en/master/usage/markdown.html) · [Sphinx build command](https://www.sphinx-doc.org/en/master/man/sphinx-build.html) · [Zensical Markdown compatibility](https://zensical.org/docs/compatibility/mkdocs/)

Put the compiler and theme in a `docs` dependency group managed by `uv`. Keep the published sources in `docs/` and build HTML into an ignored directory. For the CLI reference, start with checked examples and help output derived from the argument parser where it reduces duplication. Add Python API documentation when there is a public interface readers need to use.

Use GitHub Pages with **GitHub Actions** as the publishing source. Build and validate the HTML on pull requests. Automatically build and deploy on every push to `main`, including merges and bug fixes. Use the same trigger for documentation and code changes so the published reference follows the implementation. Keep a manual run available for retries. Serve the latest `main` docs at the repository’s `github.io` project URL. Verify navigation, search, assets, and deep links at the project URL before adding the site link to the README. [GitHub Pages publishing source](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site) · [Pages workflow](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages)

Verified on MacOS that the locked build renders without warnings and resolves links, anchors, assets, and the search index under a project URL prefix. The workflow passes actionlint. Scope and container configuration examples were checked through the CLI. The README links to the source documentation while the first deployment is pending.
