# switchboard's listener for Claude Code on Windows (docs/DESIGN.md section 49.4): the PowerShell
# twin of bin/listen, which bin/listen and bin/listen.cmd hand over to there. Same job, same
# rules: Claude Code runs it at Stop and at SessionStart for startup/resume, with asyncRewake; it
# sends only this session's id and waits at the switchboard server, round after round, so the
# session can be woken however long it stays idle. A message is written to stderr and the exit
# code is 2, which makes Claude Code start a turn with it. Exit 0 wakes nothing: when another
# listener or a hook of the session takes over, the session is busy or gone, or Claude Code quits.
# Any other reason the listener stops (a refused token, an unexpected answer) goes to listen.log,
# and the session is woken once with it, as it is when someone else ended it (a removal, a closed
# room). A round that runs out starts the next; a server that can't be reached is tried again, a
# little later each time. The token goes to the server in a request header built here, never on a
# command line, where other processes could read it.
# In the plugin it presents the listener key that bin/headers.cmd made for this Claude Code (docs/DESIGN.md section 49.11):
# a bearer for this one route, for one session, which the server records for whichever token the connection really
# used, so it names the right device even when a token is typed and the agent also signed in through the browser
# (the server takes the sign-in first, and Claude Code keeps that token to itself, #1278). A typed token is the
# backup. With no key file it is presented (a SessionStart's listener gives the helper, which may still be running,
# 10 seconds at most to write one first). With a key refused (401 or 403) it is presented in the same round, and its
# answer stands. A resumed session's listener starts before the connection has told the server about the key, so
# with no typed token, at SessionStart it waits up to a minute (SWITCHBOARD_LISTEN_GRACE_S) for the key's file and,
# while the server answers unknown_key, asks again every second. A reconnect that never reached the server (it was
# down or restarting) leaves a key the server never learned, so after every round the server authenticated (200,
# 408, 409, 410) with a key the listener keeps that key in listener-keyok<n>-<pid> (0600, written by a rename),
# never a typed token, and a round refused unknown_key tries that recorded key at once. When no key works, there is
# no typed token and there is a recorded key, a Stop's listener too asks again every second for up to a minute (the
# connection's own request may claim the new key a moment later), then wakes the session once, saying to reconnect
# switchboard in Claude Code, and so does SessionStart past its grace: a listener that stops without a word leaves
# the session deaf (#436). With no recorded key (this Claude Code never had a key the server accepted, as when its
# person never signed in) nothing wakes the session: a Stop's listener ends at once and SessionStart's after its
# minute, each with a line in listen.log, since a wake would start a turn in a session nobody asked to be reachable.
# With a typed token the same waits apply when the newest key was refused unknown_key and the token's answer is 409
# nothing (the key may be about to be claimed), and giving up there is a line in listen.log. Hooks set up by hand
# (no CLAUDE_PLUGIN_DATA) with a token in the environment read no key file.
# Up to three switchboards (docs/DESIGN.md section 49.18, #1082, #1121): "listen 2" and "listen 3" are the same
# listener for the plugin's second and third slots (their SWITCHBOARD_URL_2 and _3 addresses, the second and third
# agent token settings, the switchboard-2 and switchboard-3 MCP entries): one listener per slot, each its own hook,
# with its own session file, key, markers and log (its number in their names), so none can cancel or confuse another.
# A slot with no address starts nothing. A message wakes the session once, from the one switchboard it came from;
# with more than one address set the wake names the switchboard (its address) first.
# It runs under Windows PowerShell 5.1, which ships with Windows, and under PowerShell 7. Keep this
# file ASCII: 5.1 reads a file without a byte-order mark as ANSI.
$ErrorActionPreference = 'Stop'
$n = '' # the slot: nothing for the first, 2 or 3 for the others
if ($args.Count -gt 0 -and $args[0] -cin '2', '3') { $n = $args[0] }
function First($a, $b) { if ($a) { $a } else { $b } }
$sid = ''
# the plugin's own data folder, or the user's; never a shared one like %TEMP%, where another
# account could plant the name first
$profile_dir = [Environment]::GetFolderPath('UserProfile')
$dir = First $env:CLAUDE_PLUGIN_DATA $(if ($profile_dir) { Join-Path (Join-Path $profile_dir '.cache') 'switchboard' })
$utf8 = New-Object Text.UTF8Encoding $false
$windows = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
$stderr = [Console]::OpenStandardError()
$rounds = 0

function Say([byte[]]$bytes) { $stderr.Write($bytes, 0, $bytes.Length); $stderr.Flush() }
function SayText([string]$text) { Say $utf8.GetBytes($text) }
function Flat([string]$text) { # what the server said, on one line and cut short
    $one = $text -replace '[\r\n]', ' '
    $one.Substring(0, [Math]::Min(300, $one.Length))
}
function LogLine($status, $said) { # one line in listen.log: when, the session, the round, the status, what the server said
    if (-not $dir) { return }
    try {
        [void][IO.Directory]::CreateDirectory($dir)
        $log = Join-Path $dir "listen$n.log"
        if ((Test-Path $log) -and (Get-Item $log).Length -gt 65536) { # a log that stays small
            [IO.File]::WriteAllLines($log, [string[]]@([IO.File]::ReadAllLines($log) | Select-Object -Last 100), $utf8)
        }
        $when = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [Globalization.CultureInfo]::InvariantCulture)
        [IO.File]::AppendAllText($log, "$when session=$sid round=$rounds status=$status $said`n", $utf8)
    } catch { }
}
function Remembers($name, [string]$text) { # whether the marker in the data folder holds exactly this
    try { ([IO.File]::ReadAllText((Join-Path $dir $name), $utf8)).TrimEnd("`n") -ceq $text.TrimEnd("`n") } catch { $false }
}
function Remember($name, [byte[]]$bytes) { # false when there is nowhere to write: no marker, no wake, or it could loop the session awake
    if (-not $dir) { return $false }
    try {
        [void][IO.Directory]::CreateDirectory($dir)
        [IO.File]::WriteAllBytes((Join-Path $dir $name), $bytes)
        $true
    } catch { $false }
}
function Alive { # Claude Code's own pid: a background hook outlives a Claude Code that quits
    try {
        -not [Diagnostics.Process]::GetProcessById($owner).HasExited -and
            (-not $parkFile -or (Remembers "listening$n-$sid" "$PID"))
    } catch { $false }
}

# whatever goes wrong, the listener ends with exit 0, never a code Claude Code would read as a wake, and says why in the log
trap { LogLine 'error' (Flat "$($_.Exception.Message)"); exit 0 }

$stdin = New-Object IO.MemoryStream
[Console]::OpenStandardInput().CopyTo($stdin)
$input_text = [Text.Encoding]::UTF8.GetString($stdin.ToArray())
function Field([string]$name) {
    $m = [regex]::Match($input_text, '"' + $name + '":\s*"([^"]*)"')
    if ($m.Success) { $m.Groups[1].Value } else { '' }
}

$event = Field 'hook_event_name'
$sid = Field 'session_id'
if ($sid -cnotmatch '^[A-Za-z0-9_-]+\z') { exit 0 }
# A prompt can miss its MCP status report while the broker is down. An approval prompt doesn't end the
# listener: one that comes while it waits is a background subagent's, and the server holds the session
# through it with this listener still waiting (docs/DESIGN.md section 49.9, #1150).
if ($event -cin 'UserPromptSubmit', 'SessionEnd') {
    if ($dir) { Remove-Item -ErrorAction SilentlyContinue (Join-Path $dir "listening$n-$sid") }
    exit 0
}
# Claude Code sets this to 0 for -p (observed with 2.1.307). A one-shot process waits for
# background hooks at SessionStart and Stop; it cannot hear a later room message after it exits.
# With the variable absent, keep listening for older Claude Code versions.
if ($env:CLAUDE_CODE_SESSION_ATTENDED -ceq '0') { exit 0 }
# A /clear or compaction can happen mid-turn; its next Stop starts the listener. Starting one
# here would report that busy session idle and could deliver a wake into the running turn.
if ($event -cne 'Stop' -and -not ($event -ceq 'SessionStart' -and (Field 'source') -cin 'startup', 'resume')) { exit 0 }
# in the plugin a token is only ever its own setting: the same names in the environment are another harness's, such as
# Codex's, whose device the server would look for this session on (docs/DESIGN.md section 49.18). Hooks set up by hand
# have no CLAUDE_PLUGIN_DATA, and no setting: the environment is where their token is
if ($env:CLAUDE_PLUGIN_DATA) { $env:SWITCHBOARD_AGENT_TOKEN = $env:SWITCHBOARD_AGENT_TOKEN_2 = $env:SWITCHBOARD_AGENT_TOKEN_3 = '' }
# a slot's address is only ever its environment variable (a setting would show a failed server while unset, #1121)
$word = 'first'
if ($n -ceq '2') {
    $url = $env:SWITCHBOARD_URL_2
    $token = First $env:CLAUDE_PLUGIN_OPTION_SECOND_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_2
    $word = 'second'
} elseif ($n -ceq '3') {
    $url = $env:SWITCHBOARD_URL_3
    $token = First $env:CLAUDE_PLUGIN_OPTION_THIRD_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_3
    $word = 'third'
} else {
    $url = First $env:CLAUDE_PLUGIN_OPTION_SERVER_URL $env:SWITCHBOARD_URL
    $token = First $env:CLAUDE_PLUGIN_OPTION_TOKEN $env:SWITCHBOARD_AGENT_TOKEN
}
$other = First $env:SWITCHBOARD_URL_2 $env:SWITCHBOARD_URL_3
$keyname = "listener-key$n-"
$reconnect = '/mcp, choose switchboard, then Reconnect, or Authenticate if it asks'
if ($n) { $reconnect = "/mcp, choose switchboard-$n, then Reconnect, or Authenticate if it asks" }
if ($url -and $url.EndsWith('/')) { $url = $url.Substring(0, $url.Length - 1) }
if (-not $url) { exit 0 } # an unset slot starts nothing
# with more than one switchboard, what wakes the session says which one it is: its address, with no scheme and no login
$label = ''
if ($other -or $n) { $label = ($url -replace '^[^:/]*://', '' -replace '/.*$', '' -replace '^.*@', '') }
# with several, the tag also names that slot's tools: the agent knows its switchboards as sets of tools (#1082)
$tag = '[switchboard]'
if ($label) {
    if ($n) { $tag = "[$word switchboard ${label}: answer with the switchboard-$n tools (mcp__plugin_switchboard_switchboard-${n}__say and the rest)]" }
    else { $tag = "[first switchboard ${label}: answer with the switchboard tools (mcp__plugin_switchboard_switchboard__say and the rest)]" }
}
$round = 900
if ($env:SWITCHBOARD_LISTEN_S -cmatch '^[0-9]{1,9}\z') { $round = [Math]::Max(10, [int]$env:SWITCHBOARD_LISTEN_S) }
$grace = 60 # how long a SessionStart listener asks again for a key the server doesn't know yet
if ($env:SWITCHBOARD_LISTEN_GRACE_S -cmatch '^[0-9]{1,9}\z') { $grace = [int]$env:SWITCHBOARD_LISTEN_GRACE_S }
$owner = 0
if ($env:CLAUDE_PID -cmatch '^[0-9]{1,9}\z') { $owner = [int]$env:CLAUDE_PID }
if ($owner -le 0) { LogLine 'no-owner' 'CLAUDE_PID is not set, so the listener can not tell when Claude Code quits'; exit 0 }
$parkFile = Remember "listening$n-$sid" $utf8.GetBytes("$PID")
# the key bin/headers.cmd made for this Claude Code comes first in the plugin, and stands in where no token is typed;
# a typed token is the backup. Hooks set up by hand with a token read no key file
$typed = $token
$keyfile = ''
$okfile = '' # the last key the server accepted for this session
if (-not $typed -or $env:CLAUDE_PLUGIN_DATA) {
    if (-not $dir) { exit 0 }
    $keyfile = Join-Path $dir "$keyname$owner"
    $okfile = Join-Path $dir ("listener-keyok$n-$owner")
}
function ReadKey([string]$path = $keyfile) { # the key in a key file (the newest key's, unless one is named), if it holds one (sbl_ and 64 hex), else ''
    try {
        # shared for reading, writing and deleting, so the helper can replace the file while this reads it
        $fs = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::Read, ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
        try {
            $buffer = New-Object byte[] 256
            $text = [Text.Encoding]::ASCII.GetString($buffer, 0, $fs.Read($buffer, 0, 256)).Trim()
        } finally { $fs.Dispose() }
        if ($text -cmatch '^sbl_[0-9a-f]{64}\z') { $text } else { '' }
    } catch { '' }
}
$first = Get-Date
$key = ''
if ($keyfile) {
    $fileWait = $grace # with a typed token to fall back on, the file is waited for only briefly
    if ($typed) { $fileWait = [Math]::Min($grace, 10) }
    while (-not ($key = ReadKey)) {
        # the helper runs as Claude Code connects the server, which can be just after this hook starts
        if ($event -ceq 'SessionStart' -and ((Get-Date) - $first).TotalSeconds -lt $fileWait -and (Alive)) {
            Start-Sleep -Seconds 1
        } else {
            if ($typed) { break }
            LogLine 'nokey' "no listener key in $keyfile"
            exit 0
        }
    }
}
$fix = 'Check the plugin settings, the server address and the agent token.'
if (-not $typed) { $fix = 'Sign in to switchboard again from Claude Code (/mcp, then Authenticate).' }
if ($n) {
    $fix = "Check SWITCHBOARD_URL_$n and the $word agent token in the plugin settings."
    if (-not $typed) { $fix = "Sign in to the $word switchboard again from Claude Code (/mcp, then switchboard-$n, then Authenticate)." }
}
function SayWake([byte[]]$bytes) { # a wake from the server's body, naming the switchboard when there are several
    if ($label) { SayText "$tag`n" }
    Say $bytes
}

Add-Type -AssemblyName System.Net.Http
# an older .NET Framework offers TLS 1.0 by default, which servers no longer take; a newer one lets Windows choose
try { if ([int][Net.ServicePointManager]::SecurityProtocol -ne 0) { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } } catch { }
$handler = New-Object Net.Http.HttpClientHandler
$handler.AllowAutoRedirect = $false # a redirect would carry the token to wherever it points; curl doesn't follow one either
$client = New-Object Net.Http.HttpClient $handler
$client.Timeout = [TimeSpan]::FromSeconds($round + 30)

function MakePrivate([string]$path) { # readable by the user only: 0600, or on Windows an access list of the user alone
    if (-not $windows) { # no process to start: .NET 7 and later (PowerShell 7.3 and later) set the mode, and where it can't, nothing is kept
        [IO.File]::SetUnixFileMode($path, [IO.UnixFileMode]::UserRead -bor [IO.UnixFileMode]::UserWrite)
        return
    }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $rules = New-Object Security.AccessControl.FileSecurity
    $rules.SetAccessRuleProtection($true, $false) # no rule is inherited from the folder
    $full = [Security.AccessControl.FileSystemRights]::FullControl
    $allow = [Security.AccessControl.AccessControlType]::Allow
    $rules.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $me, $full, $allow))
    Set-Acl -LiteralPath $path -AclObject $rules
}
function RecordKey([string]$key) { # a key the server just accepted, kept apart from the newest: a rename, the user's alone
    try {
        if ((ReadKey $okfile) -ceq $key) { return }
        $tmp = Join-Path $dir (".listener-keyok$n-$owner." + [Guid]::NewGuid().ToString('N').Substring(0, 12))
        try {
            [IO.File]::WriteAllBytes($tmp, [byte[]]@()) # empty until only the user can read it
            MakePrivate $tmp
            $bytes = [Text.Encoding]::ASCII.GetBytes($key + "`n")
            # opened, never made again: headers.ps1 may just have taken the file away, and a new one is not the user's alone
            $file = [IO.File]::Open($tmp, [IO.FileMode]::Open, [IO.FileAccess]::Write)
            try { $file.Write($bytes, 0, $bytes.Length) } finally { $file.Dispose() }
            # Only while the slot is still this switchboard's: a listener can be waiting at the address it had before,
            # whose key must not stand beside the new one. Its address says so, or, with none written, that the newest key
            # is still this one. Looked at once the file is written: when the slot moves after this, headers.ps1 takes the
            # file away before it writes the new address, and the rename puts nothing there
            try { $at = [IO.File]::ReadAllText((Join-Path $dir "listener-server$n-$owner")).Trim() } catch { $at = '' }
            if ($at) { if ($at -cne $url) { return } } elseif ((ReadKey) -cne $key) { return }
            # a link planted at the name is replaced, never followed
            Move-Item -LiteralPath $tmp -Destination $okfile -Force
            $tmp = ''
        } finally { if ($tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue } }
    } catch { }
}
function Round($again, [string]$bearer) { # one request: the status ('' when nothing answered) and the body; $null when the park was cancelled
    $req = New-Object Net.Http.HttpRequestMessage ([Net.Http.HttpMethod]::Post), "$url/mcp/listen"
    foreach ($h in @(@('Authorization', "Bearer $bearer"), @('X-Switchboard-Session', $sid), @('X-Switchboard-Wait', "$round"),
            @('X-Switchboard-Again', "$again"), @('User-Agent', 'switchboard-claude-plugin'))) {
        [void]$req.Headers.TryAddWithoutValidation($h[0], $h[1])
    }
    if ($parkFile) { [void]$req.Headers.TryAddWithoutValidation('X-Switchboard-Resume-Idle', '1') }
    $req.Headers.ExpectContinue = $false
    $req.Content = New-Object Net.Http.ByteArrayContent (, [byte[]]@())
    $task = $client.SendAsync($req)
    try {
        while (-not $task.Wait(2000)) {
            if (-not (Alive) -and -not $task.IsCompleted) { return $null }
        }
        [pscustomobject]@{ Status = [string][int]$task.Result.StatusCode; Body = $task.Result.Content.ReadAsByteArrayAsync().Result }
    } catch {
        [pscustomobject]@{ Status = ''; Body = [byte[]]@() } # refused, reset, timed out
    }
}

function Stopped { # a reason nobody expects, such as a token that was refused: log it, and wake the session once
    LogLine $status $said
    # only switchboard's own error word goes to the model, never the rest of the body: whatever
    # stood in the way (a proxy's page) is in the log
    $m = [regex]::Match($said, '"error":\s*"([A-Za-z0-9_-]*)"')
    $what = if ($m.Success) { $m.Groups[1].Value } else { '' }
    $reason = "$status $what"
    $named = if ($what) { " ($what)" } else { '' }
    NoticeOnce $reason ("$tag The listener for this session stopped, so room messages can no longer wake it while it is idle: the server answered $status$named. $fix The listener starts again at the end of this session's next turn. Details: " + (Join-Path $dir "listen$n.log"))
}

function NoticeOnce($reason, $text) {
    # The same reason at the next Stop must stay quiet, or it could loop the session awake.
    if (Remembers "stopped$n-$sid" $reason) { exit 0 }
    if (-not (Remember "stopped$n-$sid" $utf8.GetBytes($reason))) { exit 0 }
    SayText "$text`n"
    exit 2
}

$again = 0
$backoff = 1
$unreachableSince = $null
$refusedSince = $null
$outageLimit = 120
while (Alive) {
    $rounds++
    $began = Get-Date
    if ($keyfile) { $newest = ReadKey; if ($newest) { $key = $newest } } # a reconnect makes a new key: the newest one
    $recorded = '' # the last key the server accepted from this Claude Code, if it ever accepted one
    if ($keyfile) { $recorded = ReadKey $okfile }
    $sentAgain = $again
    $used = First $key $typed # the bearer whose answer stands
    $answer = Round $again $used
    if ($null -eq $answer) { exit 0 }
    $unknown = $false # whether the newest key was one the server doesn't know
    if ($key) {
        $unknown = $answer.Status -ceq '401' -and $utf8.GetString([byte[]]$answer.Body).Contains('"unknown_key"')
        # before each further request: a newer listener may have parked while the last one waited for its refusal, and
        # another first round from this one would take that park over
        if (($unknown -or ($typed -and $answer.Status -cin '401', '403')) -and $recorded -and $recorded -cne $key) {
            if (-not (Alive)) { exit 0 }
            # the newest key never reached the server, or is refused: the last one it accepted may still be good
            $second = Round $again $recorded
            if ($null -eq $second) { exit 0 }
            # a refusal means no key works, and the newest's refusal is the answer
            if ($second.Status -cnotin '401', '403') { $answer = $second; $key = $recorded; $used = $recorded }
        }
        if ($typed -and $answer.Status -cin '401', '403') { # no key works: the typed token, in the same round
            if (-not (Alive)) { exit 0 }
            $used = $typed
            $answer = Round $again $used
            if ($null -eq $answer) { exit 0 }
        }
    }
    $status = $answer.Status
    $body = [byte[]]$answer.Body
    # Switchboard's own answer, given after the key check: a wake (200), the session's end (410), or a 408 or
    # 409 with the server's own error word. A proxy's 408 or 409 page never is, so it records no key and
    # clears no notice.
    $word = [regex]::Match($utf8.GetString($body), '"error":\s*"([a-z_]+)"').Groups[1].Value
    # the typed token doesn't have the session, and the key that may name its device isn't claimed yet
    $pending = $unknown -and $used -ceq $typed -and $status -ceq '409' -and $word -ceq 'nothing'
    if ($status -cne '401' -and -not $pending) { $refusedSince = $null }
    $checked = ($status -cin '200', '410') -or ($status -ceq '408' -and $word -ceq 'timeout') -or
        ($status -ceq '409' -and $word -cin 'nothing', 'not_idle')
    if ($checked) {
        # the server knew the key (or the token): keep the key, and a later refusal is told again
        if ($keyfile -and $used -cne $typed) { RecordKey $used } # only ever a key
        if ($dir) { Remove-Item -ErrorAction SilentlyContinue (Join-Path $dir "stopped$n-$sid") }
    }
    # The broker has already acknowledged a wake by the time its text arrives.
    # A local hook may cancel the next park, but the completed wake still belongs to this session.
    if ($status -ceq '200') {
        SayWake $body
        exit 2
    }
    if (-not (Alive)) { exit 0 }
    $again = 1
    $said = Flat $utf8.GetString($body)
    switch -CaseSensitive ($status) {
        '410' { # someone else ended the session: say so once, or it goes deaf without a word
            LogLine 410 $said
            if (Remembers "ended$n-$sid" $utf8.GetString($body)) { exit 0 }
            if (-not (Remember "ended$n-$sid" $body)) { exit 0 }
            SayWake $body
            exit 2
        }
        '408' {
            $unreachableSince = $null
            $backoff = 1; Start-Sleep -Seconds 1
        }
        { $_ -in '', '429', '500', '502', '503', '504', '520', '521', '522', '523', '524' } {
            $now = Get-Date
            if (($now - $began).TotalSeconds -ge 10) {
                $unreachableSince = $null
                $backoff = 1 # a long wait that a proxy cut: wait again at once
            } else {
                $delay = $backoff
                if ($status) {
                    $unreachableSince = $null
                } else {
                    if ($null -eq $unreachableSince) { $unreachableSince = $now }
                    $remaining = $outageLimit - ($now - $unreachableSince).TotalSeconds
                    if ($remaining -le 0) {
                        $note = "Switchboard$(if ($label) { " $label" }) has been unreachable for at least 2 minutes. The listener stopped. It tries again at the end of this session's next turn."
                        LogLine 'unreachable' $note
                        NoticeOnce 'unreachable' "$tag $note"
                    }
                    $delay = [Math]::Min($delay, $remaining)
                }
                Start-Sleep -Milliseconds ([int](1000 * $delay))
                if ($backoff -lt 60) { $backoff = $backoff * 2 }
            }
        }
        '409' { # busy (a turn is running: its next Stop listens) or taken over by a newer listener or
            # another hook of the session, which is every turn's ordinary end: only a refusal is logged
            if ($pending) { # asked again as an unknown key is, within the same limits
                $now = Get-Date
                if ($null -eq $refusedSince) { $refusedSince = $now }
                if (($recorded -or $event -ceq 'SessionStart') -and ($now - $refusedSince).TotalSeconds -lt $grace) {
                    $again = $sentAgain
                    Start-Sleep -Seconds 1
                } else {
                    LogLine 409 ("not listening: the session isn't on the typed token's device (or is in no room there), and switchboard doesn't know the listener key: " + $said)
                    exit 0
                }
            } else {
                if ($said.Contains('"not_idle"')) { LogLine 409 $said }
                exit 0
            }
        }
        '401' { # with a key: not known yet is asked again, for a minute; then, and for any other refusal, it is told
            if (-not $typed -and $said.Contains('"unknown_key"')) { # with a typed token, a refusal here is the token's
                # With no recorded key this Claude Code never had a key the server accepted (its person may never
                # have signed in), so it stays as it was: SessionStart asks for its minute, a Stop ends at once, and
                # neither wakes the session, since that would start a turn in a session nobody asked to be reachable.
                $now = Get-Date
                if ($null -eq $refusedSince) { $refusedSince = $now }
                if (($recorded -or $event -ceq 'SessionStart') -and ($now - $refusedSince).TotalSeconds -lt $grace) {
                    $again = $sentAgain # a first round stays one: not parked yet
                    Start-Sleep -Seconds 1
                } else {
                    LogLine $status $said
                    if (-not $recorded) { exit 0 }
                    NoticeOnce 'unknown_key' ("$tag The listener for this session stopped, so room messages can no longer wake it while it is idle: switchboard didn't recognize its listener key. Reconnect switchboard in Claude Code ($reconnect). The listener starts again at the end of this session's next turn. Details: " + (Join-Path $dir "listen$n.log"))
                }
            } else { Stopped }
        }
        '403' { # a key is for one session: a round for another (after /clear) is a refusal to log, not to wake for
            if (-not $typed -and $said.Contains('"wrong_session"')) { LogLine $status $said; exit 0 }
            Stopped
        }
        default { Stopped }
    }
}
exit 0
