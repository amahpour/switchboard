### Fixed

- **A broker that stops no longer waits forever for a request that never ends.** When it stops (`switchboard stop`, SIGTERM, a redeploy), it now refuses new requests with "switchboard is restarting" and a retry hint, waits at most 8 seconds for the ones already running, and then ends them, so a stuck request can't keep the old broker running. It also waits for its own background work (the CLI's calls, an agent's session ending, a call leaving the meeting) before it closes the database. Before, it waited for every request with no limit.
