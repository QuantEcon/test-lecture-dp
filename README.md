# test-lecture-dp — disposable test double

> **This is not a real lecture repository.** It is a temporary, disposable
> **test double** of [QuantEcon/lecture-dp](https://github.com/QuantEcon/lecture-dp):
> the one lecture repository the [QuantEcon/lectures](https://github.com/QuantEcon/lectures)
> monorepo may write to before its cutover, so that no live one is touched.

The authoritative *Dynamic Programming* lectures live in
[QuantEcon/lecture-dp](https://github.com/QuantEcon/lecture-dp) and are published from there.
This repository's own GitHub Pages site serves the monorepo's builds of dp
while the publishing rehearsal runs (below). Those pages keep the live site's
addresses in their canonical links, so they point readers and search engines
there.

## What this repo is for

The `QuantEcon/lectures` monorepo keeps every live lecture repository strictly
**read-only** until its cutover. But proving its tooling works requires
*writing* to a lecture repository. This repository exists so those writes have
somewhere safe to happen.

- Seeded **tree-only** (no history) from `QuantEcon/lecture-dp@0a12f79c`:
  `lectures/` and `environment.yml`, nothing else.
- **First, a sync source.** The `dp-test` entry in the monorepo's
  `sync/manifest.yml` read this repository in `lecture-dp`'s place, and edits
  made here were deliberate test fixtures for the drift-check, not content
  improvements. That entry was removed on 2026-11-03 (QuantEcon/lectures#33,
  step 1 of QuantEcon/project-monorepo#24): the monorepo reads the real
  `lecture-dp`, and nothing here feeds its pool.
- **Now, the rehearsal target.** The publishing rehearsal
  (QuantEcon/project-monorepo#27) releases, deploys and rolls back the
  monorepo's builds here: it is the only place the monorepo may freely push
  built HTML before a cutover. QuantEcon/lectures' `publish.yml` makes each
  `publish-*` release here with the quantecon-lectures App's token, and
  `.github/workflows/deploy-release.yml`, QuantEcon/actions' template, deploys
  it to this repository's Pages site and reads it back; a dispatch with an
  earlier tag rolls the site back. Each deploy also mirrors the release's
  notebooks into the scratch companion
  [QuantEcon/test-lecture-dp.notebooks](https://github.com/QuantEcon/test-lecture-dp.notebooks),
  which is retired with this repository.

## Lifecycle

Created 2026-07-09 for the monorepo's M2 development phase, as
`lecture-dp.monorepo`; renamed `test-lecture-dp` on 2026-11-20 under QEP-3
(#2). Its role as a sync
source ended on 2026-11-03, when the monorepo switched to the real
`lecture-dp`. The repository stays as the rehearsal target, and is retired by
the cutover of `dp` (QuantEcon/project-monorepo#85), not before.

<!-- auto-close live test 2, 14 Dec 2026 -->
