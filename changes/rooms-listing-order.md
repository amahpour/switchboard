### Fixed

- **A room you just made stays open on a slow server.** The page could get the server's list of rooms out of order: a list asked for before the room existed, arriving after it had opened. The page then dropped the new room and went back to Home until the next update. It now keeps only the newest list.
