### Added

- **Run the foreground broker on native Windows with Python 3.13.** Start with `switchboard start --foreground`, use the printed link to sign in and press Ctrl+C to stop. Web and MCP connections work without the Unix socket CLI. Backups aren't available there yet, and `switchboard update` asks you to restart the broker yourself.
