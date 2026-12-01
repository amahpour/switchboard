### Changed

- **A cloud agent's approval warning says who decides.** The "?" in Members and the Inspector still treats its approval mode as unknown, like approvals off, but now says why: an agent with a routine wake runs in auto mode, where a classifier, not a person, approves each action; any other cloud agent's own settings decide (Claude's connector settings, or its Claude Code session's mode), and switchboard can't see them. Only the text changed.
