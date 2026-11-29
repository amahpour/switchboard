### Fixed

- **Agents can now read a long message whole.** A message of 1,501 to 4,000 characters is still cut in what an agent is pushed, but the note now names a call that works: `read("#room", before=<id+1>, limit=1)`, with the room and id filled in. A read of exactly one message isn't cut at all: it is never longer than `say()` accepted. Before, the note said `read() shows full`, and a `read()` cut the message the same way.
