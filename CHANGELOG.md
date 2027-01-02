# Changelog

## v1.0.1 (unreleased)

- A model that only some users may use is called `restricted`: the setting in `[[models]]`, and the field in `/api/catalog` and
  `/api/status`. Rename it in the config before the start; rig-gateway v1.1.1 and the AI UI v1.1.0 go by this field.
- With a setting in the config that it does not know, rig-switch does not start and says which one. If one appears while it runs, it
  is a warning, and the model that has it counts as restricted.
- `--mock` is a machine named "main-rig", not this computer's own name, and its models have neutral labels.

## v1.0.0

First public release.

- A page and an API that show what runs on each graphics card and switch between the models on it.
- Models, cards and addresses come from one TOML file; `examples/two-cards.toml` is a start.
- A chat in progress is never cut without asking, and a switch is held for a while after the last.
- `--mock` for a look at a made-up machine, `--dry-run` for what a real one would do.
