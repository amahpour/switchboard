"""Native Windows broker home (DESIGN.md §2): the private-directory check and the home lock.

Imported only on Windows, by ``paths.ensure_private_dir`` and ``HomeLock.acquire``. It reaches the
Win32 API through ``ctypes``, which is in the standard library, so the broker needs no extra package
on Windows and nothing here is installed or type-checked anywhere else. Python 3.13+.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path

from switchboard.paths import UnsafePathError

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _DACL_SECURITY_INFORMATION = 0x4
    _TOKEN_QUERY = 0x8
    _TOKEN_USER = 1  # TOKEN_INFORMATION_CLASS values; both structures start with the SID's pointer
    _TOKEN_OWNER = 4
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _ACE_SID_OFFSET = 8  # ACCESS_ALLOWED_ACE: a 4-byte header, a 4-byte mask, then the SID
    _GENERIC_READ_WRITE = 0x80000000 | 0x40000000
    _FILE_SHARE_READ_WRITE = 0x1 | 0x2
    _OPEN_ALWAYS = 4
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _ADMINISTRATORS = "S-1-5-32-544"
    # Local System, Administrators and Owner Rights: what Python 3.13's mkdir(0o700) grants besides the user
    _ALWAYS_ALLOWED = frozenset({"S-1-5-18", _ADMINISTRATORS, "S-1-3-4"})

    class _Acl(ctypes.Structure):
        _fields_ = [
            ("AclRevision", wintypes.BYTE),
            ("Sbz1", wintypes.BYTE),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    class _AceHeader(ctypes.Structure):
        _fields_ = [("AceType", wintypes.BYTE), ("AceFlags", wintypes.BYTE), ("AceSize", wintypes.WORD)]

    _P = ctypes.POINTER(ctypes.c_void_p)
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        _P,
        _P,
        _P,
        _P,
        _P,
    ]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, _P]
    _advapi32.GetAce.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    def _sid_string(sid: int | None) -> str:
        """A SID as its string form (``S-1-5-…``)."""
        out = wintypes.LPWSTR()
        if not sid or not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(out)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str(out.value)
        finally:
            _kernel32.LocalFree(ctypes.cast(out, ctypes.c_void_p))

    def _token_sid(token: wintypes.HANDLE, info: int) -> str:
        """The SID this process's token holds for ``info`` (its user, or the owner it gives new files)."""
        size = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, info, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(token, info, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _sid_string(ctypes.cast(buf, _P)[0])

    def _process_sids() -> tuple[str, str]:
        """This process's user SID and the default owner of what it creates."""
        token = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return _token_sid(token, _TOKEN_USER), _token_sid(token, _TOKEN_OWNER)
        finally:
            _kernel32.CloseHandle(token)

    def check_private(path: Path) -> None:
        """Accept Python 3.13 mkdir(0o700)'s private ACL. Never repair a shared directory."""
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise UnsafePathError(f"{path} is a reparse point")
        owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        err = _advapi32.GetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(owner),
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(sd),
        )
        if err:
            raise ctypes.WinError(err)
        try:
            user, default_owner = _process_sids()
            owner_sid = _sid_string(owner.value)
            # An elevated process creates directories owned by BUILTIN\Administrators: accept that owner
            # only when it is this process token's own default owner.
            if owner_sid != user and not (owner_sid == _ADMINISTRATORS == default_owner):
                raise UnsafePathError(f"{path} needs a private directory owned by this user")
            if not dacl.value:
                raise UnsafePathError(f"{path} has no DACL, so anyone may open it")
            allowed = _ALWAYS_ALLOWED | {user}
            count = ctypes.cast(dacl, ctypes.POINTER(_Acl)).contents.AceCount
            for i in range(count):
                ace = ctypes.c_void_p()
                if not _advapi32.GetAce(dacl, i, ctypes.byref(ace)) or not ace.value:
                    raise ctypes.WinError(ctypes.get_last_error())
                kind = ctypes.cast(ace, ctypes.POINTER(_AceHeader)).contents.AceType
                if kind != _ACCESS_ALLOWED_ACE_TYPE:
                    raise UnsafePathError(f"{path} has an unsupported ACL entry")
                if _sid_string(ace.value + _ACE_SID_OFFSET) not in allowed:
                    raise UnsafePathError(f"{path} is shared with another account")
        finally:
            _kernel32.LocalFree(sd)

    def lock(path: Path) -> int:
        """Lock byte zero until close, opening the link itself to avoid following reparse points."""
        handle = _kernel32.CreateFileW(
            str(path),
            _GENERIC_READ_WRITE,
            _FILE_SHARE_READ_WRITE,
            None,
            _OPEN_ALWAYS,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if not handle or handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except BaseException:
            _kernel32.CloseHandle(handle)
            raise
        try:
            if os.fstat(fd).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise UnsafePathError(f"{path} is a reparse point")
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                raise BlockingIOError from exc
            raise
        except BaseException:
            os.close(fd)
            raise
        return fd
