### Fixed

- **A webhook you save right after opening Settings is no longer forgotten by the page.** On a slow broker, the page's read of your account could land while the save was out, so the second alert's address stayed greyed out and "No webhook yet." showed, though the webhook was saved. Reload fixed it; now it doesn't need to.
- **What you type in Links, Files, Connector sign-in and Agents that are not connected is no longer overwritten by the form's first read.** On a slow broker the stored value could arrive after you started typing, empty the form or put the old number back, and leave Save disabled.
