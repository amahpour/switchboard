# switchboard's SessionStart and SessionEnd for Claude Code on Windows (docs/DESIGN.md section 49.4):
# the PowerShell twin of bin/session, which bin/session and bin/session.cmd hand over to there.
# Claude Code runs no mcp_tool hook at these two events (it has no MCP connection then), so this
# command hook posts them to the server instead: the event, the session id, and the event's own
# short fields, nothing else. A SessionEnd takes the session offline; a SessionStart after /clear or
# a compaction may get context back, which it prints for Claude Code. It always exits 0, and
# quickly (within 1 s for a SessionEnd): a server that can't be reached changes nothing here. The
# token goes to the server in a request header built here, never on a command line, where other
# processes could read it.
# In the plugin it presents the listener key that bin/headers.cmd made for this Claude Code (docs/DESIGN.md section
# 49.11), which names the device the connection signed in as, even when a token is typed too (#1278): once and with
# no waiting, since a SessionStart can come before the connection has told the server about the key, and the listener
# (listen.ps1), which does wait for it, reports the session then; the server takes a key for one session only. Then
# the last key the server accepted, which the listener keeps in listener-keyok<n>-<pid> (section 49.11), then the
# typed token, each once, moving on only after a 401 or 403. With no typed token the recorded key is tried only for
# a newest key the server doesn't know (a reconnect that never reached it). With no key file the typed token is
# presented. Hooks set up by hand (no CLAUDE_PLUGIN_DATA) with a token in the environment read no key file.
# It runs under Windows PowerShell 5.1, which ships with Windows, and under PowerShell 7. Keep this
# file ASCII: 5.1 reads a file without a byte-order mark as ANSI.
$ErrorActionPreference = 'Stop'
trap { exit 0 }

$stdin = New-Object IO.MemoryStream
[Console]::OpenStandardInput().CopyTo($stdin)
$input_text = [Text.Encoding]::UTF8.GetString($stdin.ToArray())
function Plain([string]$name) { # only letters, digits, - and _: nothing that needs quoting in JSON
    $m = [regex]::Match($input_text, '"' + $name + '":\s*"([^"]*)"')
    if ($m.Success -and $m.Groups[1].Value -cmatch '^[A-Za-z0-9_-]*\z') { $m.Groups[1].Value } else { '' }
}
function First($a, $b) { if ($a) { $a } else { $b } }

$event = Plain 'hook_event_name'
$sid = Plain 'session_id'
if ($event -cne 'SessionStart' -and $event -cne 'SessionEnd') { exit 0 }
if (-not $sid) { exit 0 }
# in the plugin a token is only ever its own setting: the same names in the environment are another harness's, such as
# Codex's, whose device the server would look for this session on (docs/DESIGN.md section 49.18). Hooks set up by hand
# have no CLAUDE_PLUGIN_DATA, and no setting: the environment is where their token is
if ($env:CLAUDE_PLUGIN_DATA) { $env:SWITCHBOARD_AGENT_TOKEN = $env:SWITCHBOARD_AGENT_TOKEN_2 = $env:SWITCHBOARD_AGENT_TOKEN_3 = '' }
# "session 2" and "session 3" are the plugin's second and third switchboard slots (docs/DESIGN.md section 49.18, #1082,
# #1121): each its own address (SWITCHBOARD_URL_2 or _3), token and key
$keyname = 'listener-key-'
if ($args.Count -gt 0 -and $args[0] -ceq '2') {
    $url = $env:SWITCHBOARD_URL_2
    $token = First $env:CLAUDE_PLUGIN_OPTION_SECOND_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_2
    $keyname = 'listener-key2-'
} elseif ($args.Count -gt 0 -and $args[0] -ceq '3') {
    $url = $env:SWITCHBOARD_URL_3
    $token = First $env:CLAUDE_PLUGIN_OPTION_THIRD_TOKEN $env:SWITCHBOARD_AGENT_TOKEN_3
    $keyname = 'listener-key3-'
} else {
    $url = First $env:CLAUDE_PLUGIN_OPTION_SERVER_URL $env:SWITCHBOARD_URL
    $token = First $env:CLAUDE_PLUGIN_OPTION_TOKEN $env:SWITCHBOARD_AGENT_TOKEN
}
if ($url -and $url.EndsWith('/')) { $url = $url.Substring(0, $url.Length - 1) }
if (-not $url) { exit 0 }
function ReadKey([string]$path) { # the key in a key file, if it holds one (sbl_ and 64 hex), else ''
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
$typed = $token
$key = ''
$ok = '' # the last key the server accepted
if (-not $typed -or $env:CLAUDE_PLUGIN_DATA) { # the key bin/headers.cmd made for this Claude Code
    $profile_dir = [Environment]::GetFolderPath('UserProfile')
    $dir = First $env:CLAUDE_PLUGIN_DATA $(if ($profile_dir) { Join-Path (Join-Path $profile_dir '.cache') 'switchboard' })
    if ($dir -and $env:CLAUDE_PID -cmatch '^[0-9]{1,9}\z') { $key = ReadKey (Join-Path $dir "$keyname$env:CLAUDE_PID") }
    if ($key) {
        $okName = ($keyname -replace '^listener-key', 'listener-keyok') + $env:CLAUDE_PID
        $ok = ReadKey (Join-Path $dir $okName)
        if ($ok -ceq $key) { $ok = '' }
    }
}
$token = First $key $typed
if (-not $token) { exit 0 }
$body = '{{"event": "{0}", "session_id": "{1}", "source": "{2}", "reason": "{3}", "permission_mode": "{4}"}}' -f
    $event, $sid, (Plain 'source'), (Plain 'reason'), (Plain 'permission_mode')
# Claude Code gives SessionEnd hooks as little as 1.5 s (2.1.299), and starting PowerShell takes a third of
# that before this line; the request itself takes tens of milliseconds. A SessionEnd gets a short limit all the
# same, so a server that doesn't answer doesn't hold up Claude Code's exit.
$limit = 5
if ($event -ceq 'SessionEnd') { $limit = 2 }

Add-Type -AssemblyName System.Net.Http
# an older .NET Framework offers TLS 1.0 by default, which servers no longer take; a newer one lets Windows choose
try { if ([int][Net.ServicePointManager]::SecurityProtocol -ne 0) { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } } catch { }
$handler = New-Object Net.Http.HttpClientHandler
$handler.AllowAutoRedirect = $false # a redirect would carry the token to wherever it points; curl doesn't follow one either
$client = New-Object Net.Http.HttpClient $handler
$client.Timeout = [TimeSpan]::FromSeconds($limit)
function Send([string]$bearer) { # the request on its way
    $req = New-Object Net.Http.HttpRequestMessage ([Net.Http.HttpMethod]::Post), "$url/mcp/session"
    [void]$req.Headers.TryAddWithoutValidation('Authorization', "Bearer $bearer")
    [void]$req.Headers.TryAddWithoutValidation('User-Agent', 'switchboard-claude-plugin')
    $req.Headers.ExpectContinue = $false
    $req.Content = New-Object Net.Http.StringContent $body, (New-Object Text.UTF8Encoding $false), 'application/json'
    $client.SendAsync($req)
}
function Post([string]$bearer) { (Send $bearer).Result } # the response; a failed request is an exit 0 in the caller
try {
    $res = Post $token
    if ($event -ceq 'SessionEnd' -and $key -and $typed -and [int]$res.StatusCode -in 401, 403) {
        # a quit has time for one more answer, not for two: what is left goes at once, and only the device that has the
        # session acts on it
        $left = @(if ($ok) { Send $ok }) + @(Send $typed)
        [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]$left)
        exit 0
    }
    if ($ok -and (([int]$res.StatusCode -eq 401 -and $res.Content.ReadAsStringAsync().Result.Contains('"unknown_key"')) -or
            ($typed -and [int]$res.StatusCode -in 401, 403))) {
        $res = Post $ok
    }
    if ($key -and $typed -and [int]$res.StatusCode -in 401, 403) { $res = Post $typed }
    if (-not $res.IsSuccessStatusCode) { exit 0 }
    $out = $res.Content.ReadAsByteArrayAsync().Result
} catch { exit 0 }
$text = [Text.Encoding]::UTF8.GetString($out).Trim()
if ($event -ceq 'SessionStart' -and $text -and $text -cne '{}') {
    $stdout = [Console]::OpenStandardOutput()
    $bytes = [Text.Encoding]::UTF8.GetBytes($text + "`n")
    $stdout.Write($bytes, 0, $bytes.Length)
    $stdout.Flush()
}
exit 0
