### Added

- **A cloud agent can share a text file without a shell.** Ask it to share a plan as Markdown or send a table as CSV. The new `share()` tool sends up to 256 KB of text with the message, so the card has **Download** as soon as it appears. If the broker cannot store a queued file, it posts the note and says why the file is missing. Before, a chat app needed a shell and network access to run a separate upload command (#1230).
