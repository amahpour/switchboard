# switchboard's report that a Codex thread has an approval prompt open, for Windows (docs/DESIGN.md section 49.9,
# section 11 item 2, #1206). The twin of bin/approval, with the same promises:
#   - it prints NOTHING to stdout or stderr on any path, and the server's reply is never read, so a hostile or
#     broken server cannot make this hook decide anything;
#   - it exits 0, so Codex shows its own prompt ("no decision");
#   - it sends the thread's id and the event's name, never the tool or its input, to the one address and with the
#     one token the thread's tools use; the token is in a header, never on a command line;
#   - a redirect is never followed, so the token cannot be carried to another address.
# It needs SWITCHBOARD_URL (the server's address, without /mcp) and SWITCHBOARD_AGENT_TOKEN; without them it does nothing.
# Keep ASCII and Windows PowerShell 5.1 compatibility.
$ErrorActionPreference = 'Stop'
try {
    $stdin = [Console]::OpenStandardInput()
    $buffer = New-Object byte[] 65536
    $have = 0
    while ($have -lt $buffer.Length) {
        $n = $stdin.Read($buffer, $have, $buffer.Length - $have)
        if ($n -le 0) { break }
        $have += $n
    }
    $text = [Text.Encoding]::UTF8.GetString($buffer, 0, $have)
    $found = [regex]::Match($text, '"session_id": *"([^"]*)"')
    if (-not $found.Success) { exit 0 }
    $sid = $found.Groups[1].Value
    if ($sid -cnotmatch '^[A-Za-z0-9_-]+\z') { exit 0 } # only what needs no quoting in JSON
    $token = $env:SWITCHBOARD_AGENT_TOKEN
    $base = "$env:SWITCHBOARD_URL"
    if ($base.EndsWith('/')) { $base = $base.Substring(0, $base.Length - 1) }
    if (-not $base -or -not $token) { exit 0 }
    $uri = $null
    if (-not [Uri]::TryCreate("$base/mcp/event", [UriKind]::Absolute, [ref]$uri)) { exit 0 }
    # TEMPORARY (#1214 F1): user-name check removed to show the tests fail; restored in the next commit
    $loopback = $uri.Host -cmatch '^(localhost|127\.0\.0\.1|[a-z0-9-]+(\.[a-z0-9-]+)*\.localhost)\z'
    # TEMPORARY (#1214 F1): scheme and host check removed to show the tests fail; restored in the next commit
    try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch { }
    $body = [Text.Encoding]::UTF8.GetBytes('{"harness": "codex", "event": "PermissionRequest", "session_id": "' + $sid + '"}')
    $req = [Net.HttpWebRequest]::Create($uri)
    $req.Method = 'POST'
    $req.AllowAutoRedirect = $false # a redirect would carry the token to wherever it points
    $req.Timeout = 3000
    $req.ReadWriteTimeout = 3000
    $req.ContentType = 'application/json'
    $req.ContentLength = $body.Length
    $req.Headers.Add('Authorization', "Bearer $token")
    $stream = $req.GetRequestStream()
    $stream.Write($body, 0, $body.Length)
    $stream.Close()
    $response = $req.GetResponse() # the reply is never read
    $response.Close()
} catch { }
exit 0
