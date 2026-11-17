# TC Studio Skills ecosystem integration research

**Implementation update (2026-11-13):** This file preserves the original research proposal.
The current implementation follows Agent Skills with a TC-owned StrictYAML parser and archive controls;
it compares validation concepts with `skills-ref` without vendoring that demonstration package.
The initial source adapter uses approved GitHub repositories and fixed commits, not the Vercel/OpenSkills CLI.
See [implementation and verification](EXTENSION_IMPLEMENTATION.md) and [operations](EXTENSION_OPERATIONS.md)
for the shipped boundary, rather than treating every option below as implemented.

**Original research status (2026-11-12):** Research / Proposed; no runtime implementation or integration acceptance at that point. The implementation update above records the subsequent decision.

**Researched:** 2026-11-12 (Asia/Shanghai). Repository, release and registry observations below were retrieved on this date; commit and release timestamps are UTC.

**Scope:** Agent Skills format, parsing/loading, installation and catalog sources. Product inputs supplied by the main task: Python/smolagents + React/Vite; verified Python floor `>=3.11`; existing skills are scoped Python scripts; standard `SKILL.md` import/market support is pending; deployment is one host, multiple processes, SQLite. These are inputs, not a repeated product source audit. Protocol SDKs, gateways and MCP integration are outside this research.

## Original recommendation (superseded where noted above)

Adopt the Agent Skills format and progressive disclosure model. **Narrowly vendor/fork the Apache-2.0 `skills-ref` parsing/validation code as a starting point for a TC-owned Python loader**, with explicit hardening and compatibility tests before production. Do not adopt it as an unchanged production dependency: its own README says it is for demonstration and “not meant to be used in production.” Python `>=3.11` matches the supplied product floor. [A-SPEC] [A-GUIDE] [A-REF] [A-PY]

For remote installation, **optionally integrate the published programmatic API of `skills@1.8.1` in an isolated import worker**, if broad source handling justifies a Node runtime. This API exists, includes installation into a plain staging directory, and is preferable to forking the whole CLI or parsing terminal output. It requires Node `>=22.20.0`; React/Vite build tooling does not establish that this runtime exists in the deployed backend. Keep Python loading and execution independent of that worker. [V-PKG] [V-API] [V-EXPORT]

Start the catalog with explicitly approved repository + commit + skill-path entries, including selected skills from `anthropics/skills`. Use OpenSkills as a reference for discovery/read flows, not as the backend extension manager. None of the inspected components supplies TC Studio tenant authorization, approval policy, atomic activation or a smolagents execution contract. No Redis requirement follows from these components; retain the supplied single-host/SQLite boundary and implement coordination there if this proposal proceeds.

## Concise candidate matrix

| Candidate | Verified license and runtime | Actual interface / useful scope | Proposed use and material limit |
|---|---|---|---|
| [`agentskills/agentskills`][A-REPO] specification | Code: Apache-2.0; README says documentation CC-BY-4.0. Governance explicitly assigns specifications Apache-2.0 and other documentation CC-BY-4.0. The format itself imposes no Python/Node runtime. [A-README] [A-GOV] | `SKILL.md` YAML metadata + Markdown; optional scripts/references/assets; metadata → instructions → resources. Directory placement is a client convention. [A-SPEC] [A-GUIDE] | **Adopt as the format baseline**, pinned to the inspected commit. A format is not a loader, installer, registry or guarantee that scripts can execute. Preserve the notices appropriate to any copied artifact. |
| `skills-ref`, inside the same repository | Apache-2.0; source version `0.1.0`; Python `>=3.11`; runtime dependencies `click>=8.0`, `strictyaml>=1.7.3`. [A-REF-LIC] [A-PY] | Real Python library: `validate`, `read_properties`, `find_skill_md`, `to_prompt`, models/errors. Also a Click CLI. No repository installer or execution API. [A-INIT] [A-CLI] | **Narrow fork/vendor of parser, validator, models and relevant tests**. Upstream explicitly demonstration-only. Add bounded input handling, full metadata validation and TC-controlled resource access; do not mistake the CLI for a backend service. [A-REF] [A-PARSER] [A-VALIDATOR] |
| [`vercel-labs/skills`][V-REPO], npm `skills@1.8.1` | MIT, copyright Vercel; ESM; Node `>=22.20.0`. Published package includes third-party notices. Git sources invoke Git; fallback paths can invoke `gh`/SSH. [V-LIC] [V-PKG] [V-NOTICES] [V-GIT] | **CLI and public JS library**, including `resolveSource`, `installSkills`, `listSkills`, `removeSkills`, agent helpers and diagnostics. Fetches/discovers sources and installs files for agent directories. [V-EXPORT] [V-API] | **Optional integration through the public API**, pinned, in a restricted import worker. Useful `universal` target + copy mode + strict duplicate/symlink settings. It is a local filesystem installer, not a tenant-aware extension service or script runner. |
| [`numman-ali/openskills`][O-REPO], `1.5.0` | Apache-2.0, confirmed from `LICENSE` despite GitHub API classifying it `NOASSERTION`; Node `>=20.6.0` declared; Git required for repository installs. [O-LIC] [O-PKG] [O-README] | CLI: install/read/sync/list/update/remove/manage. `main` points to `dist/cli.js`; inspected entrypoint calls `program.parse()`. Internal exported functions are not a documented stable library API. [O-PKG] [O-CLI] | **Reference only** for progressive disclosure and agent-facing reads. Shell-interpolated clone command, dereferencing copies, filesystem/home scopes and permissive frontmatter handling are unsuitable as a direct multiuser backend boundary. Static observations, not a demonstrated deployed exploit. [O-INSTALL] [O-YAML] |
| [`anthropics/skills`][H-REPO] | Current README identifies many skills, including Office skills, as Apache-2.0. Directly checked `docx` and `frontend-design` licenses agree. Review each chosen directory and third-party notices; no single runtime floor applies to all skills. [H-README] [H-DOCX-LIC] [H-FRONT-LIC] [H-NOTICES] | Content repository, template and Claude Code plugin marketplace manifest; not an install/load library. Its old spec path redirects readers to agentskills.io. [H-TEMPLATE] [H-MARKET] [H-SPEC] | **Curated catalog source and compatibility fixtures**. A selected skill still needs dependency/tool adaptation and acceptance in TC Studio. Do not install every skill or treat Claude-specific assumptions as an executable contract. |

## Maintainers and version boundaries

These observations establish repository identity and a reproducible research snapshot, not support SLAs or security certification. “Latest” is only as observed on the research date.

| Repository / accountable upstream | Inspected commit and last commit time (UTC) | Release / distribution boundary |
|---|---|---|
| Agent Skills organization; governance names lead maintainers Mahesh Murag and David Soria Parra. `skills-ref` package author is Keith Lazuka; that does not override the project maintainer list. [A-MAINT] [A-PY] | [`83021e2be457a9b6679148719c1f6074f0ad975e`][A-HEAD], 2026-11-04 19:47:24; governance/maintainer adoption. | GitHub releases and tags returned empty lists. `skills-ref` `0.1.0` is source package metadata, **not a numbered specification version or a verified PyPI distribution**. Governance says future specification releases will be tagged. [A-RELEASES] [A-TAGS] [A-GOV] |
| Vercel Labs organization; npm lists maintainers `rauchg`, `quuu`. [V-NPM] | [`e781cb4d07433dfe1d19e924ed45cc61738c55ec`][V-HEAD], 2026-11-10 23:59:13, tag `v1.8.1`. | GitHub release `v1.8.1`: 2026-11-10 23:59:25; npm latest also `1.8.1`. Release `v1.8.0` explicitly introduced the programmatic API; older CLI-only descriptions cannot be carried across this boundary. `v1.8.1` restored the CLI subpath export and updated dependencies. [V-R180] [V-R181] [V-NPM] |
| OpenSkills repository owner/commit author Numman Ali; npm maintainer `nummanali`; not an Anthropic project. [O-NPM] [O-HEAD] [O-SECURITY] | [`57d933a4f0d5c8659bd8b285f50fb9554360f0b3`][O-HEAD], 2026-01-18 13:09:49. | Latest GitHub release/npm version `1.5.0`; release 2026-01-17 19:04:07, tag commit `3251f0ad436996c392ba0d5e1bfc7e1700149995`. Head is four commits ahead; comparison changes maintainer notes and `CLAUDE.md`, not the inspected runtime source. The older observed activity is a maintenance-cadence consideration, not proof of abandonment. [O-RELEASE] [O-COMPARE] [O-NPM] |
| Anthropic organization; marketplace manifest owner field names Keith Lazuka. The manifest owner is not evidence of a complete maintainer roster. [H-REPO] [H-MARKET] | [`2c5958ecac7cee2b583967a2c4981d0f4a75c579`][H-HEAD], 2026-11-06 22:32:28: “Move Office skills to the Apache 2.0 license.” | No GitHub tags/releases returned. Manifest `metadata.version: "1.0.0"` is not a repository release or a skill compatibility version. Current Office licensing must not be generalized to older snapshots. [H-RELEASES] [H-TAGS] [H-MARKET] |

## What can actually be reused

### Python format/loading boundary

The public `skills_ref.validate(Path)` returns a list of metadata errors; `read_properties(Path)` returns `SkillProperties` and explicitly does **not** perform full validation. `to_prompt(list[Path])` renders a catalog, not the skill body. Internal `parser.parse_frontmatter(content)` returns `(metadata, body)`, but it is not re-exported as a public body-loading API. A fork can expose a TC-owned pure parser without pretending this is an existing stable upstream loader interface. [A-INIT] [A-PARSER] [A-VALIDATOR] [A-PROMPT]

The reference validator covers allowed top-level keys, name/parent-directory matching, name/description limits and compatibility length. It is not complete policy enforcement: for example, it does not validate all optional metadata value shapes, and its compatibility check enforces the maximum but not the specification's nonempty minimum. The parser also accepts lowercase `skill.md`, whereas the specification names `SKILL.md`. These are static source differences to make explicit in the import profile. Preserve relevant upstream tests and add independent cases for the TC profile before production; no tests were run here. [A-SPEC] [A-PARSER] [A-VALIDATOR] [A-TESTS]

`Path.exists/is_dir/read_text` and `to_prompt`'s `Path.resolve()` do not create a tenant or symlink containment boundary. `to_prompt` also emits resolved host paths. TC should generate its own authorized catalog with opaque skill/version identifiers and a dedicated activation/resource-read tool. The official client guide explicitly supports dedicated activation tools and cloud-specific discovery; neither raw filesystem access nor an Anthropic-specific XML layout is required. [A-PARSER] [A-VALIDATOR] [A-PROMPT] [A-GUIDE]

**Proposed narrow fork scope:** parser + models + validator + relevant fixtures, recording the exact upstream commit, license and local modifications. Add UTF-8/size/depth/file-count bounds, complete accepted-field type checks, stable handling of unknown fields, deterministic name collisions and resource containment. Keep TC ownership, bot bindings, approval state and immutable version identifiers outside untrusted frontmatter. Upstream's guide describes lenient loading, while the specification defines stricter format constraints; TC should document whether each deviation is rejected or imported with a warning. [A-SPEC] [A-GUIDE] [A-REF-LIC]

### Optional Vercel installation adapter

The public API is useful enough to integrate rather than fork. `resolveSource(source, {cwd, ref})` returns a `SkillSource` with source metadata, discovered skills and `dispose()`. `installSkills` accepts that handle or a source string. A supplied handle remains caller-owned and must be disposed; an internally fetched string source is cleaned up by the library. A GitHub fast path without `ref` may omit `source.commit`; use a full approved commit and verify the resolved commit. [V-API] [V-RESOLVE]

The following is a **proposed, unrun adapter shape**, based on directly inspected `1.8.1` public APIs. Variables are backend-controlled. It is not an import endpoint accepting arbitrary user strings:

```typescript
import { resolveSource, installSkills } from 'skills'; // pin package to 1.8.1

const source = await resolveSource(approvedRepositoryUrl, {
  cwd: privateJobDirectory,
  ref: approvedFullCommitSha,
});
try {
  if (source.source.commit !== approvedFullCommitSha) {
    throw new Error('Unverified source revision');
  }
  const result = await installSkills(source, {
    cwd: privateJobDirectory,
    scope: 'project',
    agents: ['universal'],
    mode: 'copy',
    duplicates: 'error',
    symlinks: 'reject',
    lockfile: false,
    telemetry: false,
    onWarning: recordImportWarning,
    skills: approvedSkillNames,
  });
  if (result.failed.length || result.skipped.length) {
    throw new Error('Incomplete import');
  }
  // TC must still verify exact expected outputs, original metadata, licenses,
  // all staged files and compatibility before publishing an immutable version.
} finally {
  await source.dispose();
}
```

`universal` + copy writes `<cwd>/.agents/skills/<name>`. Options above avoid auto-detection of agent targets, global installs and default telemetry. Default API behavior is `scope: project`, `mode: auto`, `duplicates: first`, `symlinks: follow`, lock files enabled and telemetry enabled. Capture warnings: without a handler they are dropped. Some operations throw; per-target failures also appear in `result.failed`. Cancellation is checked between steps and does not interrupt a running clone. [V-API] [V-TYPES] [V-INSTALL]

The inspected installer has real path checks and rejects/skips unsafe symlinks; it should not be described as having no such safeguards. Default copy handling resolves in-skill symlinks, skips escaping/broken/cyclic links with warnings, and the strict option rejects selected skills containing symlinks before installation writes. Archive handling has path/link/size/count checks. These are useful controls, **not a demonstrated sandbox or complete server-side threat model**. [V-INSTALL] [V-COPY] [V-ARCHIVE] [V-DOWNLOAD]

Further backend limits remain material: Git permits several transports, inherits process environment/configuration and initializes recursive submodules; clone failures can fall back to `gh` or SSH. Downloads can follow redirects. Do not give a general import request the web process's home, ambient credentials, host filesystem or unrestricted network reach. Use backend-approved source records, restricted egress and a private worker environment; pin/reject submodules explicitly under TC policy. API source discovery is not a full Agent Skills validator. [V-GIT] [V-DOWNLOAD] [V-DISCOVER]

The local lock format is version 2 and stores provenance/content hashes, but it is JSON read/modify/write using `writeFile`, not a multi-process transactional tenant registry. Installation cleans and populates target directories rather than providing TC-wide atomic activation. Retain TC's own version/provenance records and publish only from complete staging; disabling the upstream lock in this adapter does not remove that requirement. [V-LOCK] [V-COPY]

### OpenSkills and catalog sources

OpenSkills `read` prints a skill's content and base directory; `sync` creates an `AGENTS.md` catalog instructing the agent to invoke the CLI. This is a useful illustration of lazy loading, not a smolagents execution adapter. Search order is project `.agent/skills`, home `.agent/skills`, project `.claude/skills`, home `.claude/skills` — **singular `.agent`**, unlike Vercel's `.agents`. Readers follow directory symlinks. Installation has lexical destination checks but uses recursive `cpSync(..., {dereference: true})`; the clone command is interpolated through `execSync`. Do not transplant these routines into a backend handling untrusted inputs. [O-READ] [O-AGENTS] [O-DIRS] [O-SKILLS] [O-INSTALL]

OpenSkills' “same marketplace” wording should not be interpreted as an implemented multiuser marketplace API. Its README points to GitHub content and its marketplace helper is a hardcoded name list used for conflict warnings. Also, `SECURITY.md` says “Only dependency: commander”, while the directly inspected package manifest has four runtime dependencies; use the manifest rather than that stale inventory statement. [O-README] [O-MARKET] [O-SECURITY] [O-PKG]

| Catalog/source option | Verified behavior | TC Studio recommendation |
|---|---|---|
| Approved Git repositories, initially selected `anthropics/skills` directories | Actual folders and a Claude Code marketplace manifest group skill paths. Current `docx` instructions assume tools such as npm `docx`, Pandoc and document rendering utilities; portability requires more than copying Markdown. [H-MARKET] [H-DOCX] | **Initial source.** Store repository identity, full commit, original path, file/content digest, applicable license/notices and compatibility review. Import only selected entries; review updates as new versions. The manifest is a grouping hint, not TC authorization. |
| Vercel `skills.sh` discovery | CLI `find` calls `${SKILLS_API_URL || 'https://skills.sh'}/api/search`, consuming skill/source/install-count fields. Search is not exported by the inspected public package entrypoint. [V-FIND] [V-EXPORT] | Optional future discovery/link-out. Do not make the initial catalog depend on undocumented hosted API stability, ranking, redistribution terms or a search hit's trustworthiness. Those service contracts were not verified. |
| Vercel well-known provider | Inspected code probes `/.well-known/agent-skills/index.json`, then legacy `/.well-known/skills/index.json`; supports legacy file lists and a discovery `0.2.0` artifact/digest schema. Digest mismatch is rejected. [V-WELLKNOWN] | Reference/optional later source adapter. This provider support is not proof that the core `SKILL.md` spec mandates discovery `0.2.0`, or that a digest authenticates a publisher. The referenced schema URL could not be fetched successfully in this run; independent schema compatibility remains unverified. |

## TC-owned multiuser boundary (proposed)

These are recommendations derived from the gaps above, not claims that the current product implements them:

1. **Import is a separate operation from activation and execution.** Import into a private job directory; validate the original `SKILL.md`, complete bundle, licenses and resources before publishing immutable content. Format validity, successful copying, permitted activation and runnable scripts are separate states. The standard leaves supported script languages to the agent implementation; `compatibility` is descriptive and `allowed-tools` is experimental, not an authority grant. [A-SPEC]
2. **Bind access to authenticated scope and an immutable version.** Every list/activate/read/run lookup must check the appropriate issuer/tenant/subject, bot binding and enabled version. Human skill names and CLI project/global scopes are not tenant identifiers. Do not discover from the server account's home or accept host paths from the model. Check resource containment, reject links/special files under the chosen import policy, and prevent concurrent mutation of published bundles.
3. **Keep execution within TC's capability/approval boundary.** Loading instructions may enable an instruction-only skill. Bundled Bash/JavaScript/Python commands are not automatically supported by the existing scoped Python-script implementation; incompatible packages should remain non-runnable with a concrete reason. Reviewed Markdown cannot grant extra tools, credentials, network access or approval bypasses. Dependency provisioning belongs to an explicit reviewed runtime profile, not automatic execution of installer instructions in a skill.
4. **Use the existing single-host deployment model.** Proposed SQLite records hold scoped source/version metadata, review/activation state and import jobs. Use short database transactions for job claims/version binding, with leases/idempotency for process recovery; do network/file work outside the write transaction. Use private staging and atomic same-filesystem publication of immutable bundles, then bind the completed version in SQLite. Define crash recovery for the filesystem/DB gap. A process-local mutex alone cannot coordinate all workers. This is a design proposal, not a tested schema or proof of concurrent correctness; it adds no Redis requirement.
5. **Keep the UI declarative.** React/Vite can present sources, versions, review/compatibility state and approved bindings. Runtime discovery/activation uses the authorized Python catalog. The browser does not run the installer or receive backend host paths/credentials.

## Evidence limits and next acceptance work

**Verified in this research:** actual repository identities; pinned source files; license texts described above; declared runtime floors; current GitHub commit/tag/release metadata; npm latest metadata for the two CLIs; actual exported APIs and relevant directory/copy/discovery behavior by static inspection. Primary GitHub files/API responses and npm registry metadata support the conclusions. A documentation index was used only for navigation; all material candidate claims were checked against upstream files. Some raw HTTP reads were truncated and retried; no incomplete response is used to claim a complete license or API review.

**Unrun / partial:** no dependency installation, package execution, upstream test suite, installer, network-source import, malicious-bundle experiment, smolagents integration, container isolation, tenant/concurrency test, browser acceptance or real-user-data processing. npm tarball bytes/provenance and full transitive dependency compatibility/license inventories were not independently audited. `skills-ref` PyPI publication was not established. Anthropic license/runtime checks sampled named skills and do not certify the whole repository. The well-known schema endpoint failed with TLS EOF; `skills.sh` availability, terms, redistribution rights and service contract were not verified. No implementation, commit or push was made.

**Before implementing the recommendation:** confirm whether the deployment will include Node `>=22.20.0`; otherwise keep Vercel as a reference and begin with reviewed bundles/curated imports. Establish fixtures for metadata/body parsing, directory/name differences, optional fields, duplicates, symlinks and traversal, instruction-only versus executable skills, unavailable dependencies, scoped activation/resource reads, and concurrent/crashed imports. Verify pinned package artifacts and relevant notices. These checks are the work needed to convert this proposal into an accepted integration; this document does not claim them as passed.

## Primary sources

Links to source files are pinned to the inspected commits. Release/registry endpoints are observations at the research date; moving endpoints can subsequently change.

[A-REPO]: https://github.com/agentskills/agentskills
[A-HEAD]: https://github.com/agentskills/agentskills/commit/83021e2be457a9b6679148719c1f6074f0ad975e
[A-README]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/README.md
[A-GOV]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/GOVERNANCE.md
[A-MAINT]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/MAINTAINERS.md
[A-SPEC]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/docs/specification.mdx
[A-GUIDE]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/docs/client-implementation/adding-skills-support.mdx
[A-REF]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/README.md
[A-REF-LIC]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/LICENSE
[A-PY]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/pyproject.toml
[A-INIT]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/__init__.py
[A-CLI]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/cli.py
[A-PARSER]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/parser.py
[A-VALIDATOR]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/validator.py
[A-PROMPT]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/src/skills_ref/prompt.py
[A-TESTS]: https://github.com/agentskills/agentskills/blob/83021e2be457a9b6679148719c1f6074f0ad975e/skills-ref/tests/test_validator.py
[A-RELEASES]: https://api.github.com/repos/agentskills/agentskills/releases?per_page=2
[A-TAGS]: https://api.github.com/repos/agentskills/agentskills/tags?per_page=3
[V-REPO]: https://github.com/vercel-labs/skills
[V-HEAD]: https://github.com/vercel-labs/skills/commit/e781cb4d07433dfe1d19e924ed45cc61738c55ec
[V-LIC]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/LICENSE
[V-PKG]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/package.json
[V-NOTICES]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/ThirdPartyNoticeText.txt
[V-EXPORT]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/index.ts
[V-API]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/docs/api.md
[V-TYPES]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/api/types.ts
[V-RESOLVE]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/api/resolve.ts
[V-INSTALL]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/api/install.ts
[V-COPY]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/installer.ts
[V-GIT]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/git.ts
[V-ARCHIVE]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/archive.ts
[V-DOWNLOAD]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/download-source.ts
[V-DISCOVER]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/skills.ts
[V-LOCK]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/local-lock.ts
[V-FIND]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/find.ts
[V-WELLKNOWN]: https://github.com/vercel-labs/skills/blob/e781cb4d07433dfe1d19e924ed45cc61738c55ec/src/providers/wellknown.ts
[V-R180]: https://github.com/vercel-labs/skills/releases/tag/v1.8.0
[V-R181]: https://github.com/vercel-labs/skills/releases/tag/v1.8.1
[V-NPM]: https://registry.npmjs.org/skills/latest
[O-REPO]: https://github.com/numman-ali/openskills
[O-HEAD]: https://github.com/numman-ali/openskills/commit/57d933a4f0d5c8659bd8b285f50fb9554360f0b3
[O-LIC]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/LICENSE
[O-PKG]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/package.json
[O-README]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/README.md
[O-SECURITY]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/SECURITY.md
[O-CLI]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/cli.ts
[O-INSTALL]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/commands/install.ts
[O-YAML]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/utils/yaml.ts
[O-READ]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/commands/read.ts
[O-AGENTS]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/utils/agents-md.ts
[O-DIRS]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/utils/dirs.ts
[O-SKILLS]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/utils/skills.ts
[O-MARKET]: https://github.com/numman-ali/openskills/blob/57d933a4f0d5c8659bd8b285f50fb9554360f0b3/src/utils/marketplace-skills.ts
[O-RELEASE]: https://github.com/numman-ali/openskills/releases/tag/v1.5.0
[O-COMPARE]: https://api.github.com/repos/numman-ali/openskills/compare/3251f0ad436996c392ba0d5e1bfc7e1700149995...57d933a4f0d5c8659bd8b285f50fb9554360f0b3
[O-NPM]: https://registry.npmjs.org/openskills/latest
[H-REPO]: https://github.com/anthropics/skills
[H-HEAD]: https://github.com/anthropics/skills/commit/2c5958ecac7cee2b583967a2c4981d0f4a75c579
[H-README]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/README.md
[H-MARKET]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/.claude-plugin/marketplace.json
[H-SPEC]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/spec/agent-skills-spec.md
[H-TEMPLATE]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/template/SKILL.md
[H-DOCX]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/skills/docx/SKILL.md
[H-DOCX-LIC]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/skills/docx/LICENSE.txt
[H-FRONT-LIC]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/skills/frontend-design/LICENSE.txt
[H-NOTICES]: https://github.com/anthropics/skills/blob/2c5958ecac7cee2b583967a2c4981d0f4a75c579/THIRD_PARTY_NOTICES.md
[H-RELEASES]: https://api.github.com/repos/anthropics/skills/releases?per_page=2
[H-TAGS]: https://api.github.com/repos/anthropics/skills/tags?per_page=3
