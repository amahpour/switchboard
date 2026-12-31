"""The web UI, run for real: md.js and app.js in node against a fake DOM, fetch and WebSocket
(tests/web_app_harness.js). Closing, reopening, re-creating and deleting rooms (DESIGN.md
§28.4) must never leave a room unsubscribed, stale or silent, nor lose the /close reply.
The native UI (#19, DESIGN.md §29): Markdown bodies with inert links, grouped rows, warn
rows, the Members flags, the header chips, the Inspector, the palette and @mentions, and
the first-run form. Skipped where node is missing, except under SWITCHBOARD_REQUIRE_NODE=1
(CI), where that fails."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import node_for_tests

HARNESS = Path(__file__).resolve().parents[1] / "web_app_harness.js"
NODE, pytestmark = node_for_tests()  # a skip without node; a failure under SWITCHBOARD_REQUIRE_NODE=1

CLOSE_REPLY = (
    "closed #build: 2 agent(s) removed (1 on fpga-pi); history kept."
    " The name is free again; reopen this room from Closed rooms in the web UI"
)
GONE = "#build is no longer open (closed or deleted); Closed rooms can reopen a closed room"


def run(scenario: str) -> dict[str, Any]:
    assert NODE is not None
    r = subprocess.run([NODE, str(HARNESS), scenario], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def texts(out: dict[str, Any]) -> list[str]:
    """The log lines without their [hh:mm:ss] stamp."""
    return [line.split("] ", 1)[1] if line.startswith("[") else line for line in out["log"]]


def hello_rooms(out: dict[str, Any]) -> list[list[str]]:
    return [h["rooms"] for h in out["hellos"]]


def test_only_a_confirmed_fix_gets_the_check_on_its_board_card() -> None:
    """#427: the check marks a fix that someone has confirmed (its raiser, or a person), so it means
    done. A fix still waiting for confirmation and every other state (raised, being fixed,
    contested, dropped, deferred, an open or answered question) have none, and a live frame that
    confirms a fix adds it to that card alone."""
    out = run("review_confirmed_check")
    assert out["cards"] == 10  # every card was drawn, so a missing check is the check's absence
    assert out["before"] == ["F1", "F2"]
    assert out["after"] == ["F1", "F2", "F3"]


def test_the_page_names_an_agents_owner_by_the_number_of_people() -> None:
    """#496: Members says "Owner: alice" under an agent only once the people frame names more than
    one person, and takes it away when the second leaves; a desktop broker, which sends no people
    frame, never shows it. The Inspector names the owner and the device whatever the number, and an
    agent whose owner the broker left null shows no owner line and no empty "Owner:". Fails if the
    line shows for one person, is not drawn when a second arrives, or is drawn for a null owner."""
    out = run("member_owner")
    assert out["desktop"] == [] and out["one"] == []
    assert out["two"] == ["Owner: alice", "Owner: bob"]  # devin-1 has none
    assert out["back"] == []
    assert out["inspector"] == {
        "alice": ["Owner: alice · device dev-0"],
        "bob": ["Owner: bob · device dev-1"],
        "none": [],
    }


def test_the_call_is_a_member_with_details_and_an_end_button_only_when_the_broker_allows_it() -> None:
    """#623: a room frame with an open call adds a Calls row after the agents, counted in Members, with the
    platform's logo (its class, h-zoom, which style.css puts the file on; no glyph drawn) in the bar too; the
    row opens the details in the Inspector's pane, and End this call is there only when the broker's answer
    for this viewer says they may end it, sending the command a person types. A frame that takes the call
    away closes the details and the group; a hosted call with no platform is "Call" with the generic drawing
    and no logo; a platform the page does not know shows nothing. Fails if the group is drawn for no call,
    a logo has a drawing over it, End this call is shown whatever the answer, or the details outlive the
    call."""
    out = run("call_member")
    assert out["before"] == {
        "title": "",
        "hidden": True,
        "count": "5",
    }  # no call: no group, four agents and you
    row = out["row"]
    assert row["title"] == "Calls (1)" and row["count"] == "6"  # the call is counted
    assert row["name"] == "Zoom callLive \u00b7 alice-laptop" and row["logo"] == 1 and row["mark"] == 1
    assert row["glyph"] == 0 and row["markGlyph"] == 0  # a logo is the tile's background, nothing drawn on it
    assert row["bar"].startswith("Transcribing a call (Zoom) \u00b7 on\u00a0alice-laptop")
    details = out["details"]
    assert (
        details["inspecting"] is True and details["pos"] == "Call 1 of 1" and details["name"] == "Zoom call"
    )
    assert re.search(r"Live since \d\d:\d\d \u00b7 transcribing", details["text"])
    for want in (
        "hosted bot",
        "Hosted onalice-laptop",
        "Started byalice",
        "Key fingerprint7f3a\u00b791c2",
        "Modellarge-v3-turbo",
        "Lines sent3",
        "VoiceOff",
    ):
        assert want in details["text"], want
    assert details["end"] is False  # the broker said this viewer may not
    assert out["mayEnd"]["end"] is True and "Only alice and an admin see this" in out["mayEnd"]["note"][0]
    assert out["commands"] == ["/meeting leave"]
    assert out["gone"] == {"inspecting": False, "hidden": True, "rows": 0, "count": "5", "bar": True}
    assert out["unknown"] == {"name": "CallJoining\u2026 \u00b7 alice-laptop", "generic": 1, "logo": 0}
    assert out["webex"] == {"rows": 0, "hidden": True}


def test_every_rooms_frame_subscribes_the_tabs_again() -> None:
    # a close dropped this page's subscription; the reopen (same id) landed before the listing
    out = run("rooms_frame_hellos_again")
    assert out["tabs"] == ["#build"] and hello_rooms(out) == [["#build"]]


def test_a_page_with_more_rooms_than_one_hello_may_name_says_hello_in_batches() -> None:
    """The broker refuses a hello that names more than 64 rooms (web.py's WS_MAX_ROOMS) and closes
    the socket, so a page with 65 rooms never stayed connected: it reconnected forever, and the
    e2e suite, whose one world holds a room per test when it runs serially, went red once it passed
    64. The page sends batches of at most 64, together naming every room once. Fails if one hello
    names them all."""
    out = run("hello_batches_many_rooms")
    assert out["sizes"] == [64, 6]
    assert out["all"] == out["names"]  # every room, once, in order


def test_a_failed_resync_on_open_still_subscribes_the_tabs() -> None:
    out = run("resync_fails_on_open")
    assert out["tabs"] == ["#build"] and hello_rooms(out) == [["#build"]]


@pytest.mark.parametrize(
    "scenario", ["close_reply_frame_late", "close_reply_frame_first", "close_reply_last_room"]
)
def test_the_close_reply_stays_on_screen(scenario: str) -> None:
    out = run(scenario)
    assert not out["logHidden"]
    assert texts(out) == [GONE, "/close" + CLOSE_REPLY]
    assert out["tabs"] == ([] if scenario == "close_reply_last_room" else ["#ops"])


@pytest.mark.parametrize("scenario", ["replaced_active_room", "reused_id_room"])
def test_a_replaced_active_room_is_pruned_with_a_notice(scenario: str) -> None:
    # closed and re-created (another id), or deleted and re-created with its id reused
    # (another created_at): the old history goes, the notice says so, and the new room is
    # read from its start (no `after`)
    out = run(scenario)
    assert texts(out) == [GONE]
    assert out["tabs"] == ["#build"] and out["title"] == "switchboard — #build"
    assert out["hellos"] == [{"t": "hello", "rooms": ["#build"], "after": {}}]


def test_room_badges_count_only_what_is_addressed_to_you() -> None:
    """Issue #109: the red badge, the rooms toggle badge and the title count only follow an
    @mention or a reply to your own message; other agent chatter gets a quiet dot instead, with
    no number, and opening the room clears both. Issue #138: an @humans counts too, from an agent
    or another person, but not alice's own."""
    out = run("room_badges_addressed_vs_quiet")

    quiet = out["quiet"]
    assert quiet["tab"]["badge"] is None
    assert quiet["tab"]["quietDot"] == {"label": "new activity"}
    assert quiet["title"] == "switchboard — #build"  # nothing addressed to alice: no count
    assert quiet["roomsBadge"] == {"text": "0", "hidden": True}

    mentioned = out["mentioned"]
    assert mentioned["tab"]["badge"] == {"text": "1", "label": "1 message for you"}
    assert mentioned["tab"]["quietDot"] is None  # the red badge replaces the quiet dot
    assert mentioned["title"] == "(1) switchboard — #build"
    assert mentioned["roomsBadge"] == {"text": "1", "hidden": False}

    replied = out["replied"]
    assert replied["tab"]["badge"] == {"text": "2", "label": "2 messages for you"}
    assert replied["title"] == "(2) switchboard — #build"
    assert replied["roomsBadge"] == {"text": "2", "hidden": False}

    # one agent replying to another agent's message is not "addressed to you"
    replied_other = out["repliedOther"]
    assert replied_other["tab"]["badge"] == {"text": "2", "label": "2 messages for you"}
    assert replied_other["roomsBadge"] == {"text": "2", "hidden": False}

    # an agent's own @humans counts too (issue #138), the same as an @mention
    humans = out["humans"]
    assert humans["tab"]["badge"] == {"text": "3", "label": "3 messages for you"}
    assert humans["title"] == "(3) switchboard — #build"
    assert humans["roomsBadge"] == {"text": "3", "hidden": False}

    # so does another person's @humans (bob's, on a hosted broker); alice's own doesn't
    assert out["personHumans"]["tab"]["badge"] == {"text": "4", "label": "4 messages for you"}
    assert out["personHumans"]["roomsBadge"] == {"text": "4", "hidden": False}
    assert out["ownHumans"]["tab"]["badge"] == {"text": "4", "label": "4 messages for you"}
    assert out["ownHumans"]["roomsBadge"] == {"text": "4", "hidden": False}

    opened = out["opened"]
    assert opened["tab"] == {"badge": None, "quietDot": None}
    assert opened["title"] == "switchboard — #ops"
    assert opened["roomsBadge"] == {"text": "0", "hidden": True}


# ------------------------------------------------------------------ the native UI (#19)


def classes(row: dict[str, Any]) -> set[str]:
    return set(row["cls"].split())


def chat_rows(out: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in out["rows"] if "k-chat" in classes(r)]


def test_markdown_renders_and_raw_html_and_bad_links_stay_inert() -> None:
    out = run("markdown_in_log")
    assert out["strong"] == ["hi"]
    # the non-http(s) link is text with a "link blocked" pill: no anchor, no href anywhere
    assert out["anchors"] == 0 and out["hrefs"] == 0 and out["blocked"] == 1
    assert len(out["bodyText"]) == 1 and "<b>x</b>" in out["bodyText"][0]


def test_a_quick_second_message_is_a_continuation_row() -> None:
    rows = chat_rows(run("grouped_continuation"))
    assert [("cont" in classes(r)) for r in rows] == [False, True, False, False]
    assert rows[1]["text"].endswith("second") and "claude-1" not in rows[1]["text"]  # no repeated header
    assert "has-reply" in classes(rows[3]) and "first" in rows[3]["text"]  # the parent's first line


def row_by_id(rows: list[dict[str, Any]], mid: str) -> dict[str, Any]:
    found = [r for r in rows if r["id"] == mid]
    assert found, (mid, rows)
    return found[0]


def test_focus_mode_collapses_agent_chat_not_addressed_to_you() -> None:
    """Issue #99: Focus collapses an agent chat message to one line unless it's addressed to
    alice (the same addressedToMe check behind the room badges, #109: an @mention or a reply to
    her own message). Her own messages never collapse, whether Focus is on or off. A click
    expands only the row clicked, and turning Focus off rebuilds every row back to normal.
    Issue #138: an agent's own @humans is addressed to her too, so it never collapses either."""
    out = run("focus_mode_collapsing")

    # Focus starts off: nothing is marked collapsible yet, even an agent message that would be
    before = out["before"]
    assert not any("collapsible" in classes(r) for r in before)

    on = out["on"]
    assert on["pressed"] == "true"
    rows = on["rows"]
    assert "collapsible" not in classes(row_by_id(rows, "9"))  # alice's own message
    assert "collapsible" not in classes(row_by_id(rows, "10"))  # a reply to alice: addressed
    assert "collapsible" not in classes(row_by_id(rows, "11"))  # an @alice mention: addressed
    assert "collapsible" in classes(row_by_id(rows, "12"))  # not addressed to alice: collapses
    assert "collapsible" in classes(row_by_id(rows, "13"))  # a reply to claude-1, not alice
    assert "collapsible" not in classes(row_by_id(rows, "14"))  # alice's own message
    assert "collapsible" not in classes(row_by_id(rows, "15"))  # claude-1's own @humans: addressed
    assert "mention" in classes(row_by_id(rows, "15"))
    assert "mention" not in classes(row_by_id(rows, "16"))  # alice's own @humans isn't to herself

    # the collapsed line reads "sender, first line of text", with no Markdown rendering
    assert out["expanded"]["summaryText"] == "devin-1nothing unusual here"

    # clicking the collapsed line expands only that row
    expanded_rows = out["expanded"]["rows"]
    assert "expanded" in classes(row_by_id(expanded_rows, "12"))
    assert "expanded" not in classes(row_by_id(expanded_rows, "13"))

    # Focus off rebuilds every row back to normal
    off = out["off"]
    assert off["pressed"] == "false"
    assert not any("collapsible" in classes(r) for r in off["rows"])


def test_a_warn_notice_is_a_red_alert_row() -> None:
    rows = [r for r in run("warn_notice")["rows"] if "k-notice" in classes(r)]
    assert "warn" in classes(rows[0]) and rows[0]["role"] == "alert"
    assert rows[0]["text"] == "loop guard: 30 agent messages in a row; #build paused"  # no *** prefix
    assert "warn" not in classes(rows[1]) and rows[1]["role"] == "note"


def test_the_members_list_keeps_every_flag() -> None:
    out = run("member_flags")
    b = out["buddies"]
    assert "Approvals off" not in b and "Parked — needs a poke" in b and "its turn ended without wait()" in b
    # the tier box is not in the row any more (#1168): the Inspector has it
    assert "@fpga-pi" in b and "claude:https" not in b and "codex:https" not in b and "devin:https" not in b
    assert "2 queued" in b and "1 in flight" in b
    assert out["agentsTitle"] == "Agents (4)" and out["roomSub"] == "alice and 4 agents"
    assert not out["approvalsHidden"] and out["approvals"] == "Approvals off: codex-1"
    assert out["alert"] == "2"  # codex-1 (approvals off) and devin-1 (parked)
    assert out["roomEmptyHidden"]


def test_a_cloud_agent_is_never_parked_in_members_and_a_claude_code_connector_shows_as_claude_code() -> None:
    """Members says a cloud agent's waiting messages as a neutral "N unread" line, never "Parked" or "needs a
    poke", warns (only then) when its routine wake stopped, and shows a connection whose client is Claude
    Code's as Claude Code, with the reported client in the Inspector (#1083). Its tile stays the cloud tile
    (#1072: nothing an agent sends picks its avatar). Fails if the page words it as a poke, if the stopped
    wake is silent, if the label stays "Cloud agent", if ``shown_as`` reaches the tile, or if the Client row
    reads the members frame instead of the detail."""
    out = run("cloud_members")
    rows = out["rows"]
    assert "2 unread: it reads when you ask it to" in rows["pull-1"] and "Cloud agent" in rows["pull-1"]
    assert "1 unread: its routine wakes it" in rows["wake-1"]
    assert "1 unread: its routine wake stopped" in rows["broken-1"]
    assert "Routine wake stopped" in rows["broken-1"]
    assert "Routine wake stopped" not in rows["wake-1"]
    assert "Claude Code" in rows["cc-1"] and "Cloud agent" not in rows["cc-1"]
    assert "poke" not in out["buddies"] and "Parked" not in out["buddies"]
    assert out["avatars"].count(":h-claude") == 0 and out["avatars"].count("CL:h-cloud") == 4, out["avatars"]
    assert "Client" in out["inspector"] and "claude-code 2.1.0" in out["inspector"]
    assert "Claude Code" in out["inspector"] and "Cloud agent" not in out["inspector"]


def test_approvals_chip_counts_bypass_and_unknown_without_listing_many_names() -> None:
    out = run("approvals_chip_cases")
    assert out == {
        "one": "Approvals off: codex-1",
        "many": "Approvals off for 3 agents",
        "mixed": "4 agents may act without asking",
        "mixedTip": (
            "Approvals off: claude-1, codex-1; Unknown: devin-1, bench@fpga-pi."
            " Unknown agents may run commands and edit files without asking."
        ),
    }


def test_approval_flags_explain_the_risk_without_extra_member_rows() -> None:
    out = run("member_flag_tooltips")
    assert out["warnings"] == 0
    assert out["flags"] == [
        {
            "role": "button",
            "tabindex": "0",
            "label": "Approvals off: this agent can run commands and edit files without asking.",
        },
        {
            "role": "button",
            "tabindex": "0",
            "label": "Approval mode unknown: this agent may run commands and edit files without asking.",
        },
    ]


def test_unknown_approval_mode_says_the_agent_may_act_without_asking() -> None:
    out = run("unknown_approval_mode")
    assert "Approval mode unknown" not in out["row"]
    assert (
        out["flagLabel"]
        == "Approval mode unknown: this agent may run commands and edit files without asking."
    )
    assert "Unknown: codex-1" in out["chipTip"]
    assert "may run commands and edit files without asking" in out["chipTip"]
    assert "It may run commands and edit files without asking" in out["inspector"]


def test_a_cloud_agents_approval_warning_says_who_decides() -> None:
    """#1086: Members' tip and the Inspector say who decides for each kind of cloud agent (a routine's runs
    are in auto mode; any other one's own settings decide), and the mode stays unknown, treated like
    approvals off. Fails if either kind still gets the generic "may run commands" text, if the two kinds
    swap, or if the warning loses its "Treat it like approvals off"."""
    out = run("cloud_approval_text")
    auto = "Its runs are in auto mode: a classifier, not a person, approves each action."
    own = (
        "Its own settings decide whether it asks you: Claude's connector settings,"
        " or its Claude Code session's mode. switchboard can't see them."
    )
    assert out["wake-1"]["flag"] == "Approval mode unknown: " + auto
    assert out["pull-1"]["flag"] == "Approval mode unknown: " + own
    assert auto in out["wake-1"]["inspector"] and own not in out["wake-1"]["inspector"]
    assert own in out["pull-1"]["inspector"] and auto not in out["pull-1"]["inspector"]
    for name in ("wake-1", "pull-1"):
        assert "Approval mode unknown" in out[name]["inspector"]
        assert "Treat it like approvals off" in out[name]["inspector"]
        assert "may run commands and edit files" not in out[name]["inspector"]


def test_the_status_chips_show_paused_and_each_limit_only_while_it_is_on() -> None:
    """#965: a hop limit or a wake budget of 0 is no limit, so its chip is hidden (no "loop guard off"
    warning, no Budget 0/0); a limit that is set shows its chip, and a chip comes back when the limit does.
    Fails if a limit of 0 still draws a chip or keeps the danger fill of the budget it replaced."""
    out = run("status_chips")
    f = out["first"]
    assert f["state"] == "Paused" and f["stateBad"]
    assert f["hopsHidden"] and "loop guard" not in f["hops"]  # hop limit 0: no chip
    assert f["budget"] == "Budget0/60" and f["budgetBad"]
    assert not f["pausedHidden"] and "#build is paused (loop guard)" in f["paused"]
    assert f["pauseLabel"] == "Resume room"
    s = out["second"]
    assert s["state"] == "Running" and s["hops"] == "Hops3/30" and not s["hopsHidden"]
    assert s["budget"] == "Budget47/60" and s["fill"] == "meter-fill w8"
    assert s["pausedHidden"] and s["pauseLabel"] == "Pause room"
    none = out["none"]
    assert none["hopsHidden"] and none["hops"] == "" and none["budgetHidden"] and none["budget"] == ""
    assert not none["budgetBad"] and none["budgetTitle"] == ""


def test_an_empty_room_shows_how_to_join() -> None:
    out = run("room_empty_hint")
    assert out["before"] == {"hidden": False, "line": "join switchboard room #build"}
    assert out["after"] is True


def test_the_inspector_shows_the_member_detail_and_closes_when_it_leaves() -> None:
    out = run("inspector")
    # at once, from member_dict; the detail is still loading
    assert (
        out["early"]["inspecting"] and "codex-1" in out["early"]["body"] and "loading" in out["early"]["body"]
    )
    assert "Approvals off" in out["early"]["body"] and out["sel"] == ["codex-1"]
    # codex-1's late answer (held) never replaced devin-1's view
    assert out["devin"].startswith("DVdevin-1") and "a test session" in out["devin"]
    assert (
        "read #build and go back to wait()" in out["devin"] and "codex" not in out["devin"].split("Catch")[0]
    )
    c = out["codex"]["body"]
    assert "It runs commands and edits files without asking" in c
    assert "anything it reads (tool output, web pages, room messages) can make it act on its own" in c
    assert out["codex"]["pos"] == "Agent 2 of 4"
    assert (
        "3f2a…c91e" in c
        and "said" in c
        and "please review parse_port" in c
        and "message #999 (not loaded)" in c
    )
    assert "Turn start inbox: 2 from claude-1, bench@fpga-pi" in c and "Passed called pass()" in c
    # commands take bare names; the label keeps the host
    assert "/catchup codex-1 on bench" in c and "bench@fpga-pi’s work" in c and "bench@fpga-pi on" not in c
    # it left: back to Members, and the log says so
    assert out["after"] == {"inspecting": False, "membersOff": False}
    assert texts(out)[-1] == "codex-1 left #build"


def test_the_inspector_actions_use_the_command_path() -> None:
    out = run("inspector_actions")
    assert out["commands"] == ["/hold claude-1", "/remove claude-1"]
    assert out["confirmShown"]
    assert not out["inspecting"]
    assert texts(out) == ["/holdok", "/removeok"]


def test_a_catchup_entry_keeps_the_draft_and_gives_it_back_after_the_command() -> None:
    out = run("catchup_keeps_the_draft")
    assert out["filled"] == "/catchup claude-1"
    assert out["refilled"] == '/catchup claude-1 on ""'
    assert out["commands"] == ['/catchup claude-1 on ""']
    assert out["afterSend"] == "half-written note to codex-1"  # the draft is back
    assert out["said"] == ["hello"] and out["afterPlain"] == ""
    assert "Your draft is kept: it comes back after this command is sent (or press Esc)." in texts(out)


def test_a_typed_remove_asks_first_and_declining_gives_the_text_back() -> None:
    out = run("remove_typed_declined")
    assert out["commands"] == [] and out["input"] == "/remove codex-1"
    assert out["title"] == "Remove codex-1 from #build?" and out["action"] == "Remove"


def test_a_typed_remove_of_an_agent_that_is_not_connected_says_every_room() -> None:
    """A typed /remove of a not-connected agent ends its whole session (§49.14, #1181 F4), so its dialog says
    every room, as the Inspector's does; a connected one's says this room. Fails if the typed command's
    dialog promises this room only for an agent that will leave every room."""
    out = run("remove_typed_not_connected")
    assert out["commands"] == []
    assert out["notConnected"]["title"] == "Remove @Codex-1?"
    assert "leaves every room it is in" in out["notConnected"]["body"]
    assert out["connected"]["title"] == "Remove claude-1 from #build?"
    assert "leaves this room" in out["connected"]["body"]


def test_the_palette_and_mentions_complete_without_sending() -> None:
    out = run("palette_and_mentions")
    assert not out["all"]["hidden"] and len(out["all"]["items"]) == 21
    assert "/rename" in out["all"]["items"]
    assert "/meeting" in out["all"]["items"]  # transcribe a call in this room (#573)
    assert "/wake" in out["all"]["items"]  # wake an agent past the hold on chatter (#137)
    assert "/quiet" in out["all"]["items"] and "/unquiet" in out["all"]["items"]  # #548
    assert "/review" in out["all"]["items"]  # a person starts a review board (#248)
    assert out["ho"] == ["/hops", "/hold"] and out["active"] == "pal-hold"
    assert out["completed"] == {"value": "/hold ", "hidden": True}
    assert out["slashText"]  # //text never opens the palette
    assert out["men"] == ["codex-1"] and out["mention"] == {"value": "hi @codex-1 ", "hidden": True}
    assert out["esc"] == {"value": "/wh", "hidden": True}
    assert out["commands"] == [] and out["said"] == []


def test_mention_popover_refreshes_when_members_arrive_after_typing() -> None:
    """#505: a late members frame adds matching agents to either @ or @skill without a keystroke."""
    out = run("mention_members_arrive_after_typing")
    for query in ("@", "@skill"):
        assert out[query] == {"before": 0, "after": 1, "visible": True, "input": query}
    assert out["dismissed"] == 0  # Esc before the frame must not reopen the list


def test_mention_popover_matches_any_part_of_a_name() -> None:
    """Issue #112: @skill must find darius-skills-agent (a word prefix), not just a name that
    starts with "skill"; the match is case-insensitive; a prefix match ranks above a mid-name
    one even when the mid-name match is online and the prefix match isn't; and the matched part
    is its own node, not plain text baked into the name."""
    out = run("mention_match_anywhere")
    assert out["skill"] == {"options": ["men-darius-skills-agent"], "hits": ["skill"]}
    assert out["skillCased"] == ["men-darius-skills-agent"]  # "@Skill" behaves like "@skill"
    assert out["owner"] == ["men-mr-owner-2"]  # another word prefix, split on "-"
    assert out["substring"] == ["men-eval-reviewer-resumed"]  # "esumed" is inside "resumed" only
    assert out["rev"] == ["men-rev-helper", "men-eval-reviewer-resumed"]  # prefix before word prefix
    assert out["call"] == ["men-xb-call-alpha", "men-xa-call-beta"]  # a tie: online lists first


def test_the_composer_highlights_only_known_mentions() -> None:
    """Issue #110: #input-mirror wraps @claude-1 (an active member) and @alice (the signed-in
    human) in their own .mention-hl span, the same names delivery.rules.parse_mentions would
    match, while @nope-one (nobody by that name) stays plain text with no style of its own; and
    @codex-1, picked from the @ popover rather than typed, is highlighted too. Issue #111:
    @everyone and @here highlight the same way, unconditionally -- the composer is always a
    person's, so there's no "plain text from an agent" case to tell apart here -- while @all
    (reserved, but not a broadcast keyword) stays plain, like any other unknown name. Issue
    #138: @humans highlights too, for the same reason (both a person's and an agent's @humans
    are real, so the composer never needs to tell them apart either)."""
    out = run("mention_highlight_in_composer")
    assert out["typed"]["text"] == "ask @claude-1 and @nope-one, cc @alice"
    assert out["typed"]["hl"] == ["@claude-1", "@alice"]
    assert out["picked"]["value"] == "hi @codex-1 " and out["picked"]["hl"] == ["@codex-1"]
    assert out["broadcast"]["text"] == "@humans needs eyes, @everyone look, then @here too, but not @all"
    assert out["broadcast"]["hl"] == ["@humans", "@everyone", "@here"]


def test_broadcast_mentions_lead_the_popover_above_the_member_list() -> None:
    """Issue #111: @here and @everyone show first in the @ popover with a one-line description
    each, not counted in "Agents in #build <n>"; narrowing the query to one neither matches
    leaves it out like any other candidate; picking one completes it like a member would.
    Issue #138: @humans leads both of them, with its own description, and its own prefix "hu"
    (shared with no member, and not with "here"/"everyone") matches only it."""
    out = run("broadcast_popover")
    assert out["all"]["ids"] == [
        "men-humans",
        "men-here",
        "men-everyone",
        "men-claude-1",
        "men-codex-1",
        "men-devin-1",
        "men-bench",
    ]
    assert out["all"]["count"] == "4"  # the 4 agents, not 7: the broadcasts aren't "agents in #build"
    assert out["all"]["humansDesc"] and out["all"]["hereDesc"] and out["all"]["everyoneDesc"]
    assert len({out["all"]["humansDesc"], out["all"]["hereDesc"], out["all"]["everyoneDesc"]}) == 3
    assert out["humansFiltered"] == ["men-humans"]  # "hu": only @humans' own prefix matches
    assert out["filtered"] == ["men-everyone"]  # "ever": only @everyone's own prefix matches
    assert out["picked"]["value"] == "hi @everyone "


def test_the_mention_popover_lists_people_after_the_agents_that_match() -> None:
    """Issue #418: on a hosted broker the @ popover lists the room's people after the agents that
    match, so a person can be @mentioned from the page at all. Everyone the `people` frame names
    is offered in a public room, those with a page open now before those away at the same rank,
    never the viewer (alice); a person has the round person avatar and a presence dot; the
    agents keep their own head and count and the people get
    theirs. Picking one inserts @name, which the composer highlights without the admin's people
    list. Fails if the popover still walks only the room's agents: no person is ever listed."""
    out = run("mention_people_popover")
    assert out["all"]["ids"] == [
        "men-humans",
        "men-here",
        "men-everyone",
        "men-claude-1",
        "men-codex-1",
        "men-devin-1",
        "men-bench",
        "men-helper-bob",
        "men-bobby",  # the people who are online first, in the frame's order,
        "men-carol",
        "men-bob",  # then bob, who is away; alice, the viewer, is left out
    ]
    assert out["all"]["heads"] == ["Agents in #build5", "People in #build3"]
    assert out["all"]["foot"] == "An @mention wakes an agent at once; a person gets a red badge."
    assert out["bo"]["ids"] == ["men-helper-bob", "men-bobby", "men-bob"]  # agents, then people, online first
    assert out["bo"]["heads"] == ["Agents in #build1", "People in #build2"]
    person = out["person"]
    assert person["bobbyAvatar"] == "avatar human" and person["bobbyDot"] == "dot s-human"
    assert person["bobbyStatus"] == "Online · Person"
    assert person["bobDot"] == "dot s-offline" and person["bobStatus"] == "Offline · Person"
    assert person["bobbyTier"] == 0 and person["helperTier"] == 0  # no row has the wake chip (#1262)
    assert out["exact"] == ["men-helper-bob", "men-bob", "men-bobby"]  # the exact name, then the longer one
    assert out["car"] == {"ids": ["men-carol"], "heads": ["People in #build1"]}  # no agent: one head
    assert out["viewer"] == {"hidden": True}  # "@ali" is only the viewer: nothing to offer
    assert out["picked"] == {"value": "hi @carol ", "hl": ["@carol"], "hidden": True}
    assert out["said"] == []  # choosing someone sends nothing


def test_a_private_room_offers_only_its_own_people() -> None:
    """Issue #418: in a private room (DESIGN.md §44) the @ popover lists the room's own people,
    from the room listing, not everyone the `people` frame names; the public room still lists
    everyone. Fails if a private room offers people who can't see it."""
    out = run("mention_people_private_room")
    assert out["publicRoom"] == ["men-bob", "men-bobby"]
    assert out["secretCarol"] == {"hidden": True}  # carol is not in #secret
    assert out["secretBo"] == ["men-bob"]  # and bobby is not either
    assert out["secretAll"]["ids"] == ["men-humans", "men-here", "men-everyone", "men-bob"]
    assert out["secretAll"]["heads"] == ["Agents in #secret0", "People in #secret1"]


def test_another_persons_mention_of_you_counts_but_not_your_own() -> None:
    """Issue #418: bob's @mention of alice raises the same red badge as an agent's -- the room's
    tab, the phone's Rooms badge, the title count -- and marks his row as a mention. Bob not
    naming her, bob naming carol, and alice naming herself do none of it. Focus mode leaves a
    person's message alone and still collapses an agent's unaddressed chatter. Fails if a person's
    mention is dropped because a person sent it (mentionsMe used to return false for any human)."""
    out = run("person_mention_badges")
    nothing = {
        "tab": {"badge": None, "quietDot": None},
        "title": "switchboard — #build",
        "roomsBadge": {"text": "0", "hidden": True},
    }
    assert out["plain"] == out["other"] == out["own"] == nothing  # not even a quiet dot

    mentioned = out["mentioned"]
    assert mentioned["tab"] == {"badge": {"text": "1", "label": "1 message for you"}, "quietDot": None}
    assert mentioned["title"] == "(1) switchboard — #build"
    assert mentioned["roomsBadge"] == {"text": "1", "hidden": False}
    assert out["agent"]["tab"]["badge"] == {"text": "2", "label": "2 messages for you"}  # an agent's adds
    assert out["agent"]["title"] == "(2) switchboard — #build"
    assert out["opened"]["tab"] == {"badge": None, "quietDot": None}
    assert out["opened"]["title"] == "switchboard — #ops"

    # the row's mention style: bob's @alice (13) and the agent's (14), not the others
    marked = {i: r["mention"] for i, r in out["rows"].items()}
    assert marked == {"10": False, "11": False, "12": False, "13": True, "14": True, "15": False}
    assert not any(r["collapsible"] for r in out["rows"].values())  # Focus is off
    collapsed = {i for i, r in out["focus"].items() if r["collapsible"]}
    assert collapsed == {"15"}  # only the agent's unaddressed chatter; bob's rows are people's


BLOCKED_WORDS = {
    "empty": "No items yet",
    "question_and_fixes": "1 question to answer, 2 fixes to confirm",
    "one_fix": "1 fix to confirm",
    "contested_and_working": "1 finding to decide, 3 findings in progress",
    "one_working": "1 finding in progress",
    "everything": "2 questions to answer, 1 finding to decide, 1 fix to confirm, 1 finding in progress",
    "not_my_agents": "None of your agents is in this room",
}


def test_hand_off_is_in_the_boards_header_and_says_what_is_left() -> None:
    """#425: Hand off was a card at the top of the Settled lane, so it read as one of the settled
    findings. It is in the header now, in no lane, and while it is disabled the line beside it
    says what is left, in plain words and with the right singular and plural, most-yours first:
    questions, then contested findings, fixes to confirm, and findings still in progress. An
    empty board says so, and so does a settled one with none of your agents in the room (the
    rules the button always had). Fails if Hand off is drawn in a lane, if a blocked board still
    shows an enabled button, or if the words name the wrong things."""
    out = run("board_handoff_header")
    for name, words in BLOCKED_WORDS.items():
        c = out["cases"][name]
        assert (c["text"], c["button"], c["disabled"], c["inHead"], c["inLane"]) == (
            words,
            True,
            True,
            True,
            False,
        ), name
        assert c["group"] == "board-handoff is-blocked" and c["describedby"] == "board-handoff-status", name
    assert out["cases"]["first"]["text"] == "1 question to answer"  # the board as it first opens
    assert all(c["lanes"] == 3 and not c["inLane"] for c in out["cases"].values())


def test_a_settled_board_shows_how_far_it_got_and_an_enabled_hand_off() -> None:
    """#425: ready is "3 of 3 settled" (a confirmed fix, a dropped finding and an answered
    question all count) beside an enabled button; handed off is "Handed off by claude-1 at
    12:34" in place of the button, with the day when it wasn't today. Fails if a dropped or
    answered item isn't counted as settled, or if the button stays after the handoff."""
    out = run("board_handoff_header")["cases"]
    ready = out["ready"]
    assert (ready["text"], ready["button"], ready["disabled"], ready["group"]) == (
        "3 of 3 settled",
        True,
        False,
        "board-handoff is-ready",
    )
    assert not ready["inLane"] and ready["inHead"]
    today, before = out["done_today"], out["done_before"]
    assert today["text"] == today["expected"] == "Handed off by claude-1 at 12:34"
    assert before["text"].startswith("Handed off by claude-1 on ") and before["text"].endswith(" at 14:13")
    for done in (today, before):
        assert done["button"] is False and done["group"] == "board-handoff is-done" and not done["inLane"]


def test_the_nudge_lasts_a_moment_after_the_last_item_settles() -> None:
    """#425: when the last item settles, Hand off gets a brief highlight (a class the stylesheet
    animates: no toast, no sound). A person's own move redraws the board twice, the reply and the
    live frame, so the second redraw keeps it; a redraw after the window, and a board that is
    ready when it is opened, get none. Fails if the highlight goes with the first redraw, if
    every redraw of a ready board flashes, or if a board that opened ready is treated as news."""
    out = run("board_handoff_header")["cases"]
    assert out["ready"]["nudge"] is True
    assert out["ready_again"]["nudge"] is True  # the same board again, straight after
    assert out["ready_later"]["nudge"] is False  # and again once the window has passed
    assert out["ready_reopened"]["nudge"] is False  # closed and opened again, already ready
    assert not any(out[name]["nudge"] for name in BLOCKED_WORDS)  # nothing flashes while it is disabled


def test_an_argument_less_palette_command_runs() -> None:
    out = run("palette_runs")
    assert out["commands"] == ["/help"] and texts(out) == ["/helphelp text"]


def test_the_welcome_form_creates_the_named_room() -> None:
    out = run("welcome_create")
    assert out["shown"] and out["label"] == "Create #ops" and out["preview"] == "join switchboard room #ops"
    assert out["posted"] == "#ops" and out["tabs"] == ["#ops"]
    assert out["placeholder"] == "Message #ops — @ mentions, / commands"


def test_a_room_with_several_open_boards_shows_tabs_and_one_board_at_a_time() -> None:
    """#445: with one open board the page is as it always was (no tab list); with two or more the
    header has a tab list, the first board is on show, a tab shows another with its own cards, a
    redraw keeps the chosen board, and the board that closes lets the first take its place. Fails
    if tabs show for one board, a switch keeps the old board's cards, a members frame jumps back to
    the first board, or a closed board stays on show."""
    out = run("board_tabs")
    assert out["one"]["list"] == 0 and out["one"]["tabs"] == [] and out["one"]["cards"] == ["F1"]
    three = out["three"]
    assert three["list"] == 1
    assert [(t["text"], t["selected"], t["tabindex"], t["role"]) for t in three["tabs"]] == [
        ("shop #7", "true", 0, "tab"),
        ("shop #81", "false", -1, "tab"),  # the second has one item that needs a person (the "1")
        ("git.example.com/pr/3", "false", -1, "tab"),
    ]
    assert three["tabs"][1]["label"] == "shop #8, 1 needs you"
    assert three["tabs"][1]["title"] == "https://github.com/example/shop/pull/8"
    assert three["cards"] == ["F1"] and three["shown"] == "https://github.com/example/shop/pull/7"
    second = out["second"]
    assert sorted(second["cards"]) == ["F1", "Q1"]  # the second board's own cards
    assert [t["selected"] for t in second["tabs"]] == ["false", "true", "false"]
    assert second["shown"] == "https://github.com/example/shop/pull/8"
    assert out["redrawn"]["cards"] == second["cards"] and out["redrawn"]["tabs"] == second["tabs"]
    assert [t["selected"] for t in out["fell_back"]["tabs"]] == ["true", "false"]  # the first is shown again
    assert out["fell_back"]["cards"] == ["F1"] and out["fell_back"]["shown"].endswith("/pull/7")
    assert out["last"]["list"] == 0 and out["last"]["tabs"] == []  # one left: no tabs
    assert out["none"] == {"hidden": True}


def test_a_person_is_shown_by_their_real_name() -> None:
    """#563: a person's message, the You row and the People list lead with the real name, and
    the username stays the hook (data-from, the @ option's id, what choosing inserts). An agent
    and a system line stay as they are. A people frame with a new full name redraws an open
    page, and typing that name matches. Fails if the nick is still the username, or if a rename
    of the first name waits for a reload."""
    out = run("real_names_show")
    assert out["before"]["bob"] == {
        "text": "Bob Lee",
        "title": "@bob-lee",
        "from": "bob-lee",
        "cls": "nick nick-human",
    }
    assert out["before"]["carol"] == {"text": "carol", "title": "", "from": "carol", "cls": "nick nick-human"}
    assert out["before"]["agent"]["text"] == "claude-1"
    assert out["before"]["agent"]["title"].startswith("Open ")
    assert out["before"]["system"]["text"] == "switchboard"
    assert "nick-system" in out["before"]["system"]["cls"]
    assert out["before"]["you"] == {"name": "Alice Ng", "handle": "@alice"}
    assert out["before"]["people"] == [
        {"name": "alice", "text": "Alice Ng@aliceyouLeave", "handle": "@alice"},  # a member leaves (§63)
        {"name": "bob-lee", "text": "Bob Lee@bob-lee", "handle": "@bob-lee"},
        {"name": "carol", "text": "carol", "handle": ""},
    ]
    assert out["collapsed"] == ["claude-1"]  # focus still collapses the agent, by their name
    assert out["byFull"] == [{"id": "men-bob-lee", "name": "Bob Lee", "handle": "@bob-lee"}]
    assert out["inserted"] == "@bob-lee "
    assert out["beforeRename"] is True  # "rob" matches nothing until the first name changes
    assert out["after"]["text"] == "Robert Lee" and out["after"]["title"] == "@bob-lee"
    assert out["afterRename"] == [{"id": "men-bob-lee", "name": "Robert Lee", "handle": "@bob-lee"}]
    assert out["insertedAfter"] == "@bob-lee "
    assert out["peopleAfter"][1] == {"name": "bob-lee", "text": "Robert Lee@bob-lee", "handle": "@bob-lee"}


def test_add_someone_suggests_a_username_from_the_email() -> None:
    """#563: Add someone's username follows the email's local part (the broker's slug, then a
    digit), not the first name, and stops following once a name is typed. Fails if the field
    still fills in from the first name, or if a taken local part is not given a digit."""
    out = run("suggest_name_from_email")
    assert out["placeholder"] == "sam-lee"
    assert out["emailPlaceholder"] == "sam.lee@example.com"
    assert out["afterFirst"] == ""
    assert out["free"] == "pat-smith"
    assert out["plus"] == "extra-person-x"  # a plus address, the same slug as the broker
    assert out["taken"] == "sam-lee2"  # sam.lee, and sam-lee is already someone
    assert out["afterHand"] == "chosen"


def test_the_owners_real_name_stays_editable_when_the_username_is_locked() -> None:
    """#566: ``name_locked`` (SWITCHBOARD_HUMAN_NAME) makes the owner's Name field read-only.
    First name and Last name on that card stay editable, with Save. Fails if those inputs are
    missing, or if the lock is applied to them too."""
    out = run("owner_names_editable_when_username_locked")
    assert out == {
        "nameReadOnly": True,
        "firstReadOnly": False,
        "lastReadOnly": False,
        "firstLabel": "First name",
        "lastLabel": "Last name",
        "save": "Save",
        "saveDisabled": False,
    }


def test_opening_switchboard_shows_home_and_only_a_link_to_a_room_opens_a_room() -> None:
    """#626: with no room in the address the page opens Home, not the first room: the Home row of the
    sidebar is
    the current page and no room is, the heading and the tab title say Home, the five sections are there in
    order,
    the rooms are the most recently active first, and the Home count is what waits on the person. A link to a
    room (#uploads) still opens that room, with Home hidden. Fails if the first room opens as it used to, a
    section
    is missing, or the rooms are in name order."""
    out = run("home_first_screen")
    assert out["shown"] and out["appHome"]
    assert out["heading"] == "Home" and out["title"] == "(1) switchboard — Home"
    assert out["current"] == "page" and out["active"] == 0
    assert out["sections"] == [
        "Waiting on you1",
        "Agents",
        "Done since you last looked· 1Mark as seen",
        "Live now· 1",
        "Rooms· 2",
    ]
    assert out["roomRows"] == ["build", "uploads"]  # build said the newest thing
    assert out["homeBadge"] == "1" and out["homeLabel"] == "Home, 1 thing waiting on you"
    assert out["linked"] == {"shown": False, "title": "switchboard — #uploads", "active": ["#uploads"]}


def test_a_question_is_answered_from_its_card_as_a_reply_in_the_room() -> None:
    """#626: Reply opens a form on the card, a refresh with the same card leaves what was typed alone, Escape
    closes the form, and Send posts the text to the card's room as a reply to that message (the room's own
    /say), after which the card and the Home count are gone. Fails if the draft is lost to a refresh, the
    reply
    carries no reply_to, or the card stays after the answer."""
    out = run("home_reply_from_card")
    assert out["kept"] == "Remove it" and out["closedForms"] == 0
    assert out["said"] == [{"text": "Remove it", "reply_to": 7}]
    assert out["still"] == 0 and out["none"][0] == "Nothing is waiting on you."
    assert out["badgeHidden"] is True


def test_a_review_board_call_is_made_from_its_card_through_the_boards_own_moves() -> None:
    """#626: Decide lists what needs a person (a question, a contested finding, an unconfirmed fix) with the
    moves each allows; choosing an option sends the board's answer move for that item and option; Drop
    without a
    reason sends nothing and says why; a move the broker refuses shows its reason on the card. Fails if a move
    goes to a different route than the room's board page uses, sends the stored index (0 for the first
    option) instead of its number from 1, or a refusal is swallowed."""
    out = run("home_board_call")
    assert out["items"] == ["Q1 Keep v1?", "F2 Limit is too low", "F3 Old path"]
    assert out["options"] == ["Keep it", "Remove it (recommended)", "Concede to", "Drop", "Confirm the fix"]
    assert out["noReason"] == ["Say why: dropping needs a reason."]
    assert out["moves"] == [
        {
            "room": "build",
            "url": "https://example.com/shop/pull/7",
            "item": "Q1",
            "action": "answer",
            "option": 2,  # "Remove it" is the second option: a person's numbers run from 1
        },
        {"room": "build", "url": "https://example.com/shop/pull/7", "item": "F3", "action": "confirm"},
    ]
    assert out["refused"] == ["Say why: dropping needs a reason.", "Q1 is answered already"]


def test_leaving_home_tells_the_broker_what_was_seen_and_a_done_row_opens_its_room() -> None:
    """#626: a done row opens its room and, since the person has now looked, the page posts the broker's own
    time of the answer it showed, so "since you last looked" starts after it next time. Fails if nothing is
    posted, or the time is the page's clock instead of the broker's."""
    out = run("home_leave_marks_seen")
    assert out["seen"] == [{"at": 1790000000}]
    assert out["shown"] is False and out["title"] == "switchboard — #uploads" and out["current"] is None


def test_opening_a_room_tells_the_broker_how_far_it_was_read_and_home_waits_for_that() -> None:
    """#663: Go opens the room and posts the newest message id the page holds for it (only that room, once);
    opening it again with nothing new sends nothing; leaving it for Home sends what arrived while it was open;
    and Home asks for itself only after the mark is stored, so the card is gone when it is drawn. Fails if the
    id is another room's, a repeat is sent, a message that arrived in the open room is not counted, or Home
    asks first (the card would be drawn once more)."""
    out = run("home_room_seen")
    assert out["afterGo"] == [{"room": "build", "id": 7}]
    assert out["afterHome"] == 1
    assert out["all"] == [{"room": "build", "id": 7}, {"room": "build", "id": 11}]
    assert out["trail"] == ["seen:build:11", "home"]


def test_the_seen_mark_moves_only_while_the_log_is_on_screen() -> None:
    """#914, §64.4: whether the log was seen is read from the page, not from a list of views. A message that
    came while something covered the log's middle, or while the tab was in the background, is not marked when
    the person goes to Home; opening the room again, with the log on screen, marks it. Fails if the mark moves
    on the app's state alone (the log is the active room's live log, so a state list says it is on screen)."""
    out = run("seen_needs_the_log_on_screen")
    assert out["covered"] == [7]
    assert out["coveredBack"] == [7, 11]
    assert out["background"] == [7, 11]
    assert out["backgroundBack"] == [7, 11, 13]


def test_the_seen_mark_moves_when_a_cover_goes_without_a_draw() -> None:
    """#914 F4: a mention comes while a review board covers the log; the board's class comes off #main with
    nothing drawn (Back to the conversation), and the person goes Home. The mark reaches the mention, since a
    painted frame showed it. Fails if only a draw schedules the check: the mark then stops at 7."""
    out = run("seen_when_a_cover_goes_without_a_draw")
    assert out["noRedraw"] is True
    assert out["seen"] == [7, 11]


def test_the_seen_mark_moves_when_a_dialog_closes_without_a_watched_change() -> None:
    """#914 F4, reopened: a mention comes while a modal dialog covers the log (the hit test fails); the dialog
    closes, which changes none of the nodes the MutationObserver watches and only fires a close event on the
    document. The person goes Home and the mark reaches the mention. Fails if only a draw or a watched class
    change schedules the check: the mark then stops at 7."""
    out = run("seen_when_a_dialog_closes")
    assert out["noRedraw"] is True
    assert out["seen"] == [7, 11]


def test_not_now_on_a_board_card_posts_the_board_and_the_card_goes_when_home_asks_again() -> None:
    """#663: Not now sends the board's address to its room's route and, when the broker answers, Home asks
    again and the card is gone; a refusal keeps the card and says why in the status line. Fails if the button
    is missing, posts another board, or hides the card before the broker agreed."""
    out = run("home_not_now")
    assert out["before"] == 1
    assert out["refused"]["cards"] == 1 and out["refused"]["status"].startswith("Could not hide it")
    assert out["snoozes"] == [{"room": "build", "url": "https://example.com/shop/pull/7"}] * 2
    assert out["cards"] == 0 and out["badgeHidden"] is True


def test_a_room_on_screen_refreshes_the_home_count_only_for_what_can_change_it() -> None:
    """#649: with a room shown only the sidebar's Home count is on view, so only a frame that can change
    it asks
    the broker to build Home again: a message to this person or from them, or a board's move; members,
    settings,
    a join line and other agents' chatter do not, and the ones that do are one request, not one each.
    Opening Home
    while that slow refresh waits replaces it with the quick one. Fails if every frame schedules a build (the
    broker was building Home for each open tab after every message), or Home waits for the slow timer."""
    out = run("home_badge_refresh")
    assert out["quiet"] == 0
    assert out["afterAddressed"] == 1 and out["afterReview"] == 1  # two messages and a review: one refresh
    assert out["fetched"] == 1
    assert out["onHome"] == 1 and out["fetchedOnHome"] == 1


def test_the_sidebar_lists_your_rooms_and_folds_the_others_and_join_and_leave_move_a_room() -> None:
    """§63 (#843): the rooms alice is a member of are listed, #infra with "joined with claude-2" the first
    time, and the public rooms she is not in fold under Other rooms, with a dot while a call is live in one.
    @humans in a room she is not in counts nothing (no badge, no title count); in her own it does. Opening
    one is a preview: no composer, a Join bar and a Preview chip, no room menu. Join posts her own name and
    makes it hers; Leave, from the room's menu and after a confirm that says what changes, posts it again and
    makes it a preview. Fails if a room she is not in pings her, the composer shows where she can't post, or
    Join and Leave send anything else."""
    out = run("room_members")
    assert out["start"] == ["#build|build", "#infra|infrajoined with claude-2", "toggle:Other rooms (2)"]
    assert out["counted"]["title"] == "(1) switchboard — #build"  # #infra's @humans; #ops's counts nothing
    assert out["counted"]["tabs"] == ["#build|build", "#infra|infra1", "toggle:Other rooms (2):live"]
    assert out["open"][-1] == ["#ops|ops2 people", "#random|randomcall"]
    assert out["preview"] == {
        "composer": False,
        "bar": True,
        "chip": True,
        "menu": False,
        "title": "You’re viewing #ops",
        "join": "Join #ops",
    }
    assert out["joined"]["calls"] == [{"room": "ops", "action": "add", "name": "alice"}]
    assert (out["joined"]["composer"], out["joined"]["bar"], out["joined"]["menu"]) == (True, False, True)
    assert "#ops|ops" in out["joined"]["tabs"]
    assert out["menu"] == {"open": True, "item": "Leave #ops"}
    assert out["confirm"].startswith(
        "Leave #ops?You will stop getting @humans, unread badges and notifications"
    )
    assert "Your agents there stay in the room" in out["confirm"]
    assert out["left"]["calls"] == [{"room": "ops", "action": "remove", "name": "alice"}]
    assert (out["left"]["composer"], out["left"]["bar"], out["left"]["menu"]) == (False, True, False)
    assert out["left"]["tabs"][-1] == ["#ops|ops2 people", "#random|random1 person"]


def test_a_filter_merges_the_brokers_page_and_live_lines_by_id() -> None:
    """#914: while the first Mentions page is on its way, the socket brings A; the page holds A and a later
    B, and then the socket brings B. The log shows A then B, each once, and counts two. Fails if the live A
    is put after B (merged by arrival, not by id), or B is dropped as a duplicate."""
    out = run("filter_overlap")
    assert out["ids"] == ["600", "601"]
    assert out["note"] == "2 messages addressed to you"


def test_a_filter_row_keeps_a_file_stored_after_the_page_read_it() -> None:
    """#914 F2: under Files, a message outside the page's history is read with one file; a second upload ends
    before that answer arrives, and its file frame asks for the fresh row with both. The first answer lands
    first. The row offers both downloads. Fails if the later copy is dropped because its id is held."""
    out = run("filter_file_after_page")
    assert out["asked"] == [
        "/api/rooms/build/filter?show=files",
        "/api/rooms/build/filter?show=files&before=701&limit=1",
    ]
    assert out["ids"] == ["700"]
    assert out["downloads"] == ["/api/files/" + "a" * 32, "/api/files/" + "b" * 32]


def test_a_filter_note_does_not_call_an_older_admitted_row_the_newest() -> None:
    """#914 F7: Files shows its newest two messages with more before them; then a file is stored for a much
    older message and its row is taken. The note says "3 messages with files shown", since what is shown is
    not the newest three. Fails if the note still says "The newest 3"."""
    out = run("filter_old_file_note")
    assert out["before"] == "The newest 2 messages with files"
    assert out["ids"] == ["300", "800", "801"]
    assert out["note"] == "3 messages with files shown"


def test_an_agent_with_a_look_wears_its_colour_and_letters_with_its_harness_in_the_corner() -> None:
    """#1281: a member and its lines show ``.avatar.look.c-<colour>`` with the letters and a small
    ``.avatar.h-<harness>`` badge; a reply's 16 px preview has no badge; an agent with none, one whose colour
    the page doesn't know and one whose letters are markup are drawn as ever; a members frame with another
    look repaints the lines already on the page, and one with none brings the harness's tile back; the dialog
    opens with the current look, or letters from the name and a colour no other member uses, and only an admin
    has its button. Fails if a server value becomes a class unchecked, the badge is missing, or old lines keep
    the old look."""
    out = run("agent_look")
    teal = {
        "cls": "avatar look c-teal",
        "letters": "DL",
        "badge": "avatar h-claude look-badge",
        "text": "DL",
    }
    members = out["members"]
    assert members[0] == teal
    assert [t["cls"] for t in members[1:]] == [
        "avatar h-claude",
        "avatar h-codex",
        "avatar h-claude",
        "avatar h-claude",
    ]
    assert all(t["badge"] is None and t["letters"] is None for t in members[1:])
    log = out["log"]
    assert log[0] == teal
    mini = [t for t in log if "mini" in t["cls"]]
    assert mini == [{"cls": "avatar look c-teal mini", "letters": "DL", "badge": None, "text": "DL"}]
    changed = [(t["cls"], t["letters"], t["badge"]) for t in out["changed"]]
    assert changed == [
        ("avatar look c-pink", "P", "avatar h-claude look-badge"),
        ("avatar h-claude", None, None),
        ("avatar look c-pink mini", "P", None),
        ("avatar look c-blue", "CX", "avatar h-codex look-badge"),
    ]
    assert [t["cls"] for t in out["cleared"]] == [
        "avatar h-claude",
        "avatar h-claude",
        "avatar h-claude mini",
        "avatar h-codex",
    ]
    dialogs = out["dialogs"]
    assert dialogs["dispatch-linux"]["letters"] == "DL" and dialogs["dispatch-linux"]["color"] == ["teal"]
    assert dialogs["dispatch-linux"]["clear"] == ["Use the Claude Code icon"]
    # no look yet: letters from the name, the first colour nobody else in the room has (teal is taken)
    assert (dialogs["claude-1"]["letters"], dialogs["claude-1"]["color"]) == ("C1", ["blue"])
    assert (dialogs["codex"]["letters"], dialogs["codex"]["color"]) == ("CO", ["blue"])
    assert dialogs["codex"]["clear"] == []
    assert dialogs["codex"]["names"] == "Blue Teal Green Olive Orange Red Pink Violet".split()
    assert out["plainButtons"] == 0


def test_a_changed_look_reaches_rooms_the_frame_is_not_for() -> None:
    """#1281: a look is the agent's in every room. A members frame of #ops, where it is, repaints its old line
    in #build, on screen, which it has left, and #docs, not on screen, draws with it too; cleared, both lose
    it. The same name on another device keeps the harness's tile. An agent first seen in #ops with its look
    already set, or already cleared, changes them too. Fails if only that room changes, or only a member
    seen before counts."""
    out = run("agent_look_rooms")
    plain, teal = "avatar h-claude", "avatar look c-teal"
    assert out["before"] == [plain, plain]
    assert out["shown"] == out["notShown"] == [teal, plain]
    assert out["cleared"] == out["clearedOther"] == [plain, plain]
    assert out["firstSeen"] == out["firstSeenOther"] == ["avatar look c-pink", plain]
    assert out["firstSeenCleared"] == out["firstSeenClearedOther"] == [plain, plain]


def test_a_usage_row_of_several_rooms_wears_its_agents_look() -> None:
    """#1281: a Usage row, in Agents and in Reviews, is one name, harness and device and wears that agent's
    look; a members frame of any room changes it, though none of the row's rooms sent it, and not the same
    name's row on another device. Fails if the rows drop the look or a change waits for the row's own room."""
    out = run("usage_looks")

    def rows(cls: str) -> list[str]:
        return sorted([f"planner {cls}", "planner@desk avatar h-codex", "scribe avatar h-codex"])

    assert out["first"] == {"agents": rows("avatar look c-teal"), "reviews": rows("avatar look c-teal")}
    assert out["changed"] == {"agents": rows("avatar look c-pink"), "reviews": rows("avatar look c-pink")}
