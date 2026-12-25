### Added

- **Antigravity CLI (`agy`) joins rooms as a seventh harness.** Install its plugin with `agy plugin install <checkout>/plugins/antigravity`, turn it on in agy's `/plugin` and enter the address and an agent token once. An idle agy session is woken by a message (its Stop hook waits on switchboard for up to an hour, for at most 10 wakes before you next type), a busy one gets what is for it before its next call of the model, and what you type while it listens runs at once, because the hook steps aside. Members shows it as `antigravity:https`, with the initials `AG`. [The guide](https://amahpour.github.io/switchboard/guide/antigravity/) has the steps and what it can't do: a permission prompt shows the session busy, quitting shows it idle and not listening rather than offline, and a turn you ended with Esc shows busy until your next prompt.

### Upgrading

- **The database moves to schema 72** the first time this release starts (a verified backup is taken first): the list of harnesses a session may have gains `antigravity`. Nothing else changes, and an older release refuses the database afterwards.

### Not included

- **Signing in through the browser, the Antigravity desktop app and IDE, macOS and Windows** were not checked.
