# switchboard's headersHelper for Claude Code on Windows (docs/DESIGN.md section 49.11, #499): the PowerShell
# twin of bin/headers, which bin/headers.cmd starts (Claude Code runs a headersHelper with cmd.exe on Windows,
# whatever shell its hooks use). Claude Code runs it each time it connects the plugin's MCP server and sends what
# it prints as headers of that connection. It makes a listener key for this Claude Code and prints only the
# key's sha256, as X-Switchboard-Listener. The key goes to a file in the plugin's data folder
# (listener-key-<Claude Code's pid>) that only the user can read: its access list is the user alone, with no
# inherited rule, set while the file is still empty. listen.ps1 and session.ps1 read it there, and present it
# in place of a token when the agent signed in through the browser (Claude Code keeps that token to itself).
# The server records the hash when a request carries it together with the sign-in's token, so only the
# signed-in connection can make the key count; the key itself never leaves this machine except in those
# scripts' requests to the server, and it opens nothing but their two routes.
# Whatever goes wrong, it prints {} and exits 0: the connection then has no key and the scripts do nothing,
# exactly as before. The plugin's second and third switchboard entries pass a second argument, 2 or 3 (section 49.18, #1082,
# #1121): their keys go to listener-key2-<pid> and listener-key3-<pid>, so the entries' keys never meet.
# Beside each key, listen.ps1 keeps the last key the server accepted for that session (listener-keyok-<pid>,
# listener-keyok2-<pid>, ...), for when a reconnect makes a key the server never learns (section 49.11); this script
# never writes one, and removes a gone Claude Code's with its key.
# Which switchboard a key is for goes beside it too (listener-server-<pid>, listener-server2-<pid>, ...): Claude Code
# names the address it is connecting to (CLAUDE_CODE_MCP_SERVER_URL), and meeting-host.ps1, which is told an address
# on its command line, sends a key to no other (section 54).
# The data folder is its first argument (Claude Code fills it in on the command line; the
# helper's environment has none of the plugin's settings).
# Claude Code's pid is found from this script's ancestors, since the helper's own CLAUDE_PID is whoever
# started Claude Code's: the first one that is not a shell (seen: claude.exe, then cmd.exe, then this script),
# which is the CLAUDE_PID the hooks get.
# It runs under Windows PowerShell 5.1, which ships with Windows, and under PowerShell 7; elsewhere (the tests
# run it under pwsh on Linux and macOS) the file mode stands in for the access list. Keep this file ASCII: 5.1
# reads a file without a byte-order mark as ANSI.
$ErrorActionPreference = 'Stop'
# Windows PowerShell started from a PowerShell 7 terminal inherits PowerShell 7's module path, and Get-Acl then fails to load:
# the ownership checks would fail closed. Use its own modules, before the first cmdlet (#1217).
if ($PSVersionTable.PSEdition -eq 'Desktop') { $env:PSModulePath = Join-Path $PSHOME 'Modules' }
$tmp = ''
$windows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
function Show([string]$text) {
    $bytes = [Text.Encoding]::ASCII.GetBytes($text + "`n")
    $stdout = [Console]::OpenStandardOutput()
    $stdout.Write($bytes, 0, $bytes.Length)
    $stdout.Flush()
}
# This plugin's own version, from its manifest, goes out as X-Switchboard-Plugin-Version (docs/DESIGN.md section
# 49.13), even when no listener key can be made. Digits and dots only: anything else sends no header.
$lead = ''
try {
    $manifest = [IO.File]::ReadAllText([IO.Path]::Combine($PSScriptRoot, '..', '..', '.claude-plugin', 'plugin.json'))
    $found = [regex]::Match($manifest, '"version"\s*:\s*"([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})"')
    if ($found.Success) { $lead = '"X-Switchboard-Plugin-Version": "' + $found.Groups[1].Value + '", ' }
} catch { $lead = '' }
function None { if ($tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }; Show ('{' + $lead.TrimEnd(',', ' ') + '}'); exit 0 }
trap { None }

function ParentOf([int]$id) { # the pid of the process that started this one, or 0
    if ($windows) {
        if (-not ('SwitchboardParent' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class SwitchboardParent {
    [StructLayout(LayoutKind.Sequential)]
    struct Basic { public IntPtr Exit; public IntPtr Peb; public IntPtr Affinity; public IntPtr Priority; public IntPtr Id; public IntPtr Parent; }
    [DllImport("kernel32.dll")] static extern IntPtr OpenProcess(uint access, bool inherit, int pid);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("ntdll.dll")] static extern int NtQueryInformationProcess(IntPtr handle, int info, ref Basic basic, int size, out int returned);
    public static int Of(int pid) {
        IntPtr handle = OpenProcess(0x1000, false, pid); // PROCESS_QUERY_LIMITED_INFORMATION
        if (handle == IntPtr.Zero) return 0;
        try {
            Basic basic = new Basic();
            int returned;
            return NtQueryInformationProcess(handle, 0, ref basic, Marshal.SizeOf(basic), out returned) == 0 ? basic.Parent.ToInt32() : 0;
        } finally { CloseHandle(handle); }
    }
}
'@
        }
        return [SwitchboardParent]::Of($id)
    }
    $got = & ps -o ppid= -p $id 2>$null
    if ($LASTEXITCODE -eq 0 -and "$got".Trim() -cmatch '^[0-9]{1,9}\z') { return [int]"$got".Trim() }
    0
}
function Started($process) { try { $process.StartTime } catch { $null } }
function ClaudePid { # the first ancestor that is not a shell, or 0
    $shells = 'cmd', 'powershell', 'pwsh', 'bash', 'sh', 'dash', 'zsh', 'conhost'
    $child = [Diagnostics.Process]::GetCurrentProcess()
    for ($hops = 0; $hops -lt 8; $hops++) {
        $parent = ParentOf $child.Id
        if ($parent -le 1) { return 0 }
        $found = [Diagnostics.Process]::GetProcessById($parent) # gone: the pid is not the parent's any more
        $born = Started $found
        $mine = Started $child
        if ($born -and $mine -and $born -gt $mine) { return 0 } # a pid that was reused since: not our parent
        if ($shells -notcontains $found.ProcessName.ToLowerInvariant()) { return $parent }
        $child = $found
    }
    0
}
function Alive([int]$id) { try { -not [Diagnostics.Process]::GetProcessById($id).HasExited } catch { $false } }
function MakePrivate([string]$path) { # readable by the user only: 0600, or on Windows an access list of the user alone
    if (-not $windows) {
        & chmod 600 $path
        if ($LASTEXITCODE -ne 0) { throw 'chmod failed' }
        return
    }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $rules = New-Object Security.AccessControl.FileSecurity
    $rules.SetAccessRuleProtection($true, $false) # no rule is inherited from the folder
    $full = [Security.AccessControl.FileSystemRights]::FullControl
    $allow = [Security.AccessControl.AccessControlType]::Allow
    $rules.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $me, $full, $allow))
    Set-Acl -LiteralPath $path -AclObject $rules
    # check what is there now, not what was asked for: the user alone, nothing inherited
    $now = Get-Acl -LiteralPath $path
    if (-not $now.AreAccessRulesProtected) { throw 'inherited rules' }
    foreach ($rule in $now.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.IdentityReference.Value -cne $me.Value) { throw 'another account has access' }
    }
}

$slot = ''
if ($args.Count -gt 1 -and $args[1] -cin '2', '3') { $slot = $args[1] }
$prefix = "listener-key$slot-"
$okPrefix = "listener-keyok$slot-"
$atPrefix = "listener-server$slot-"
$dir = $args[0]
if (-not $dir) { $dir = $env:CLAUDE_PLUGIN_DATA }
$home_dir = [Environment]::GetFolderPath('UserProfile')
if (-not $dir -and $home_dir) { $dir = Join-Path (Join-Path $home_dir '.cache') 'switchboard' }
if (-not $dir) { None }
$dir = "$dir".Trim('"')
# a full path only: a relative one would land wherever Claude Code happens to be
if ($windows) { if ($dir -cnotmatch '^([A-Za-z]:[\\/]|[\\/]{2})') { None } } elseif (-not $dir.StartsWith('/')) { None }
$claude = ClaudePid
if ($claude -le 1) { None }
$bytes = New-Object byte[] 32
$random = [Security.Cryptography.RandomNumberGenerator]::Create()
$random.GetBytes($bytes)
$random.Dispose()
$key = 'sbl_' + (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
if ($key.Length -ne 68) { None }
$sha = [Security.Cryptography.SHA256]::Create()
$hash = (($sha.ComputeHash([Text.Encoding]::ASCII.GetBytes($key)) | ForEach-Object { $_.ToString('x2') }) -join '')
$sha.Dispose()
if ($hash -cnotmatch '^[0-9a-f]{64}\z') { None }
[void][IO.Directory]::CreateDirectory($dir)
# the switchboard this key is for: the address being connected to, without /mcp and what follows it
$at = "$env:CLAUDE_CODE_MCP_SERVER_URL".Split('?')[0] -creplace '/mcp\z', ''
$at = $at.TrimEnd('/')
if ($at -cnotmatch '^[A-Za-z0-9._~:/@%+=-]+\z') { $at = '' }
$atFile = Join-Path $dir "$atPrefix$claude"
$was = ''
try { $was = [IO.File]::ReadAllText($atFile).Trim() } catch { $was = '' }
# Another one than before: the old address goes first and the new one is written last, with the new key in place and the
# old server's accepted key gone in between, so at no moment does a key stand beside a server it isn't for (a key with no
# server beside it is sent nowhere by meeting-host.ps1)
if ($at -cne $was) { [IO.File]::Delete($atFile) }
$tmp = Join-Path $dir ('.listener-key.' + [Guid]::NewGuid().ToString('N').Substring(0, 12))
[IO.File]::WriteAllBytes($tmp, [byte[]]@()) # empty until only the user can read it
MakePrivate $tmp
[IO.File]::WriteAllBytes($tmp, [Text.Encoding]::ASCII.GetBytes($key + "`n"))
# a rename, so a reader never sees half a key, and a link planted at the name is replaced, never followed
Move-Item -LiteralPath $tmp -Destination (Join-Path $dir "$prefix$claude") -Force
$tmp = ''
# what a listener still waiting at the old address is just writing goes before the accepted key itself, in this order: its
# rename (listen.ps1, RecordKey) then either came first and is undone here, or finds nothing to put there
if ($at -cne $was) {
    foreach ($old in [IO.Directory]::GetFiles($dir, ".$okPrefix$claude.*")) { [IO.File]::Delete($old) }
    [IO.File]::Delete((Join-Path $dir "$okPrefix$claude"))
}
if ($at -and -not (Test-Path -LiteralPath $atFile)) {
    $tmp = Join-Path $dir ('.listener-key.' + [Guid]::NewGuid().ToString('N').Substring(0, 12))
    [IO.File]::WriteAllBytes($tmp, [Text.Encoding]::ASCII.GetBytes($at + "`n"))
    MakePrivate $tmp
    Move-Item -LiteralPath $tmp -Destination $atFile -Force
    $tmp = ''
}
# the keys of Claude Codes that have gone, so the folder holds only live ones
foreach ($file in @([IO.Directory]::GetFiles($dir, "$prefix*")) + @([IO.Directory]::GetFiles($dir, "$okPrefix*")) + @([IO.Directory]::GetFiles($dir, "$atPrefix*"))) {
    $owner = [IO.Path]::GetFileName($file) -creplace '^.*-', ''
    if ($owner -cmatch '^[0-9]{1,9}\z' -and [int]$owner -ne $claude -and -not (Alive ([int]$owner))) {
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    }
}
Show ('{' + $lead + '"X-Switchboard-Listener": "' + $hash + '"}')
exit 0
