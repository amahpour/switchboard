### Upgrading

- **Codex asks you to approve switchboard's hooks once more,** because its plugin changed. Approve them and restart Codex: until then nothing wakes its sessions.

### Fixed

- **With the two-servers bridge, a Codex thread that is in no room finishes its turn.** The bridge took "you are in no room here" for a quiet room, so a thread that had left its last room, or never joined one, kept showing Thinking for up to a day and asked the server again without a pause. Its turn now ends, normally at once, and so does one whose rooms are all paused. While one of the servers can't be reached it takes longer: about 10 seconds, or more than a minute if that server takes the connection and never answers. A thread in a room is still woken as before, also after its server restarts.
