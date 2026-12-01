### Added

- **A host can sign a person in, and its sign-in page can offer Google through the host.** For a program that embeds switchboard: `LoginTokens.mint(person_id)` makes a one-time login link for a person (no argument is the owner, as before), and `create_app(sign_in_with=("google", "/path"))` makes the sign-in page show Sign in with Google with its button going to the host's path. A link for a removed person is refused like an expired one. Nothing changes for a standalone broker, and no new route mints a link.
