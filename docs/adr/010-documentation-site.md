# 010. A documentation site with Starlight on GitHub Pages

- **Status:** Proposed
- **Date:** 2026-12-23
- **See also:** the knowledge-base backend's [ADR 025](https://github.com/adayanecoutinho/personal-brain/blob/main/docs/adr/025-documentation-site.md), which compares the options and is not repeated here

## Context

The README is the product page, the configuration reference and the manual at the same time. A reader who wants to know what the gateway is and whether it works has to read all of it.

The knowledge-base backend had the same problem and solved it with a static site built from its own Markdown files. The two projects are read together, because one sits behind the other.

Two things are different here:

- **`docs/deploy.md` is a server runbook.** It is public in the repository, but it is for operating the gateway, not for presenting it.
- **The test numbers come from CI logs.** The knowledge-base backend checks its numbers against a results file in the repository. This repository has no such file.

## Decision

- **Follow ADR 025 of the knowledge-base backend:** Starlight, built from `site/`, published by GitHub Pages, with the Markdown files in this repository as the only copy of the text.
- **The published pages are an explicit list:** Overview (`docs/overview.md`), Demo (`docs/demo.md`), Architecture (`ARCHITECTURE.md`), Key decisions (`docs/decisions.md`) and Quality (`docs/quality.md`).
- **`docs/deploy.md` is not on the list,** so it is not published. A link to it, such as the one in `ARCHITECTURE.md`, opens the file on GitHub. The ADRs stay on GitHub too, linked from the pages.
- **Every number names its source,** a CI run and its commit or a file. A number that appears in two pages must be the same in both.

## Alternatives considered

The options for the tool and the hosting are in ADR 025. Two are specific to this project:

- **One site for both projects.** A single place to read, but a change here would need a pull request in the other repository, and each text would live away from its code.
- **Serve the pages from the gateway.** No second host, but the gateway is the public door to private data. It should answer only MCP, login and health requests.

## Consequences

- The repository gains a Node toolchain, used only by `site/`. The gateway image does not change.
- The site code is copied from the knowledge-base backend, so a fix in one has to be repeated in the other.
- A check can keep the numbers in the Overview and Quality pages equal, but it cannot prove them against a file. They have to be updated by hand from a CI run.
- Publishing needs GitHub Pages turned on once by the owner.
- **Reversibility: cheap.** The pages stay readable on GitHub. Leaving the site means deleting `site/` and its workflow.
