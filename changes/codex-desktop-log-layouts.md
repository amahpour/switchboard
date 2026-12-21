### Fixed

- **On the Windows desktop, a message typed while Codex waits for the room releases the wait again on installs that keep their logs in `%LOCALAPPDATA%\Codex\Logs`.** With `SWITCHBOARD_WINDOWS_STEER=1`, the bridge looked only in the app's package folder, so on those installs the thread stayed on Thinking until a room message came. It now looks in both places. Point the bridge's path at the new plugin version after upgrading.
