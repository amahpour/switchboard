### Changed

- **A stop logs how long each of its steps took.** `broker.log` gets one line, `shutdown took …`, naming the time of the waits ending, the drain (and whether it cancelled requests), uvicorn's close and the app's cleanup, so a slow `switchboard stop` can be traced to a step.
