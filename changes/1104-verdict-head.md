### Fixed

- **A review verdict must name a commit of its own board.** A verdict whose `head` the board was never told is refused, with the board's url and head in the message. Before, a verdict with no `url` could land on another pull request's board and replace the reviewer's real verdict there, while the call said ok.
