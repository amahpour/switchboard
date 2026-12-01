### Added

- **A host that serves workspaces can cap their people.** `create_app(..., people_cap=<callable>)` is asked each time someone would be added and answers the most people the workspace may have (the owner counts), or `None` for no limit. At the cap, Add someone says "This workspace can have at most N people." and adds nobody; removing someone makes room. A cap that fails or answers something else refuses the add. With no cap set, nothing changes.
