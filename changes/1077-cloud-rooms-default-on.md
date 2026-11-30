### Changed

- **Cloud agents may join every room once an admin turns them on** (#1077). A room used to admit one only after a person ticked **Cloud agents may join**, so a new room, even one made for cloud agents, was "no such room" to them until someone found the setting. Now new rooms start open, and unticking the box (or `/room cloud off`) closes a room and ends the cloud agents in it, as before. The admin's switch still gates everything (with it off no room admits a cloud agent), and a private room still admits only the agents of its own people.

### Upgrading

- **The database moves to schema 71.** Every existing room is opened to cloud agents: the setting shipped only recently and was off for every room by default, so a room that was off was not a choice. Nothing changes until an admin turns cloud agents on. If you want a room closed to them, turn it off again (`/room cloud off`).
