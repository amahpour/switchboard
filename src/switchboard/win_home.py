"""Native Windows broker home (DESIGN.md §2). Python 3.13+."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

from switchboard.paths import UnsafePathError

if sys.platform == "win32":
    import msvcrt

    import win32api
    import win32con
    import win32file
    import win32security as sec

    def check_private(path: Path) -> None:
        """Accept Python 3.13 mkdir(0700)'s private ACL. Never repair a shared directory."""
        if path.lstat().st_file_attributes & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError(f"{path} is a reparse point")
        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        sd = sec.GetFileSecurity(str(path), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        acl = sd.GetSecurityDescriptorDacl()
        # Elevated accounts can create directories owned by BUILTIN\Administrators.
        # Accept that SID only when it is this process token's default owner.
        owner = sd.GetSecurityDescriptorOwner()
        admin_owner = sec.ConvertSidToStringSid(owner) == "S-1-5-32-544" and owner == sec.GetTokenInformation(
            token, sec.TokenOwner
        )
        if (owner != user and not admin_owner) or acl is None:
            raise UnsafePathError(f"{path} needs a private directory owned by this user")
        # Local System, Administrators, Owner Rights and the signed-in user.
        allowed = {"S-1-5-18", "S-1-5-32-544", "S-1-3-4", sec.ConvertSidToStringSid(user)}
        for i in range(acl.GetAceCount()):
            ace = acl.GetAce(i)
            if ace[0][0] != sec.ACCESS_ALLOWED_ACE_TYPE or sec.ConvertSidToStringSid(ace[-1]) not in allowed:
                raise UnsafePathError(f"{path} has a shared or unsupported ACL")

    def lock(path: Path) -> int:
        """Lock byte zero until close, opening the link itself to avoid following reparse points."""
        handle = win32file.CreateFile(
            str(path),
            win32con.GENERIC_READ | win32con.GENERIC_WRITE,
            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None,
            win32con.OPEN_ALWAYS,
            0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
            None,
        )
        if win32file.GetFileInformationByHandle(handle)[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            handle.Close()
            raise UnsafePathError(f"{path} is a reparse point")
        fd = msvcrt.open_osfhandle(handle.Detach(), os.O_RDWR | os.O_BINARY)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                raise BlockingIOError from exc
            raise
        return fd
