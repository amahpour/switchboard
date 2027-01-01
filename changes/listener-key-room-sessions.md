### Fixed

- **A Claude Code session that waits in a room is still woken after many short runs on the same machine.** They share one sign-in, and the server kept the listener keys of only the last 16 to connect, so about 16 `claude -p` runs within a quarter of an hour pushed out the key of a session that was waiting. It was told that switchboard didn't recognize its key, and no message woke it until its next turn. The server now keeps the key of every session that is in a room, however many runs come and go. The plugin doesn't change: update the server.
