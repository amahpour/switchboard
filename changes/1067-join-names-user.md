### Fixed

- **An agent's join names the same user `who` does.** On a broker with people, an agent that joined a room whose only person was its own user was told "Your user is" followed by the broker's configured name (the login name, or `me`), then saw the right person in `who`. The join now names the room's one person. A room closed by someone is described as closed by "your user" on a broker with people, since the configured name may be a different person. A desktop's text is unchanged.
