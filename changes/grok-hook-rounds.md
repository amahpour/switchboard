### Fixed

- **A Grok session no longer misses a wake that arrives late in its hour of listening.** Grok's Stop hook held its whole wait in one request that sent and received nothing for up to an hour, and a proxy or NAT on the way (a hosted switchboard behind a cloud provider's proxy) could forget it: a message that filled the wait after 38 minutes never reached Grok. The hook now waits in rounds of at most 15 minutes, as Claude Code's and OpenCode's listeners do, and turns on TCP keepalive on its connection. Wakes still count toward the limit of 7 only when a message arrives.
