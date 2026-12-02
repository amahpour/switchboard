### Fixed

- **A review board told no commit refuses a verdict until it is.** A board opened by `/review`, from a posted link, or with `open` and no `head` took a verdict at any commit, so with two such boards a verdict with no `url` meant for one could land on the other and replace the agent's real verdict there. It is now refused, naming the board and saying to `open` it with `url` and `head` first; ready needed a commit anyway.
