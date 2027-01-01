"""Which store methods are ported to Postgres (DESIGN.md §4.1, #1018), and the rule that makes a port
whole: a ported method runs every statement through ``Store.sql`` and never touches ``Store.con`` or
``db.tx``. On Postgres ``Store.con`` refuses every use by name, so a method that mixed the two would work
on SQLite and fail only there; this finds it on any machine, before a Postgres run.

The list grows with each part of #1018: #1024 ported ``meta``; #1026 rooms, messages, people, web
sessions and sign-in, with the events, live claims and seen marks those read and write; #1027 the rest:
agents and memberships, the delivery engine, tokens, files, boards, reviews, usage and the report; #1028
search, which on Postgres is a method of its own beside SQLite's FTS5 one; #1030 the health probe and the
checkpoint. What is left on SQLite's connection is ``SQLITE_ONLY``, by name: SQLite's halves, and deleting a
room, which a Postgres store refuses by name.
Each method here is run on both engines by the tests marked ``postgres``."""

from __future__ import annotations

import ast
import inspect
import textwrap

import pytest

from switchboard.store import Store

PORTED = {
    # meta (#1024)
    "meta_get", "meta_set", "meta_delete",
    # rooms
    "create_room", "room_people", "room_person_add", "person_rooms", "room_person_used", "room_opened",
    "join_day_one", "room_person_remove", "rooms_of_person", "get_room", "room_by_alias", "room_aliases",
    "rename_open_room", "set_room_rules", "room_by_id", "list_rooms", "count_closed_rooms", "closed_rooms",
    "resolve_room", "rename_room", "reopen_room", "latest_close_event", "_room_or_raise", "set_paused",
    "_set_room_flag", "set_room_private",
    "set_room_call", "set_room_quiet", "quiet_room_members", "set_room_review_on_link",
    "set_budget", "set_budget_rate", "set_hop_limit", "spend_budget", "refill_budget", "mark_budget_notice",
    # messages
    "insert_message", "say_key_message", "say_key_purge", "get_message", "history", "chat_history_before",
    "room_addressed", "room_with_files", "count_messages", "last_message_id", "history_around", "chat_around",
    # search (#1028): the one call, and its Postgres half; SQLite's half is FTS5's, in SQLITE_ONLY
    "search", "_search_postgres", "_search_catch_up",
    # what those read and write: events, a room's live claims, a person's seen mark
    "add_event", "recent_events", "count_events", "claims_for_room", "home_mark_seen",
    # web sessions
    "web_session_create", "web_session_person", "web_sessions_of", "web_session_delete_person",
    "web_session_via", "web_session_active", "web_session_touch", "web_session_delete",
    "web_session_delete_all", "web_session_purge", "web_session_valid", "web_session_count",
    # the owner, passkeys, passwords
    "owner_handle", "owner_claimed_at", "claim_owner", "reset_owner_applied", "reset_owner",
    "passkey_add", "passkey", "passkeys", "passkey_count", "passkeys_of", "passkey_used",
    "owner_password_hash", "set_owner_password",
    # people
    "person", "person_named", "person_by_handle", "owner_email", "owner_name", "set_owner_name",
    "person_rename", "active_agent_names", "agent_name_reserved", "owner_names", "set_names",
    "person_by_email", "retire_one_time", "set_email", "people", "person_add", "person_one_time_password",
    "person_set_password", "person_remove", "person_set_admin", "preferences", "set_preferences",
    # meetings (#1027)
    "insert_meeting", "insert_hosted_meeting", "meeting_by_key", "open_hosted_meeting_of",
    "open_hosted_meetings", "meeting_by_id", "recent_chat_senders", "open_meeting", "open_meetings",
    "count_open_meetings", "set_meeting_live", "end_meeting",
    # the home page and pins (#1027)
    "home_lines", "home_seen_marks", "home_snoozes", "home_snooze", "live_agents", "agent_sessions",
    "meetings_ended_since", "meeting_lines", "pins", "pin_add", "pin_remove", "active_names",
    "room_agent_names_ever",
    # memberships, claims, the coordinator, a member's detail (#1027)
    "members", "set_call_voice", "claims_elsewhere", "move_claim", "set_held", "set_listen",
    "count_listen_wake", "set_quiet", "coordinator", "coordinator_of", "set_coordinator",
    "clear_coordinator", "move_coordinator", "coordinator_uses", "end_membership",
    "membership_delivery_counts", "member_times", "pending_deliveries", "member_timeline", "offer_senders",
    "batch_expiry_counts", "count_active_members",
    # restart, participants, memberships (#1027)
    "recover_on_start", "get_participant", "find_participant", "upsert_participant", "_update_participant",
    "update_participant", "set_status", "bump_boundary", "active_participants", "joined_participants",
    "end_participant", "create_membership", "get_membership", "mark_rules_seen", "active_membership",
    "active_membership_by_name", "participant_memberships", "last_ended_membership", "room_memberships",
    "all_active_memberships", "set_join_code", "last_holder_of", "name_used_by_other",
    "find_member",
    # agent tokens
    "agent_token_add", "agent_tokens_of", "agent_token_for_device", "agent_token_by_id",
    "agent_token_by_hash", "agent_token_revoke", "agent_token_revoke_id", "agent_token_used",
    # MCP sessions
    "mcp_session_opened", "mcp_session", "mcp_session_reopened", "mcp_session_forget",
    # listener keys
    "listener_key_claim", "listener_key", "listener_key_used", "listener_key_bind",
    "listener_key_name_session", "listener_key_name_codex_session",
    # OAuth clients
    "oauth_client_add", "oauth_client", "oauth_client_count",
    # agent avatars
    "_icon_row", "agent_icon_set", "agent_icon", "agent_icons", "agent_icon_reset",
    "agent_picture_set", "agent_picture", "agent_pictures", "agent_picture_count", "agent_picture_drop",
    "picture_rooms", "set_picture", "picture_shared", "agent_picture_copy",
    # broker settings
    "setting_get", "setting_set", "setting_delete", "settings_with_prefix", "settings_replace_prefix",
    # a cloud agent's routine wake (#1060), a cloud token's named agents (#1064)
    "routine_wake_get", "routine_wakes_of", "routine_wakes_live", "routine_wake_set", "routine_wake_remove",
    "routine_wake_tried", "_routine_wake_token_of", "cloud_agents_of",
    # webhooks
    "webhook_get", "webhook_people", "webhook_ids", "webhook_set", "_webhook_lane", "webhook_status_set",
    "webhook_sent_keys", "webhook_keep_sent", "webhook_remove",
    # files and their grants
    "file_insert", "file_get", "file_rename", "stored_file_named", "backup_files", "file_ids_of_room",
    "room_stored_bytes", "stored_file_bytes",
    "grant_insert", "grant_get", "grant_use", "bind_files", "bind_file_refs", "files_by_message",
    "files_for_message", "file_mark_stored", "delete_file", "files_for_sweep", "delete_expired_grants",
    # the report's Codex holds; whiteboards
    "report_codex_hold_count", "board_load", "board_changes", "board_write",
    # the delivery engine: deliveries, batches and offers, the watchdog (#1027)
    "pending_items", "visible_items_since", "answers_to", "batch_items", "delivery_state", "deliveries",
    "unhandled_priority", "question_batch", "batch_has_message", "listened_call_lines", "mark_handled",
    "handle_items", "in_context_items", "reached_items", "reached_by_others", "requeue",
    "memberships_with_pending", "watch_items", "last_answer_at", "watchdog_requeue", "watchdog_done",
    "create_batch", "mark_peer_batch", "get_batch", "offered_batches", "inflight_offer", "mark_posted",
    "set_batch_times", "confirm_batch", "expire_batch", "_advance_cursor",
    # review boards (#1027)
    "review_for_url", "open_reviews", "room_reviews", "open_review", "reopen_review", "set_review",
    "held_fixes", "set_held_fixes", "reviews_holding", "move_review_head", "review_events",
    "review_lines_open", "answer_deliveries", "review_items", "review_item", "_review_picks",
    "_review_abstentions", "clear_review_pick", "set_review_pick", "add_review_item", "edit_review_item",
    "take_review_item", "move_review_item",
    # usage (#1027)
    "usage_wakes", "usage_posts", "usage_wake_times", "usage_span", "usage_exhausted", "usage_reviews",
    "usage_agents",
    # an agent's look, in every room (#1281)
    "set_look", "agent_rooms",
    # the report (#1027)
    "report_members", "report_tier_events", "report_messages", "report_delivery_priorities",
    "report_offer_events", "report_delivery_batches", "report_batches", "report_room_events",
    "report_participant_events", "report_open_deliveries",
    # either engine's half (#1030): the health probe, the WAL checkpoint, a transaction for a caller
    "ping", "checkpoint", "tx", "_sqlite_only",
}  # fmt: skip


def _touches(method: str) -> list[str]:
    """What a method's body uses that only SQLite has: ``self.con`` and the ``db`` module (``db.tx``)."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(getattr(Store, method))))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "self" and node.attr == "con":
                found.append(f"self.con (line {node.lineno})")
            if isinstance(node.value, ast.Name) and node.value.id == "db":
                found.append(f"db.{node.attr} (line {node.lineno})")
    return found


@pytest.mark.parametrize("method", sorted(PORTED))
def test_a_ported_method_runs_only_through_the_seam(method: str) -> None:
    """Fails if a ported method uses ``self.con`` or ``db``: half a port, which only Postgres would
    catch, by name, at the call."""
    assert _touches(method) == []


# What still runs on SQLite's own connection, by name, and why: the constructor, which holds it; deleting a
# room, which checks the foreign keys with SQLite's PRAGMA and the row counts its backup was made against,
# and which a Postgres store refuses (``_sqlite_only``, §4.4, #1030); and SQLite's halves of a call that has
# one for each engine: its search, on FTS5 (Postgres's is ``_search_postgres``, #1028), its health probe of
# pragmas (§30.3; Postgres's is ``ping``'s own read) and its WAL checkpoint (nothing on Postgres)
SQLITE_ONLY = {
    "__init__", "room_delete_counts", "delete_room", "_search_sqlite", "_ping_sqlite", "_checkpoint_sqlite",
}  # fmt: skip


def _methods() -> list[str]:
    return [n for n, v in vars(Store).items() if inspect.isfunction(v)]


def test_the_list_names_real_methods_and_an_unported_one_is_caught() -> None:
    """Every name in the list is a ``Store`` method, and the check sees one on SQLite's connection
    (``_search_sqlite``, FTS5): fails if the AST walk stopped finding ``self.con``."""
    assert all(callable(getattr(Store, m, None)) for m in PORTED)
    assert _touches("_search_sqlite") and _touches("delete_room")


def test_only_the_sqlite_only_methods_touch_sqlites_connection() -> None:
    """After #1027 the store touches ``self.con`` or ``db`` only in ``SQLITE_ONLY``: fails when a new
    method uses SQLite's connection without being named there (it would fail on Postgres), or when one of
    those is ported and the list still names it."""
    touching = {m for m in _methods() if _touches(m)}
    assert touching == SQLITE_ONLY
    assert not PORTED & SQLITE_ONLY
