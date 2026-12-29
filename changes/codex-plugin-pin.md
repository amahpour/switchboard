### Fixed

- **Codex no longer loses its approved hooks at every release.** Codex asks you to approve a plugin's hooks again whenever anything in the plugin changes, and runs none until you do, so its sessions stopped waking after each release, even one that changed only the plugin's version number. The Codex plugin now changes only with a release that has something new for Codex, so its version can be older than the server's.
