# Stable path for the Codex two-servers bridge (DESIGN.md section 49.19, #1206), built like headers-launcher.ps1.
# Windows PowerShell 5.1, ASCII. --install copies this and its cmd launcher beside the versioned cache.
# With no arguments it only prints "<uv>|<bridge>": uv as found on PATH (PowerShell never looks in the working
# directory, which cmd would search first) and the chosen bridge. The cmd launcher runs uv itself, so PowerShell
# never sits between Codex and the bridge's stdio stream.
$ErrorActionPreference = 'Stop'
# Windows PowerShell started from a PowerShell 7 terminal (directly, or through Codex and the cmd launcher) inherits
# PowerShell 7's module path, and Get-Acl then fails to load: the check below would fail closed. Use its own modules.
if ($PSVersionTable.PSEdition -eq 'Desktop') { $env:PSModulePath = Join-Path $PSHOME 'Modules' }
$windows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
function Fail([string]$message) { [Console]::Error.WriteLine("codex-two-servers: $message"); exit 1 }
function None { [Console]::Error.WriteLine('codex-two-servers: no checked switchboard bridge in the plugin cache; update the plugin'); exit 1 }
function Safe([string]$path) {
    try {
        $item = Get-Item -LiteralPath $path -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
        if (-not $windows) {
            $info = & stat -c '%u %a' $path 2>$null
            if ($LASTEXITCODE -ne 0) { $info = & stat -f '%u %Lp' $path 2>$null }
            $parts = "$info".Split(' ')
            return ($parts[0] -eq (& id -u)) -and (([Convert]::ToInt32($parts[1], 8) -band 18) -eq 0)
        }
        $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $acl = Get-Acl -LiteralPath $path
        if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $me) { return $false }
        $trusted = @($me, 'S-1-5-18', 'S-1-5-32-544') # the account, SYSTEM and Administrators
        $write = [Security.AccessControl.FileSystemRights]'Write, Delete, ChangePermissions, TakeOwnership'
        foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
            if ($rule.AccessControlType -eq 'Allow' -and ($rule.FileSystemRights -band $write) -and $trusted -notcontains $rule.IdentityReference.Value) { return $false }
        }
        return $true
    } catch { return $false }
}
try {
    $install = $args.Count -gt 0 -and $args[0] -ceq '--install'
    $dir = $PSScriptRoot
    $cache = if ($install) { Split-Path -Parent (Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $dir))) } else { $dir }
    $normalized = $cache.Replace('\', '/')
    if (-not $normalized.EndsWith('/.codex/plugins/cache/switchboard')) { Fail 'expected the personal .codex plugin cache' }
    $homeDir = $cache.Substring(0, $cache.Length - '/.codex/plugins/cache/switchboard'.Length)
    $p = $dir
    while ($true) {
        if (-not (Safe $p)) { Fail 'the plugin cache must be owned by you, without links or shared write access. If --install was run from an elevated (administrator) PowerShell, its copies belong to Administrators: run --install again from a normal PowerShell' }
        if ($p -eq $homeDir) { break }
        $p = Split-Path -Parent $p
        if (-not $p) { Fail 'invalid cache path' }
    }
    if (-not (Safe $PSCommandPath)) { Fail 'unsafe launcher: it must be owned by you, without links or shared write access. If --install was run from an elevated (administrator) PowerShell, its copies belong to Administrators: remove them and run --install again from a normal PowerShell' }
    if ($install) {
        $pairs = @(@($PSCommandPath, (Join-Path $cache 'codex-two-servers.ps1')), @((Join-Path (Split-Path -Parent $dir) 'two-servers-launcher.cmd'), (Join-Path $cache 'codex-two-servers.cmd')))
        foreach ($pair in $pairs) {
            if (-not (Safe $pair[0])) { Fail 'unsafe launcher source' }
            if ((Test-Path -LiteralPath $pair[1]) -and -not (Safe $pair[1])) { Fail 'unsafe launcher destination (an --install from an elevated PowerShell makes copies owned by Administrators: remove them and run --install again from a normal PowerShell)' }
        }
        # Copy, then rename (#1219), as the POSIX launcher does: never write onto a launcher Codex may be reading.
        # Both copies are made beside their destinations and checked, and each old file is saved; then Put moves
        # each copy into place. Over an existing file Put is ReplaceFile, which swaps the name in one step (Move-Item
        # -Force deletes the old file first, and Codex could start in that gap); its aside name keeps both files
        # if it fails. A failure puts the old files back, the last move first, and skips a file the failed move never
        # changed (a .cmd a running Codex holds open). A file it cannot put back or remove is kept, the pair may then
        # be mixed, and the error names what was left.
        function Same([string]$a, [string]$b) { [Convert]::ToBase64String([IO.File]::ReadAllBytes($a)) -ceq [Convert]::ToBase64String([IO.File]::ReadAllBytes($b)) }
        function Beside([string]$dest, [string]$kind) { Join-Path $cache ('.' + (Split-Path -Leaf $dest) + '.' + [Guid]::NewGuid().ToString('N') + '.' + $kind) }
        function Put([string]$from, [string]$to, [string]$aside) { if ([IO.File]::Exists($to)) { [void][IO.File]::Replace($from, $to, $aside) } else { [IO.File]::Move($from, $to) } }
        function Tidy($files) { $stray = @(); foreach ($f in @($files)) { try { if ($f -and (Test-Path -LiteralPath $f)) { Remove-Item -LiteralPath $f -Force } } catch { $stray += $f } }; return ,$stray }
        $temps = @(); $saved = @{}; $attempted = @()
        try {
            foreach ($pair in $pairs) {
                $tmp = Beside $pair[1] 'tmp'
                $temps += $tmp
                [IO.File]::Copy($pair[0], $tmp, $false)
                if (-not (Same $tmp $pair[0])) { throw 'the copy differs from its source' }
            }
            foreach ($pair in $pairs) {
                if (Test-Path -LiteralPath $pair[1]) {
                    $old = Beside $pair[1] 'old'
                    $temps += $old
                    [IO.File]::Copy($pair[1], $old, $false)
                    $saved[$pair[1]] = $old
                }
            }
            for ($i = 0; $i -lt $pairs.Count; $i++) {
                $attempted += $pairs[$i][1]  # before the move: a move that fails part way may have changed it
                $aside = Beside $pairs[$i][1] 'bak'; $temps += $aside
                Put $temps[$i] $pairs[$i][1] $aside
            }
        } catch {
            $left = @()
            for ($i = $attempted.Count - 1; $i -ge 0; $i--) {
                $dest = $attempted[$i]
                try {
                    if ($saved.ContainsKey($dest)) {
                        if (-not ((Test-Path -LiteralPath $dest) -and (Same $dest $saved[$dest]))) { $aside = Beside $dest 'bak'; $temps += $aside; Put $saved[$dest] $dest $aside }
                    } elseif (Test-Path -LiteralPath $dest) {
                        Remove-Item -LiteralPath $dest -Force
                    }
                } catch { $left += $(if ($saved.ContainsKey($dest)) { $saved[$dest] } else { $dest }) }
            }
            $stray = Tidy @($temps | Where-Object { $left -notcontains $_ })
            if ($left.Count -gt 0) { Fail ('could not install launcher, and could not put the old one back; left as they are: ' + ((@($left) + @($stray)) -join ', ') + '. Close Codex and run --install again') }
            if ($stray.Count -gt 0) { Fail ('could not install launcher; the old launcher is unchanged, but these could not be removed: ' + ($stray -join ', ')) }
            Fail 'could not install launcher; the old launcher is unchanged'
        }
        $stray = Tidy $temps
        if ($stray.Count -gt 0) { [Console]::Error.WriteLine('codex-two-servers: installed, but these could not be removed: ' + ($stray -join ', ')) }
        [Console]::Out.WriteLine('Installed stable bridge launcher: ' + (Join-Path $cache 'codex-two-servers.cmd'))
        [Console]::Out.WriteLine('Set it as command in [mcp_servers.switchboard] with args = [] yourself; restart Codex.')
        exit 0
    }
    $plugins = Join-Path $cache 'switchboard'
    if (-not (Safe $plugins)) { None }
    $versions = Get-ChildItem -LiteralPath $plugins -Directory | Where-Object { $_.Name -cmatch '^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}\z' } | Sort-Object { [version]$_.Name } -Descending
    foreach ($entry in $versions) {
        $root = $entry.FullName
        $meta = Join-Path $root '.codex-plugin'
        $manifest = Join-Path $meta 'plugin.json'
        $bin = Join-Path $root 'bin'
        $bridge = Join-Path $bin 'two-servers.py'
        $checked = $true
        foreach ($path in @($root, $meta, $manifest, $bin, $bridge)) { if (-not (Safe $path)) { $checked = $false; break } }
        if (-not $checked -or (Get-Item -LiteralPath $manifest).Length -gt 16384) { continue }
        try { $data = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json } catch { continue }
        if ($data.name -cne 'switchboard' -or $data.version -cne $entry.Name) { continue }
        $uv = Get-Command -Name uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $uv) { Fail 'uv is not on PATH' }
        [Console]::Out.WriteLine($uv.Path + '|' + $bridge)
        exit 0
    }
    None
} catch { if ($install) { Fail 'could not install launcher' }; None }
