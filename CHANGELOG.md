# Changelog

One `## vX.Y.Z - YYYY-MM-DD` section per release, read by `layer_sync.py status`/`upgrade` from
the tag itself — see `.opencode/skills/distribution/SKILL.md`. `## Unreleased` holds what has not
been tagged yet; rename it and start a fresh one when cutting a release.

## Unreleased

## v0.1.0 - 2026-12-03

- Track an installed project's upstream version in `.opencode/layer.json`; `layer_sync.py` pulls
  in a new release with a three-way merge that respects local edits, and sends a local fix
  upstream as an issue with its diff (`propose-upstream`).
- `sdd.py check` now holds a change to a size budget (200 production lines per green commit,
  500 — a note past 250 — across the change, 10 scenarios, 3 `[test]` tasks per `[code]` task),
  runs Ruff's bugbear/complexity/simplification rules on the production code the change
  touches, and accepts an approved `## Size exception` in `design.md` for the three size
  limits. `sdd.py init` now refreshes an outdated layer-rules block in `openspec/config.yaml`
  instead of only ever adding it once. New checkpoint C9.
