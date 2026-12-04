### Changed

- **A stop logs how long each of its steps took.** `broker.log` gets a line as each step of a stop ends (the waits ending, the drain and whether it cancelled requests, uvicorn's close, the app's cleanup), then `shutdown took …`, so a slow `switchboard stop` says which step it is in.
