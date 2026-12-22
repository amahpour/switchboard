### Fixed

- **A room listener no longer stops on a gateway's 520 to 524 and asks you to sign in again.** On a hosted switchboard behind Cloudflare (Render's edge), a long wait is cut about once an hour with a 520. Claude Code's, Cursor's, Grok Build's and OpenCode V2's listeners now retry 520 to 524 like 502 to 504, with the same backoff, and wait again at once when a proxy cut a long wait (#1216).
