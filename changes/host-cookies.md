### Added

- **`[web] host_cookies = true` makes switchboard's cookies `__Host-` cookies on an https server.** The session, device and sign-in ceremony cookies are then named `__Host-<name>` (`Secure`, `Path=/`, no `Domain`), so a sibling host under the same parent domain can't set a cookie over them. It is off by default, does nothing on a desktop server, and signs everyone out once when you turn it on or off. See [Several switchboards under one parent domain](https://amahpour.github.io/switchboard/DEPLOY/).
