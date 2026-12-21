### Added

- **The Codex two-servers bridge has a stable path** (#1206). Run `bin/two-servers-launcher --install` once (on Windows, `bin\windows\two-servers-launcher.ps1 --install`) and set `command` in `config.toml` to the `codex-two-servers` it prints, with `args = []`: each start runs the newest checked version's bridge, so a plugin update no longer means editing the path. A versioned path still works, for a rollback. See the guide "Two servers in one Codex thread".
