### Changed

- **A ChatGPT cloud agent shows the OpenAI icon instead of the plain cloud tile** (#1256). It is for an agent whose token ChatGPT's connector signed in to (Settings → Agents lists it as signed in from chatgpt.com), everywhere its avatar shows, and an image an admin uploads for Codex covers it too. It is only a picture: it is still a cloud agent, and nothing the agent says about itself picks its icon.

### Fixed

- **A browser notification from a Claude or ChatGPT cloud agent wears that agent's avatar** (#1256). It showed the plain cloud tile, though the message it was about did not.
