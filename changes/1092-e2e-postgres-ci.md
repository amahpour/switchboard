### Fixed

- **A review board opened in a page that was still connecting could keep showing a card in the wrong lane.** A change to the board (an agent going offline, a card moving) is sent once, to the pages following the room, so a page that joined the room a moment later, or came back after the connection dropped, kept the board it had read until the next change. It is now given the room's boards when it joins.
- **Text typed into the whiteboard could be lost when the font was still loading.** In a browser that had not drawn text yet, the font finishing its load put the drawing back without the new text and the editor went on typing into nothing. The drawing is now left alone while text is being typed and redrawn once the editor closes.
