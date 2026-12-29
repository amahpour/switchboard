"""The web UI renders with textContent only, and has no inline JS or CSS (DESIGN.md §5.5, §12.1)."""

from __future__ import annotations

import gzip
import hashlib
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "src" / "switchboard" / "web" / "static"

BANNED_JS = [
    r"\.innerHTML\b",
    r"\.outerHTML\b",
    r"insertAdjacentHTML",
    r"document\.write",
    r"\beval\s*\(",
    r"new\s+Function\b",
    r"setTimeout\s*\(\s*['\"]",
    r"setInterval\s*\(\s*['\"]",
    r"\.style\b",
    r"setAttribute\s*\(\s*['\"](style|on\w+|href|src)['\"]",
    r"javascript:",
    r"localStorage|sessionStorage",
]
BANNED_HTML = [
    r"<script(?![^>]*\bsrc=)[^>]*>",  # inline scripts
    r"\sstyle\s*=",
    r"<style\b",
    r"\son\w+\s*=",  # inline event handlers
    r"javascript:",
    r"switchboard_session|login\?t=",  # never a token in a page
]


def files(ext: str) -> list[Path]:
    return sorted(STATIC.glob(f"*.{ext}"))


def test_static_files_exist() -> None:
    names = {p.name for p in STATIC.iterdir()}
    assert {
        "index.html",
        "login.html",
        "setup.html",
        "oauth.html",
        "app.js",
        "md.js",
        "diagram.js",
        "webauthn.js",
        "login.js",
        "setup.js",
        "oauth.js",
        "style.css",
        "favicon.svg",
        "favicon-32.png",
        "apple-touch-icon.png",
    } <= names


ICON_LINKS = (
    '<link rel="icon" href="/static/favicon-32.png" sizes="32x32">',
    '<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">',
    '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">',
)


def test_both_pages_link_the_tab_icons_and_the_icon_is_the_sidebar_mark() -> None:
    svg = (STATIC / "favicon.svg").read_text()
    for page in ("index.html", "login.html", "setup.html", "oauth.html"):
        text = (STATIC / page).read_text()
        assert all(link in text for link in ICON_LINKS), page
        # the tab icon is the sidebar's own glyph on its tile: every shape of the brand tile's
        # <svg> appears in favicon.svg as it is (so the two can't drift apart)
        tile = re.search(r'<span class="brand-tile"[^>]*>\s*<svg[^>]*>(.*?)</svg>', text, re.S)
        assert tile, page
        shapes = re.findall(r"<(?:circle|path)[^>]*/>", tile.group(1))
        assert shapes and all(s in svg for s in shapes), (page, shapes)


def test_the_svg_icon_is_inert() -> None:
    """Opened directly, /static/favicon.svg is a document on this origin: no script, no event
    handler, no link or embedded document, no reference outside the file."""
    text = (STATIC / "favicon.svg").read_text()
    for pat in (
        r"<script",
        r"\son\w+\s*=",
        r"href",
        r"<foreignObject",
        r"<use\b",
        r"url\(",
        r"javascript:",
        r"<style",
        r"<image",
    ):
        assert not re.search(pat, text, re.IGNORECASE), pat


def test_the_png_icons_have_their_sizes() -> None:
    for name, size, colour_type in (("favicon-32.png", 32, 6), ("apple-touch-icon.png", 180, 2)):
        b = (STATIC / name).read_bytes()
        assert b.startswith(b"\x89PNG\r\n\x1a\n"), name
        assert b[16:24] == size.to_bytes(4, "big") * 2, name
        assert b[25] == colour_type, name  # RGBA (transparent corners) / RGB (iOS shows alpha as black)


def test_js_has_no_html_injection_sinks() -> None:
    for p in files("js"):
        text = p.read_text()
        for pat in BANNED_JS:
            assert not re.search(pat, text), f"{p.name}: {pat}"


def test_html_has_no_inline_code_or_style() -> None:
    for p in files("html"):
        text = p.read_text()
        for pat in BANNED_HTML:
            assert not re.search(pat, text, re.I), f"{p.name}: {pat}"
        for src in re.findall(r"""(?:src|href)=["']([^"']+)["']""", text):
            assert src.startswith("/") and not src.startswith("//"), f"{p.name}: external resource {src}"


# The agents' icons (#62, DESIGN.md §29.9): the vendors' artwork, unaltered, and the one thing CSS
# may load. Each is pinned by its hash; a new or changed icon is a reviewed change to this list.
AGENT_ICONS = {
    "agents/codex-light.png": "c721c4bf79af5c233916d71091156c2fb259bb1429283cf296fbcf4826886f8d",
    "agents/codex-dark.png": "9938d1c9d54afd6de6c8302e9237a3bc4c39d4faa8939ce3bfc9a213ecf3f20b",
    "agents/cursor-light.png": "1ea13e52299f52568335d08fb39b248660992bf66a0c0fe452ee382b008452d8",
    "agents/cursor-dark.png": "ff6890b460641ae05d8e58691c3b4e4438ef7da473df6c34ab3f50334be8c9b3",
    # Cognition's own avatar files from its brand kit (devin.ai/brand), byte for byte (#441)
    "agents/devin-light.png": "3afb7f4c0e2c233a6e3a1956e4c9606a0ac3f774972bc7085f17d1b48dca6ee2",
    "agents/devin-dark.png": "b604b099bcdb8d09455368e67eb7ae74962871eac87524eddc3b30e3a31b4e2d",
    # xAI's own Grok logomarks from its brand kit (x.ai/legal/brand-guidelines), byte for byte (#930):
    # Grok_Logomark_Dark.png (the #0A0A0A mark, the light theme's) and Grok_Logomark_Light.png (the white one)
    "agents/grok-light.png": "37ddbcb6e2a7f2e4b3be78a7d41296a3bc7edf6926362434efc00df5a56a3586",
    "agents/grok-dark.png": "359056ee8983cfa0ba7e72795078c7c0ddf6c5d7a1870401ab960ed4f9df9e53",
    # Google's full-color Antigravity icon from its press page (antigravity.google/press), rendered from the
    # SVG at 256 px (#1250). One file for both schemes
    "agents/antigravity.png": "1f88490841df57f09c7d56765bfcf821202fc71477bbd9bcf5ba226d6009f121",
}
# The call platforms' logos (#623, DESIGN.md §29.9): Zoom's, Google's and Microsoft's artwork, unaltered,
# which the maintainer chose to ship (2026-11-05). Pinned by hash the same way, and CSS may load exactly these
# too.
CALL_LOGOS = {
    "calls/zoom.png": "d4c91dcf188a12e1426aa9cb3aade313c12189fc171d8f3e2b17299075ab2ac9",
    "calls/meet.png": "2cbdf72a1413bf855574f4419bb9f3b07b4fa10d80ac7c23c15c6ada9f1574ce",
    # rendered at 512 x 512 from Microsoft's teams_48x1.svg (sha256 6ec0e1af...), the artwork unchanged
    "calls/teams.png": "ab89ed8883e1fa1625f14d3ed52db6dc701ac2b1954dd94356d832a10a2c6029",
}
PINNED_IMAGES = {**AGENT_ICONS, **CALL_LOGOS}
AGENT_ICON_URL = re.compile(r"url\('/static/((?:agents|calls)/[a-z-]+\.png)'\)")


def test_css_loads_nothing_external() -> None:
    """No @import, and no url() but an agent icon's or a call logo's: one of the pinned files, by its exact
    path."""
    for p in files("css"):
        text = p.read_text()
        assert "@import" not in text
        icons = AGENT_ICON_URL.findall(text)
        assert set(icons) <= set(PINNED_IMAGES), icons
        assert "url(" not in AGENT_ICON_URL.sub("", text), "a url() that isn't an agent icon or a call logo"


def test_css_allows_only_the_pinned_images() -> None:
    """The exception is that narrow: any other url(), even one below /static/agents/ or /static/calls/,
    still fails."""
    for bad in (
        "url('/static/agents/other.png')",
        "url(/static/agents/codex-light.png)",
        "url('https://example.com/agents/codex-light.png')",
        "url('/static/favicon-32.png')",
        "url('/static/agents/../app.js')",
        "url('/static/calls/other.png')",
        "url(/static/calls/zoom.png)",
        "url('https://example.com/calls/zoom.png')",
        "url('/static/calls/../app.js')",
        "url('/static/calls/zoom.png/../../app.js')",
    ):
        icons = AGENT_ICON_URL.findall(bad)
        assert not set(icons) <= set(PINNED_IMAGES) or "url(" in AGENT_ICON_URL.sub("", bad), bad


def test_the_agent_icons_are_the_pinned_files() -> None:
    """Each icon is a square PNG of at least 120 px (the Inspector's 40 px avatar on a 3x screen),
    with transparency, and the file that was reviewed; its NOTICE names the source and owner, and claims no
    permission for the one shipped without it."""
    for name, sha in AGENT_ICONS.items():
        b = (STATIC / name).read_bytes()
        assert b.startswith(b"\x89PNG\r\n\x1a\n"), name
        w, h = int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
        assert w == h >= 120 and b[25] == 6, (name, w, h, b[25])  # square, RGBA
        assert hashlib.sha256(b).hexdigest() == sha, name
    notice = (STATIC / "agents" / "NOTICE").read_text()
    for name in AGENT_ICONS:
        assert name.removeprefix("agents/") in notice, name
    assert "not affiliated" in notice and "Cognition" in notice
    for source in ("openai.com/brand", "cursor.com/brand", "devin.ai/brand", "antigravity.google/press"):
        assert source in notice, source
    # Google's is the one icon here whose owner has not given it for this use (#1250), and the NOTICE says so
    flat = " ".join(notice.split())
    assert "All but Google's are used under each owner's terms" in flat
    assert "does not say that Google's terms permit this use" in flat and "None was requested" in flat


def test_the_call_logos_are_the_pinned_files_with_a_notice_that_claims_no_permission() -> None:
    """#623: Zoom's, Google's and Microsoft's logos are shipped as the owners made them: a square PNG of at
    least 120 px, the file that was reviewed (by hash), and each one is what style.css puts on its tile.
    The NOTICE beside them names each file, its owner, its source and its hash, says switchboard is not
    affiliated with the owners and that the logos are theirs and not under the MIT license, says an owner can
    have its logo removed, quotes the maintainer's choice, and does not say that an owner's terms permit it
    (Zoom's say otherwise). Fails if a file changes, one is added without a pin, the CSS points at a file
    that is not there, or the NOTICE claims a permission."""
    for name, sha in CALL_LOGOS.items():
        b = (STATIC / name).read_bytes()
        assert b.startswith(b"\x89PNG\r\n\x1a\n"), name
        w, h = int.from_bytes(b[16:20], "big"), int.from_bytes(b[20:24], "big")
        assert w == h >= 120, (name, w, h)  # square; Zoom's has no transparency, Meet's and Teams' do
        assert hashlib.sha256(b).hexdigest() == sha, name
    on_disk = sorted(p.name for p in (STATIC / "calls").iterdir())
    assert on_disk == sorted(["NOTICE", *(n.removeprefix("calls/") for n in CALL_LOGOS)]), on_disk
    css = (STATIC / "style.css").read_text()
    for name in CALL_LOGOS:
        assert css.count(f"url('/static/{name}')") == 1, name  # each logo is on one tile, in one rule
    notice = (STATIC / "calls" / "NOTICE").read_text()
    for name, sha in CALL_LOGOS.items():
        assert name.removeprefix("calls/") in notice and sha in notice, name
    for owner in ("Zoom", "Google", "Microsoft"):
        assert owner in notice, owner
    for source in (
        "brand.zoom.com/document/9",
        "media.ffycdn.net/us/zoom-video-communications/bsYy1D8LURh18tD1iLzH.png",
        "fonts.gstatic.com/s/i/productlogos/meet_2020q4/v1/web-512dp/logo_meet_2020q4_color_1x_web_512dp.png",
        "about.google/brand-resource-center/logos-list",
        "res-1.cdn.office.net/files/fabric-cdn-prod_20230815.002/assets/brand-icons/product/svg/teams_48x1.svg",
        "6ec0e1afd7359a71915430bab4a49554bcfd1f1b881db5108c807ed08f1a0afb",  # the Teams SVG it came from
    ):
        assert source in notice, source
    assert "rendered" in notice and "512 x 512" in notice and "Chromium" in notice
    flat = " ".join(notice.split())
    assert "not affiliated with, sponsored by or endorsed by Zoom, Google or Microsoft" in flat
    assert "trademarks and artwork, not covered by switchboard's MIT license" in flat
    assert "used only to show which platform a call is on" in flat
    assert "If an owner asks, its logo is removed and switchboard's own drawing comes back" in flat
    assert "The maintainer chose to ship them" in flat and "Use all three logos including teams" in flat
    assert "does not say that any owner's terms permit this use" in flat
    assert "written trademark license" in flat  # what Zoom's brand page says, which the NOTICE does not hide
    for claim in ("permitted", "licensed to", "with permission", "under license", "used under"):
        assert claim not in flat, claim


def test_the_one_stylesheet_the_page_applies_by_script_is_the_brokers_own() -> None:
    """#498, DESIGN.md §29.11: the uploaded avatars' stylesheet is the one piece of CSS app.js applies from
    script, through a constructable sheet, and its text is only what ``/api/agent-icons.css`` answered:
    no other file touches the CSSOM, nothing is written into a rule by hand, and the page still links
    that stylesheet (after style.css, so it wins at equal weight). A tightening of the lint above, not an
    exception to it: ``.style``, inline styles and creating <link> or <img> stay banned."""
    js = {p.name: p.read_text() for p in files("js")}
    for name, text in js.items():
        if name != "app.js":
            assert not re.search(r"CSSStyleSheet|adoptedStyleSheets|insertRule|replaceSync", text), name
    app = js["app.js"]
    assert app.count("replaceSync(") == 1 and app.count("new CSSStyleSheet(") == 1
    assert not re.search(r"insertRule|addRule|\.cssText|document\.styleSheets", app)
    refresh = app[app.index("async function refreshAgentIcons()") :]
    refresh = refresh[: refresh.index("\n  }\n")]
    assert "fetch('/api/agent-icons.css'" in refresh and "css = await r.text();" in refresh
    assert "iconSheet.replaceSync(css);" in refresh
    html = (STATIC / "index.html").read_text()
    link = '<link rel="stylesheet" href="/api/agent-icons.css" id="agent-icons-css">'
    assert html.count(link) == 1 and html.index('href="/static/style.css"') < html.index(link)
    for page in ("login.html", "setup.html", "oauth.html"):
        assert "agent-icons" not in (STATIC / page).read_text(), page  # only the app shows avatars


def test_writes_carry_the_csrf_header() -> None:
    js = (STATIC / "app.js").read_text()
    assert "'X-Switchboard'" in js and "credentials: 'same-origin'" in js


def test_catchup_hint_for_commands_written_mid_message() -> None:
    js = (STATIC / "app.js").read_text()
    assert "CATCHUP_HINT" in js and "/catchup <agent> on <member>" in js
    assert r"(^|\s)\/(catchup|review)\b" in js  # only a mention inside plain text triggers it


def test_browser_confirm_alert_and_prompt_are_not_used() -> None:
    for p in files("js"):
        assert not re.search(r"\bwindow\.(?:confirm|alert|prompt)\s*\(", p.read_text()), p.name


def test_closed_rooms_ui() -> None:
    # §28: tabs are pruned (by name and by id), the Closed panel lists and reopens closed rooms,
    # and /close asks before it runs
    js = (STATIC / "app.js").read_text()
    assert "state.rooms.delete(" in js
    assert "/api/closed-rooms" in js
    guard = re.search(r"=== '/close' &&\s*!await confirmDialog\('Close '", js)
    assert guard, "the shared dialog must guard /close"
    assert "return false;" in js[guard.end() : guard.end() + 400]  # declining gives the text back
    html = (STATIC / "index.html").read_text()
    assert 'id="closed-panel"' in html and 'id="closed-rooms"' in html
    assert 'id="closed-body"' in html and 'id="empty-title"' in html


# Markdown (issue #19, #544): message text is untrusted, so there are exactly two places in all
# static JS that set a link target, both in md.js. mdLink() only runs after safeUrl() accepted an
# absolute http(s) URL. fileLink() sets only `/api/files/` plus 32 hex digits. No script may create
# an element that fetches or runs something (but the one script below that loads Mermaid), or
# reach for another HTML/URL sink.
def test_one_vetted_link_path() -> None:
    js = {p.name: p.read_text() for p in files("js")}
    sets = [(n, m.start()) for n, t in js.items() for m in re.finditer(r"\.href\s*=(?!=)", t)]
    assert [n for n, _ in sets] == ["md.js", "md.js"], sets  # the two assignments, both in md.js
    md = js["md.js"]
    fn = md[md.index("function mdLink(") :]
    fn = fn[: fn.index("\n  }\n") if "\n  }\n" in fn else 1200]
    assert "a.href = v.href;" in fn and "a.rel = 'noopener noreferrer nofollow';" in fn
    file_fn = md[md.index("function fileLink(") :]
    file_fn = file_fn[: file_fn.index("\n  }\n")]
    assert "a.href = '/api/files/' + id;" in file_fn
    assert "u.protocol === 'http:' || u.protocol === 'https:'" in md
    assert "new URL(" in md
    for n, t in js.items():
        if n == "whiteboard.js":
            # #671: one fixed opaque frame, approved by the maintainer; no other dynamic frame.
            assert t.count("document.createElement('iframe')") == 1
            assert "frame.setAttribute('sandbox', 'allow-scripts');" in t
            assert "frame.setAttribute('credentialless', '');" in t
            assert "frame.src = '/board';" in t and "allow-same-origin" not in t
            t = t.replace("document.createElement('iframe')", "fixedBoardFrame()")
        assert not re.search(
            r"createElement\(\s*['\"](img|iframe|object|embed|link|style|base|form|meta|svg)['\"]", t, re.I
        ), n
        assert not re.search(r"\.(srcdoc|srcset|action|formAction|innerText)\s*=(?!=)", t), n
        assert "setAttributeNS" not in t and "DOMParser" not in t and "createContextualFragment" not in t, n
        for ns in re.findall(r"createElementNS\(\s*['\"]([^'\"]+)", t):
            assert ns == "http://www.w3.org/2000/svg", n


# Mermaid diagrams (issue #57, DESIGN.md §33): the one script any static JS loads is the vendored
# Mermaid, from diagram.js, when someone first asks for a diagram. Exactly one script element and
# one src in all static JS, both in diagram.js, for one constant same-origin path. The file there
# is the release that was vetted, unmodified, and nothing else under static/ escapes this lint.
MERMAID = "vendor/mermaid/mermaid.min.js"
MERMAID_SHA256 = "581ed7d74bd9048d0e3a91363927d72ef22942d7722546b27f7cc29e35390eb8"  # 11.17.2's dist file
MERMAID_LICENSE_SHA256 = "ec9fb67dcb25eccc416ed56e1aab819222c805a2a4bfe4cb19e7556bf2ffde80"


def test_the_one_script_load_is_the_vendored_mermaid() -> None:
    js = {p.name: p.read_text() for p in files("js")}
    made = [n for n, t in js.items() for _ in re.finditer(r"createElement\(\s*['\"]script['\"]", t, re.I)]
    assert made == ["diagram.js"], made
    srcs = [(n, m.group(0)) for n, t in js.items() for m in re.finditer(r"\w*\.src\s*=(?!=)[^;\n]*", t)]
    assert srcs == [("diagram.js", "s.src = SRC"), ("whiteboard.js", "frame.src = '/board'")], srcs
    d = js["diagram.js"]
    assert d.count("const SRC = ") == 1 and f"const SRC = '/static/{MERMAID}';" in d
    # strict, no HTML labels, and a diagram can't loosen either (or restyle itself) from its own config
    assert "securityLevel: 'strict'" in d and "htmlLabels: false" in d and "secure: SECURE" in d
    secure = d[d.index("const SECURE = [") :]
    secure = secure[: secure.index("];")]
    for key in (
        "securityLevel",
        "htmlLabels",
        "flowchart",
        "journey",
        "theme",
        "themeVariables",
        "themeCSS",
        "fontFamily",
        "dompurifyConfig",
    ):
        assert f"'{key}'" in secure, key


def test_the_vendored_mermaid_is_the_vetted_release() -> None:
    nested = sorted(
        p.relative_to(STATIC).as_posix() for p in STATIC.rglob("*") if p.is_file() and p.parent != STATIC
    )
    assert nested == sorted(
        [
            "agents/NOTICE",
            *AGENT_ICONS,
            "calls/NOTICE",
            *CALL_LOGOS,
            "vendor/mermaid/LICENSE",
            MERMAID,
            *BOARD_ASSETS,
            *SPEECH_ASSETS,
        ]
    ), nested
    assert hashlib.sha256((STATIC / MERMAID).read_bytes()).hexdigest() == MERMAID_SHA256
    lic = STATIC / "vendor" / "mermaid" / "LICENSE"
    assert hashlib.sha256(lic.read_bytes()).hexdigest() == MERMAID_LICENSE_SHA256


# The speech engine (#1259, DESIGN.md §65): what Talk's worker runs. The hashes are npm's own files', from
# @huggingface/transformers 4.3.2 and onnxruntime-web 1.31.0-dev.20260914-8d85527a0.
SPEECH_ASSETS = {
    "vendor/speech/transformers.min.js": "8b5a3171f8876bab2b1820a7d65eb87628e3d30bb5ea85b9dd398e76eb34decb",
    "vendor/speech/ort-wasm-simd-threaded.mjs": (
        "c57ca56328877353a575e51bbca6f18450027d6c9bf2307a2cb2c41363b4de9f"
    ),
    "vendor/speech/ort-wasm-simd-threaded.wasm.gz": (
        "06ba057753da3847e4c24f02d91ab133455b0817c69a44993a9a53a2146df9e3"
    ),
    "vendor/speech/LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    "vendor/speech/NOTICE": "0c2532674ffb330bd46da9baff5a064d4a7764c30bffe3f255de16a606e5aa07",
}


def test_the_speech_engine_is_the_vetted_release() -> None:
    """Every file under ``vendor/speech`` is npm's, but for how it is kept: the ``.wasm`` is gzipped, and two
    names that speech doesn't use are changed (its NOTICE says which and why). Fails if any other byte
    changes, by an update or by hand."""
    for name, sha in SPEECH_ASSETS.items():
        data = (STATIC / name).read_bytes()
        if name.endswith(".gz"):
            data = gzip.decompress(data)
        elif name.endswith((".js", ".mjs")):
            assert data.count(b"/home/user") == 1, name
            data = data.replace(b"/home/user", b"/home/" + b"web_user")
            data = data.replace(b"Mistral3Unused", b"Mistral3" + b"ForConditionalGeneration")
        assert hashlib.sha256(data).hexdigest() == sha, name


def test_speech_never_uses_the_browsers_own_recognition_or_another_host() -> None:
    """The browser's built-in speech recognition may send the sound to its maker, so no script here uses it
    (§65.1), and the worker may load nothing but this broker's files. Fails if either is switched on."""
    js = {p.name: p.read_text() for p in files("js")}
    assert not [n for n, t in js.items() if re.search(r"SpeechRecognition", t)]
    worker = js["speech-worker.js"]
    assert "env.allowRemoteModels = false" in worker and "://" not in worker
    assert [n for n, t in js.items() if "new Worker(" in t] == ["talk.js"]
    assert "new Worker('/speech/worker.js', { type: 'module' })" in js["talk.js"]
    assert [n for n, t in js.items() if "getUserMedia(" in t] == ["talk.js"]


def test_markdown_loads_before_the_app() -> None:
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/md.js") < html.index("/static/app.js")
    assert html.index("/static/diagram.js") < html.index("/static/app.js")
    assert html.index("/static/pictures.js") < html.index("/static/app.js")
    assert "/static/md.js" not in (STATIC / "login.html").read_text()
    for page in ("login.html", "setup.html"):
        assert (
            "diagram.js" not in (STATIC / page).read_text() and "mermaid" not in (STATIC / page).read_text()
        )


# Passkeys (issue #41, DESIGN.md §31): the sign-in and claim pages load exactly two same-origin
# scripts, the shared WebAuthn helper first; the app loads it too. No page holds a token, and
# the helper is the one place that talks to navigator.credentials.
def test_the_passkey_pages_load_only_their_scripts() -> None:
    for page, own in (("login.html", "login.js"), ("setup.html", "setup.js")):
        html = (STATIC / page).read_text()
        scripts = re.findall(r'<script src="([^"]+)"', html)
        assert scripts == ["/static/webauthn.js", f"/static/{own}"], page
        assert "app.js" not in html and "md.js" not in html
    html = (STATIC / "index.html").read_text()
    assert html.index("/static/webauthn.js") < html.index("/static/app.js")
    js = {p.name: p.read_text() for p in files("js")}
    assert [n for n, t in js.items() if "navigator.credentials" in t] == ["webauthn.js"]
    assert "'X-Switchboard'" in js["webauthn.js"] and "credentials: 'same-origin'" in js["webauthn.js"]
    # the claim page reads the token after # and removes it from the address bar at once
    assert (
        "location.hash" in js["setup.js"]
        and "history.replaceState(null, '', location.pathname)" in js["setup.js"]
    )
    assert "setup#t=" not in "".join(js.values())


# #671, DESIGN §56.8: the approved sandbox build. Every byte, including fonts and notices, is pinned.
BOARD_ASSETS = {
    "vendor/board/Assistant-Bold-ZDZZ6JHA.woff2": (
        "e0cdd332ce039770e93ec44336b6db65f931940f42b0342aad35a06e7f991d29"
    ),
    "vendor/board/Assistant-Medium-DZ25RZU3.woff2": (
        "81a9f280ce6a790f20ca8cd521183caa430f1f7fdc0752c36ef1cc6dc828ac57"
    ),
    "vendor/board/Assistant-Regular-PLF2XOGW.woff2": (
        "76945f09225aae65bdbd204cb4ac40d4caa4ff67150e5074bab1a04d1b778fc3"
    ),
    "vendor/board/Assistant-SemiBold-CZ5MX6FK.woff2": (
        "bba47a7d1b185a4a2e0d265ec82aeac5dbc2dc9cb0f482a2ff57cbdfe4e5045d"
    ),
    "vendor/board/NOTICE": ("b11f806b215432e791d58ee72f2b89e36f5a3684d0f1b161eb1acecd0fb5dbc1"),
    "vendor/board/board.css": ("03c329f17085043b2602f5f121484d8f7944fd3c4d87d77d0c428043583a733b"),
    "vendor/board/board.js": ("1d7d81a140b431c61c92e806d11f4b114212124e40edeb65d1d0bf2936623088"),
    "vendor/board/chunks/chunk-75JZFLYL.js": (
        "c5863582ed60da3f54e232abf8544aee02efab2fa8c87525e95d0120d902750a"
    ),
    "vendor/board/chunks/chunk-75JZFLYL.js.LEGAL.txt": (
        "62544d6446f960ae3f37318b41d8e85566921a7777ae492da7ab72d45ca1af31"
    ),
    "vendor/board/chunks/chunk-IUWJPB4O.js": (
        "fe5e24252868ff71bd3c229af9f795f4b5110f9db260c57cda816a28074e9046"
    ),
    "vendor/board/chunks/chunk-MZNWZ7EF.js": (
        "877135e8c1db4a50db3a4d65e7f7de238b47864c9dfba6c2cf2f887ee57bf834"
    ),
    "vendor/board/chunks/chunk-OVS7G4IT.js": (
        "44e90e32371b5a5887ae9eecdb46c22a0229b463229e934a0096f6346e5ea8ef"
    ),
    "vendor/board/chunks/chunk-SLE4MROL.js": (
        "d46dc7ae7c2467b9d71968c5f62e2465fac5aeda8c1f538d5ea91665fbeba1b6"
    ),
    "vendor/board/chunks/chunk-TZMMNJ7R.js": (
        "9892c9ab5a080ddaecb754b9a5925cdaf80895f574210c9fe3df48711f80a5c0"
    ),
    "vendor/board/chunks/chunk-TZMMNJ7R.js.LEGAL.txt": (
        "7b826dafefdf12e44d1d201e45d1b30de5f5ca8889629bfe6622da9441711e7e"
    ),
    "vendor/board/chunks/chunk-UNHW6WMX.js": (
        "112f1fe3236902862e48f08c8eebce53be950dbc9e3a5936916e4e7e55ccb672"
    ),
    "vendor/board/chunks/chunk-UNHW6WMX.js.LEGAL.txt": (
        "9d6729d5b5efcd1497bc4ea02c55ae358dd16e192613e741a47418db53e0c61e"
    ),
    "vendor/board/chunks/chunk-XGT3HXM7.js": (
        "98493c79e7b44af7574873770b563b282a90a30b858c1d2cf4a65a0f7d91a7cc"
    ),
    "vendor/board/chunks/directory-open-01563666-FQJWSHTW.js": (
        "a1dcd4ed8ae5083cbc201d276c66461b5956139ea0ec697a2c6ce4da396ef22f"
    ),
    "vendor/board/chunks/directory-open-4ed118d0-DGZJFOA3.js": (
        "258599e3d97effbc55179ebf49d1bf046112fde932416c802ed7db4a2f665a7a"
    ),
    "vendor/board/chunks/disabled-3XZAYBYY.js": (
        "0824040e6f767389978a43f7e9d6a8e4238e025fa5c8c04880336d8f9e1fe0b5"
    ),
    "vendor/board/chunks/en-B4ZKOASM-MLL37ZVR.js": (
        "16b56342812cf86cb6a1560a7e5969047c0041509f8a21404ea6c76d11731dd1"
    ),
    "vendor/board/chunks/english-only-BX72CWX6.js": (
        "c6e17959fa41e4e36b5caed6c161afa71c2d252d2d63129235335368d44f91b1"
    ),
    "vendor/board/chunks/file-open-002ab408-J7AU7MQJ.js": (
        "357cc568d08486c25b676d63ce6800a304cbd504757e181131f412bdc0d6f539"
    ),
    "vendor/board/chunks/file-open-7c801643-LGNYAXV7.js": (
        "f2ccbabc8d46f7a1af925c4df4bafbf30ade5a0221b680c8365c9c54c18e9925"
    ),
    "vendor/board/chunks/file-save-3189631c-5QZV3JA6.js": (
        "d957af1d5c34e85e5dbc5990153c010aca1ac9f3878bd784ad99f46d849bc218"
    ),
    "vendor/board/chunks/file-save-745eba88-KZP6H6UF.js": (
        "974f609a4b4a89fb18bd0985bf165a6fabae8835bac81dae33d12291f67ea69b"
    ),
    "vendor/board/chunks/image-GAAHSSAO-367S3MIT.js": (
        "ad6b90616d6a364c7b44a8fb3ac27ac4d2e5dca8b8e97c5f36096394b03258b5"
    ),
    "vendor/board/chunks/image-blob-reduce.esm-3IKAQ76O.js": (
        "8af4fc5084769c9e6c8fe1a248f3ad851e098df9951cf35282bd2d800bda8d3c"
    ),
    "vendor/board/chunks/image-blob-reduce.esm-3IKAQ76O.js.LEGAL.txt": (
        "784af932cf9057a7b45ac984633342b2b59b0028cb6506d0e114355fb3a4c8d4"
    ),
    "vendor/board/chunks/kaa-6HZHGXH3-YLUURHJD.js": (
        "5c2a57a0d178b5f6d6530902cd9ff76830100e0fd51150ddbcdd4eb7dc413f5a"
    ),
    "vendor/board/chunks/kab-KAB-ZGHBKWFO-LH36JKGK.js": (
        "e000e9e5c1006cc70b9757efb60f9850f9406a79ae519a3355e8926c0ef3bcc2"
    ),
    "vendor/board/chunks/mermaid-HRO3OT2O.js": (
        "9315dd8b2df2566d6f713314a18d5cfcf2d3f78590e02c231f7473d34e9dd5d7"
    ),
    "vendor/board/chunks/percentages-BXMCSKIN-7UK4C4N2.js": (
        "2db425a73c90a943302f9656bbd6b7124705e252751267af4f22d5969083be40"
    ),
    "vendor/board/chunks/pica-UWMOMIRA.js": (
        "196412bb24ed54790c30301b251135990d6f2db4b433e97b618b1af34e99e86f"
    ),
    "vendor/board/chunks/pica-UWMOMIRA.js.LEGAL.txt": (
        "65f20b75bfa40cf26749e8adb218d4f3e5befd4be7d3d8af5b4ff8f1fe683fbd"
    ),
    "vendor/board/chunks/roundRect-Y4GD6IDO.js": (
        "9be43f9137fc3bf967dd9450c578d270d94d31a8b3454e0faf9a99cb07f4711a"
    ),
    "vendor/board/chunks/subset-shared.chunk-54RKO5SQ.js": (
        "70597089eb5adb3ec942c144f71b51aab5d2803f4b744b08db47e56e478d9454"
    ),
    "vendor/board/chunks/subset-worker.chunk-IOD4ZCXI.js": (
        "3d4b2a2322dd38e891f9566f8961586a7c604c59580865474d041d89a046b91d"
    ),
    "vendor/board/fonts/Assistant/Assistant-Bold.woff2": (
        "e0cdd332ce039770e93ec44336b6db65f931940f42b0342aad35a06e7f991d29"
    ),
    "vendor/board/fonts/Assistant/Assistant-Medium.woff2": (
        "81a9f280ce6a790f20ca8cd521183caa430f1f7fdc0752c36ef1cc6dc828ac57"
    ),
    "vendor/board/fonts/Assistant/Assistant-Regular.woff2": (
        "76945f09225aae65bdbd204cb4ac40d4caa4ff67150e5074bab1a04d1b778fc3"
    ),
    "vendor/board/fonts/Assistant/Assistant-SemiBold.woff2": (
        "bba47a7d1b185a4a2e0d265ec82aeac5dbc2dc9cb0f482a2ff57cbdfe4e5045d"
    ),
    "vendor/board/fonts/Cascadia/CascadiaCode-Regular.woff2": (
        "5bce041e0fcce617e35efbc335b1372d27a84acb65fb464c65ff80ab3424a885"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-349fac6ca4700ffec595a7150a0d1e1d.woff2": (
        "a0637cff365c7344d2f7a15905a1f74dceaf56b5ac2ff913d150358bed6921f0"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-3f2c5db56cc93c5a6873b1361d730c16.woff2": (
        "18ea9be1dd6b5a67b057f44eba8e34cb290f88308c272bcf35c79c1a220d0d7b"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-41b173a47b57366892116a575a43e2b6.woff2": (
        "c96649a5f96e2faa9143ee94e5b590b5afb08092f8d67c67f09cef332d66e4a7"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-623ccf21b21ef6b3a0d87738f77eb071.woff2": (
        "b004007be100261e58188cf8a0f7e850e997702f35d57110915995cd880e49f1"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-a88b72a24fb54c9f94e3b5fdaa7481c9.woff2": (
        "e4423b318e11432aff2e6e865e300b7ca270f92321a3f56632268fede01c1b48"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-b9dcf9d2e50a1eaf42fc664b50a3fd0d.woff2": (
        "b424d16da4398be3e9852857a54ff70e043c8e2ec5c4444dbf7f88d7469b9859"
    ),
    "vendor/board/fonts/Excalifont/Excalifont-Regular-be310b9bcd4f1a43f571c46df7809174.woff2": (
        "4fb8ad69be9aeac5664d99e5aa3a68a27ea40c98943b80387f7cd55c034fcc93"
    ),
    "vendor/board/fonts/Virgil/Virgil-Regular.woff2": (
        "2279cf7daf1c42a3a53b2c1437ad72f0050efb67ac263e0245f67612fd766714"
    ),
}


def test_board_assets_are_exactly_the_reviewed_bytes_with_notices() -> None:
    for name, digest in BOARD_ASSETS.items():
        assert hashlib.sha256((STATIC / name).read_bytes()).hexdigest() == digest, name
    notice = (STATIC / "vendor/board/NOTICE").read_text()
    assert "MIT License" in notice and "SIL OPEN FONT LICENSE" in notice
    assert "Excalidraw 0.18.1" in notice and "bytes" in notice
    for file in (STATIC / "vendor/board").rglob("*.js"):
        text = file.read_text()
        assert "https://esm.sh/" not in text


def test_the_board_marks_itself_dirty_on_a_key_in_the_capture_phase() -> None:
    """Escape commits an open text inside Excalidraw's own key handler, which runs before a bubble-phase
    listener on the document. A frame that marked itself dirty only in the bubble phase saw that change
    while still clean, when a flush had just gone out, and never sent it: the author's tab kept the secret
    the broker had cut out (#933). Fails if `scripts/board/frame.jsx` or the committed `board.js` built
    from it registers the dirty-marking keydown listener without capture."""
    source = (STATIC.parents[3] / "scripts" / "board" / "frame.jsx").read_text()
    listeners = re.findall(r"addEventListener\('keydown', \(\) => \{ dirty = true; \}(, true)?\);", source)
    assert listeners == [", true"], listeners
    bundle = (STATIC / "vendor/board/board.js").read_text()
    pointer = re.search(r'addEventListener\("pointerdown",\(\)=>\{\w+=!0,(\w+)=!0\}\)', bundle)
    assert pointer is not None, "the frame's pointerdown listener, which names the dirty flag"
    dirty = re.escape(pointer.group(1))
    bundled = re.findall(r'addEventListener\("keydown",\(\)=>\{' + dirty + r"=!0\}(,!0)?\)", bundle)
    assert bundled == [",!0"], bundled


def test_the_board_frame_keeps_what_it_sent_until_a_copy_shows_it() -> None:
    """The frame holds back, per element, a copy of the board that is older than what it already sent and has
    not seen come back (#937), and a whole board from the broker (what a refused write is answered with, #893)
    clears that. So the app's `elements` message must say whether it is a whole board, as a boolean, and the
    frame ignores one that does not. Fails if `scripts/board/frame.jsx` or the committed `board.js` records
    nothing when it sends, takes an `elements` message without a boolean `full`, does not clear on a whole
    board, or if the app sends the message without `full`. The behavior is `tests/e2e/test_board_ui.py`'s."""
    source = (STATIC.parents[3] / "scripts" / "board" / "frame.jsx").read_text()
    assert "sent.set(e.id, e.version)" in source
    # sent only once posted (#1103): the marking comes after the post
    assert source.index("post('change', { elements: changed })") < source.index("sent.set(e.id, e.version)")
    assert "typeof m.full !== 'boolean'" in source
    assert "if (m.full) sent.clear();" in source
    bundle = (STATIC / "vendor/board/board.js").read_text()
    # the minifier's names change with every build, so the bundle is read with a pattern, not a name
    recorded = re.search(r"\b(\w+)\.set\((\w+)\.id,\2\.version\)\}\)", bundle)
    assert recorded is not None, "the frame records the version of each element it sends"
    assert re.search(r'typeof \w+\.full!="boolean"', bundle)
    assert re.search(r"if\(\w+\.full\)" + re.escape(recorded.group(1)) + r"\.clear\(\);", bundle)
    app = (STATIC / "whiteboard.js").read_text()
    assert "post('elements', { elements: kept, full: full === true })" in app
    # what the page could not send while its socket was down stays on screen and goes out again (#1103)
    # whether or not the pane is open, and again from open and ready; leaving the room drops them
    assert "flushHeld(room);" in app and "flushHeld(current);" in app
    assert "forget(room) { unsent.delete(room); }" in app


def test_the_board_ships_none_of_excalidraw_coms_service_settings() -> None:
    """Excalidraw's dist carries excalidraw.com's own Firebase browser config and service addresses. The
    board uses none of them, and GitHub's secret scanning flagged the Google API key in it, so the build
    empties them. Fails if a rebuild brings back the key, the Firebase project, the collaboration, AI or
    share address, or the Plus export key."""
    google_api_key = re.compile(r"AIza[0-9A-Za-z_-]{35}")
    for file in (STATIC / "vendor/board").rglob("*"):
        if not file.is_file() or file.suffix in (".woff", ".woff2"):
            continue
        text = file.read_text()
        has_key = google_api_key.search(text) is not None  # a bool, so a failure never prints the key
        assert not has_key, file.name
        for setting in (
            "firebase",
            "oss-collab.",
            "oss-ai.",
            "json.excalidraw.com",
            "MIIBIjANBgkqhkiG9w0BAQEF",
        ):
            assert setting not in text, (file.name, setting)
