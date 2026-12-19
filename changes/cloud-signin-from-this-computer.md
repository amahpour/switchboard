### Added

- **A sign-in from this computer can connect as a cloud agent.** An app with no switchboard plugin, such as Grok Bot, signs in at an address on this computer, got a coding agent's token and then failed every call with "this call has no matching session hook". The sign-in page now shows an unticked box, **Connect as a cloud agent**, while cloud agents are on; tick it and the app gets a cloud agent's token, which reads and posts when it calls. Left unticked, a sign-in is what it was, so Codex and Claude Code are unchanged (#1173).
