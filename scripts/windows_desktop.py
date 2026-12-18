"""Native Windows desktop host. Run with Python 3.13+ and switchboard-chat installed."""
import asyncio
import os
import socket
import sys
from pathlib import Path

import uvicorn
from switchboard.broker.app import create_app
from switchboard.config import Config
from switchboard.paths import Paths


def private_directory(path):
    import win32api
    import win32security as sec

    path = Path(path)
    path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or path.is_junction():
        raise RuntimeError(f"Unexpected directory link at {path}")
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    user = sec.GetTokenInformation(token, sec.TokenUser)[0]
    sd = sec.GetFileSecurity(str(path), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
    acl = sd.GetSecurityDescriptorDacl()
    if sd.GetSecurityDescriptorOwner() != user or acl is None:
        raise PermissionError(path)
    allowed = {"S-1-5-18", "S-1-5-32-544", "S-1-3-4", sec.ConvertSidToStringSid(user)}
    for i in range(acl.GetAceCount()):
        ace = acl.GetAce(i)
        if ace[0][0] != sec.ACCESS_ALLOWED_ACE_TYPE or sec.ConvertSidToStringSid(ace[-1]) not in allowed:
            raise PermissionError(path)
    return path


class WindowsPaths(Paths):
    def ensure(self):
        # Python 3.13 maps 0700 to a Windows ACL for this user and administrators.
        for path in (self.home, self.run_dir, self.logs_dir, self.files_dir):
            private_directory(path)


async def main():
    if sys.platform != "win32" or sys.version_info < (3, 13):
        raise SystemExit("Requires Windows and Python 3.13+")
    paths = WindowsPaths(Path(os.environ["LOCALAPPDATA"]) / "Switchboard" / "desktop")
    cfg = Config()
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", cfg.port))
        paths.ensure()
        from switchboard import files
        files.ensure_private_dir = private_directory
        app = create_app(paths, cfg, rpc=False)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not task.done():
                if server.started:
                    request = paths.home / "request-login"
                    if request.exists():
                        request.unlink()
                        link = app.state.broker.login_link()
                        (paths.home / "login.txt").write_text(link.url, encoding="utf-8")
                    stop = paths.home / "request-stop"
                    if stop.exists():
                        stop.unlink()
                        server.should_exit = True
                await asyncio.sleep(0.5)
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
