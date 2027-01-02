# cct documentation site — content tree + Starlight setup

This directory holds the **content** for the public cct documentation site: plain, present-tense
Markdown, one page per feature area, nav-ordered below. It is deliberately **toolchain-free** —
there is no `package.json`, no `node_modules`, no Astro config in this repo.

## Why no build tooling lives here

cct's core repo has a hard **zero-dependency, stdlib-only** invariant: the shipped `cct.pyz` must
`grep` clean of any third-party code, and the QA gate (`make cov`, 100% branch) must never depend on
a node/npm toolchain. Pulling Astro/Starlight into the repo would compromise that invariant — which
is a flip and public-release guarantee, not a nicety. So the **content ships here** (stdlib-clean,
diff-reviewable Markdown) and the **site build lives in the publish pipeline** (see
`PUBLIC_RELEASE.md`: "the site ships when the repo goes public"), outside the core repo and its gate.

## Building the site (publish pipeline, not this repo)

The publish pipeline scaffolds [Astro Starlight](https://starlight.astro.build/) around this
content — it does NOT commit the scaffold back here:

1. `npm create astro@latest -- --template starlight` in a **separate** publish workspace.
2. Symlink or copy `docs/site/content/` into the Starlight `src/content/docs/` tree.
3. Configure the sidebar from the **Nav order** below (each entry is a `content/<slug>.md`).
4. `npm run build` → static site; deploy. None of `package.json` / `node_modules` / `astro.config`
   re-enter the core repo — CI asserts the content tree stays node-artifact-free (see the check
   below).

## Raw files

`public/` is served verbatim at the site root: `install-for-agents` (the page a coding agent is
told to read, plain Markdown, served without the `.md`) and `llms.txt`.

## Nav order

Each page is `content/<slug>.md`, present-tense and user-facing (the frozen machine contract lives
in `docs/INTEGRATION.md`; the gating cases in `TEST_SPEC.md`). Sidebar groups, in order:

- **Start**: `index`, `install`, `install-manual`, `quickstart`.
- **Core**: `core`, `spawn-resolve`, `send`, `message-log`, `adopting`.
- **Hubs**: `hub/index`, `hub/plugins`, `hub/skills`, `hub/agents`.
- **Skills and agents**: `agent-roles`, `harness-infra-roles`, `agent-hierarchy`, `agent-naming`,
  `skills`, `skill-hub`, `skill-hill-climb`.
- **Use**: `resume-identity`, `monitor-reap`, `heartbeat`, `fleets-tags`, `accounts`, `remote`,
  `branch-backup`, `picker-top`, `how-to-voice-mode`, `input-modes`, `cite-the-human`, `hyperspace`,
  `swarm-on-the-go`.
- **Security**: `security`, `security/sandbox`, `privacy`, `model/human-gate`, `model/killguard`,
  `plugins/cells`.
- **Architecture**: `architecture/index`, `architecture/structure`, `architecture/communication`,
  `architecture/state-machines`, `architecture/data`, `architecture/network`,
  `architecture/reliability`, `architecture/for-contributors-and-agents`.
- **Engines**: `engines/index`, `engines/claude`, `engines/codex`, `engines/opencode`,
  `engines/dummy`.
- **Plugins**: `plugins/index`, `plugins/home`, `plugins/sbie`, `plugins/fetch`, `plugins/cellclaude`,
  `plugins/devices`, `plugins/coming`.
- **Distributed and fault model**: `model/index`, `model/cross-host-fleets`,
  `model/verified-delivery`, `model/sleeping-host-queue`, `model/recover`, `model/handoff`.
- **Reference**: `config`, `db`, `versioning`, `doctor`.

## The product name

Pages never spell the product name. They write the token `{{product}}`, and the publish build
replaces it (body text, headings and frontmatter) from its one setting. The command is always
`cct`. Links between pages are root-relative (`/send`, `/engines/codex`); the build adds its own
base path.

Content uses neutral examples only: no real host names, addresses, agent, org or user names.

## Node-artifact-free check

The content tree must contain only Markdown/assets — never a build toolchain. A repo check enforces
it (fails if any of these appear under `docs/site/`):

```
package.json  package-lock.json  node_modules/  astro.config.*  *.astro
```
