### Changed

- **A cloud token may now be 20 named agents, up from 5.** One Claude connector sign-in is one cloud token, and every chat, project or routine that joins under a new name used one of the five, so the cap filled up and a join was refused with "this cloud agent's token is 5 agents already". The cap is now 20, the same as the limit on tokens per person. A name still frees up when its agent has left every room (#1193).
