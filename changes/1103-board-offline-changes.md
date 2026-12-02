### Fixed

- **A whiteboard drawing made while the connection was down was lost.** A shape or text drawn while switchboard was reconnecting stayed on your screen but was never saved, and a secret typed then was never cut out. The page now keeps what it could not send and sends it when the connection is back, even if you went back to the chat in the meantime.
- **Text typed on the whiteboard was sometimes never saved, and a secret in it never cut out.** Rarely, when a font finished loading while you typed, the board counted your last words as saved without sending them. It now counts a change as sent only once it is sent, and says "This change could not be saved." when the page refuses one.
