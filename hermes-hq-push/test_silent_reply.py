"""silent_reply: "[SILENT]" and a model's own bracketed stand-in for it send no alert. Run from the plugin folder,
e.g. ``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_silent_reply.py``."""
import pytest

import push
from push import silent_reply, without_closing_marker


@pytest.mark.parametrize("text", [
    "[SILENT]", " [ silent ] ",
    "[Notification processed; no additional user-facing response.]",
    "(no user-facing response)",
    "*[No reply needed]*",
    "_(nothing further to report)_",
    "[No further response required.]",
    "(no user‑facing reply)",
    "NO_REPLY", " no_reply\n", "NO REPLY", "NO_REPLY.", "*NO_REPLY*", "SILENT", "[静默]",
])
def test_stand_ins_are_silent(text):
    assert silent_reply(text)


@pytest.mark.parametrize("text", [
    "", "No action needed.", "[No response from the server]",
    "Done. [no additional response]  Also, here is the summary.",
    "[no additional response]\n[second line]",
    "Here is what I found: nothing to report on the inbox.",
    "I'll answer NO_REPLY to the Otto's next ping.", "[NO_REPLY", "NO_REPLY_TOKEN",
])
def test_real_replies_alert(text):
    assert not silent_reply(text)


def test_a_closing_marker_leaves_the_alert():
    assert without_closing_marker("Here is the answer.\n\nNO_REPLY") == "Here is the answer."
    assert without_closing_marker("NO_REPLY") == "NO_REPLY"
    assert without_closing_marker("Line one\nsays NO_REPLY here") == "Line one\nsays NO_REPLY here"


# 0.9.51: a reply written to another bot alerts nothing (the app folds it into that bot's line).
import json
import sqlite3

FROM_OTTO = "Message from 🤖 otto (@otto): Status of the cleanup item, please."


def chat_db(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("create table if not exists sessions (id text primary key, source text, model_config text)")
        db.execute("create table if not exists messages (id integer primary key, session_id text, role text,"
                   " content text, finish_reason text, tool_calls text)")
        db.execute("insert or ignore into sessions (id, source) values ('chat', 'desktop')")
        db.executemany("insert into messages (session_id, role, content, finish_reason, tool_calls)"
                       " values ('chat', ?, ?, ?, ?)", rows)


def asks(target):
    return json.dumps([{"function": {"name": "message_agent", "arguments": json.dumps({"target": target, "message": "?"})}}])


def alerts_for(tmp_path, rows):
    path = tmp_path / "hermes" / "profiles" / "inbox" / "state.db"
    chat_db(path, [("user", "hello", None, None)])
    sent = []
    watcher = push.ReplyWatcher(tmp_path / "hermes", sent.append, sender=lambda p: p)
    watcher.poll()
    chat_db(path, rows)
    watcher.poll()
    return [a.text for a in sent if a.kind == "turnDone"]   # [local-first] quiet "sync" pushes are no alert


RUNNER = ("[IMPORTANT: Background process proc_1 completed (exit code 0).\nCommand: python3 /x/tools/bot_mode_dm.py"
          " --run-delivery --author inbox /usr/local/bin/hermes -p otto\nOutput:\n{\"reply\": \"Watch is running.\"}\n]")


@pytest.mark.parametrize("rows, alerts", [
    # Another bot wrote first: the answer goes back to it.
    ([("user", FROM_OTTO, None, None), ("assistant", "", "tool_calls", None), ("tool", "{}", None, None),
      ("assistant", "Disposition: the item stays open.", "stop", None)], []),
    ([("user", "[Message from agent 'otto'] ping", None, None), ("assistant", "All clear here.", "stop", None)], []),
    # The owner's own message, and a scheduled job's report, are answered to the owner.
    ([("user", "How is the cleanup going?", None, None), ("assistant", "Twelve cleared.", "stop", None)], ["Twelve cleared."]),
    ([("user", '[Cronjob "Inbox urgent check" output — scheduled job, not the user.]', None, None),
      ("assistant", "A caller needs you.", "stop", None)], ["A caller needs you."]),
    # This bot asked Otto first: Otto's message is its answer, and the reply is the news for the owner…
    ([("user", "Ask Otto about the watch", None, None), ("assistant", "", "tool_calls", asks("otto")),
      ("user", FROM_OTTO, None, None), ("assistant", "Otto confirmed the watch is running.", "stop", None)],
     ["Otto confirmed the watch is running."]),
    # …unless it speaks to Otto by name.
    ([("user", "Ask Otto about the watch", None, None), ("assistant", "", "tool_calls", asks("@otto")),
      ("user", FROM_OTTO, None, None), ("assistant", "Thanks, Otto. That settles it.", "stop", None)], []),
    # An ask from before the owner's last message doesn't count: Otto wrote first this time.
    ([("assistant", "", "tool_calls", asks("otto")), ("user", "Thanks, that's all", None, None),
      ("assistant", "Anytime.", "stop", None), ("user", FROM_OTTO, None, None),
      ("assistant", "Here is the status you asked for.", "stop", None)], ["Anytime."]),
    # The runner's note carrying Otto's answer: news for the owner unless the reply names Otto.
    ([("user", RUNNER, None, None), ("assistant", "The watch is running, Otto says.", "stop", None)],
     ["The watch is running, Otto says."]),
    ([("user", RUNNER, None, None), ("assistant", "Otto, understood. Closing it.", "stop", None)], []),
    # A reply to the owner and one to a bot in the same pass: the owner's still alerts.
    ([("user", "Status?", None, None), ("assistant", "All good.", "stop", None), ("user", FROM_OTTO, None, None),
      ("assistant", "Nothing new on my side.", "stop", None)], ["All good."]),
])
def test_a_reply_written_to_another_bot_alerts_nothing(tmp_path, rows, alerts):
    assert alerts_for(tmp_path, rows) == alerts


def test_the_default_bot_is_hermes(tmp_path):
    rows = [("user", "Ask Hermes", None, None), ("assistant", "", "tool_calls", asks("default")),
            ("user", "Message from 🤖 hermes (@hermes): Done.", None, None), ("assistant", "Hermes finished it.", "stop", None)]
    assert alerts_for(tmp_path, rows) == ["Hermes finished it."]


@pytest.mark.parametrize("text, to", [("Thanks, Otto. Your diagnosis was right.", True), ("@otto: confirmed", True),
                                      ("Otto, your diagnosis holds.", True), ("**Got it, Otto** — closing.", True),
                                      ("Otto found the cause.", False), ("Thanks to Otto, it works.", False),
                                      ("Disposition: stays open.", False)])
def test_speaks_to(text, to):
    assert push.speaks_to(["Otto", "otto"], text) is to


def test_an_unlabeled_request_hermes_recorded_as_a_bots(tmp_path):
    """A bot's scheduled job that runs the delivery itself sends no "Message from" label; the gateway's record of the
    queued turn names its author."""
    path = tmp_path / "hermes" / "profiles" / "inbox" / "state.db"
    chat_db(path, [])
    ask = "Fleet review repair request. Report the disposition."
    with sqlite3.connect(path) as db:
        db.execute("create table session_admissions (seq integer primary key, target_session_id text, payload_json text)")
        db.execute("insert into session_admissions (target_session_id, payload_json) values ('chat', ?)", (json.dumps(
            {"local_automation_v1": {"turn_author": {"id": "bot:default", "is_bot": True, "name": "Hermes"}}, "text": ask}),))
    rows = [("user", ask, None, None), ("assistant", "Both are repaired.", "stop", None),
            ("user", "And the printer?", None, None), ("assistant", "Still offline.", "stop", None)]
    assert alerts_for(tmp_path, rows) == ["Still offline."]


def test_local_source_bot_chats_send_reply_alerts(tmp_path):
    """Canonical Bot Chats stored with sessions.source = 'local' must produce turnDone reply pushes (#529)."""
    path = tmp_path / "hermes" / "profiles" / "otto" / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("create table sessions (id text primary key, source text, model_config text)")
        db.execute("create table messages (id integer primary key, session_id text, role text,"
                   " content text, finish_reason text, tool_calls text)")
        db.execute("insert into sessions (id, source) values ('bot_chat', 'local')")
        db.execute("insert into messages (session_id, role, content, finish_reason, tool_calls)"
                   " values ('bot_chat', 'user', 'Check the build', null, null)")
    sent = []
    watcher = push.ReplyWatcher(tmp_path / "hermes", sent.append, sender=lambda p: p)
    watcher.poll()
    with sqlite3.connect(path) as db:
        db.execute("insert into messages (session_id, role, content, finish_reason, tool_calls)"
                   " values ('bot_chat', 'assistant', 'The build is green.', 'stop', null)")
    watcher.poll()
    assert len(sent) == 1
    assert sent[0].kind == "turnDone" and sent[0].text == "The build is green." and sent[0].outside == ""


# 0.9.98: a turn that only showed an alert card and wrote nothing alerts what the card says, not "(empty)" or nothing.
CARD = {"app": "Slack", "from": "Dana Reyes", "where": "DM", "body": "Can you review the deck by 3?"}
SHOWN = json.dumps({"alert": "shown", "id": "n-0123abcd", "note": "…"}, ensure_ascii=False)


def notifies(*cards, bridged=False):
    if bridged:   # a deferred tool, called through Hermes's tool_call bridge
        calls = [{"function": {"name": "tool_call", "arguments": json.dumps(
            {"calls": [{"name": "notify_message", "arguments": c} for c in cards]})}}]
    else:
        calls = [{"function": {"name": "notify_message", "arguments": json.dumps(c)}} for c in cards]
    return json.dumps(calls)


@pytest.mark.parametrize("ending", ["(empty)", "[SILENT]", "  "])
def test_an_alert_only_turn_alerts_what_the_card_says(tmp_path, ending):
    rows = [("user", "[Cronjob inbox-watch] 1 new DM", None, None), ("assistant", "", "tool_calls", notifies(CARD)),
            ("tool", SHOWN, None, None), ("assistant", ending, "stop", None)]
    assert alerts_for(tmp_path, rows) == ["Dana Reyes: Can you review the deck by 3?"]


def test_the_last_shown_card_and_the_bridge_count():
    from alert_copy import alert, alert_card_line
    assert alert_card_line({"body": "  Ship it?  "}) == "Ship it?"
    assert alert_card_line({"from": "Sam\nExample", "body": ""}) == ""
    assert alert("turnDone", "Ivy", "Dana Reyes: Can you review the deck by 3?") == {
        "title": "Ivy", "body": "Dana Reyes: Can you review the deck by 3?"}


def test_a_bridged_digest_alerts_its_last_card(tmp_path):
    later = {**CARD, "from": "Sam Example", "body": "The build is red on main."}
    rows = [("user", "[Cronjob inbox-watch] 2 new", None, None),
            ("assistant", "", "tool_calls", notifies(CARD, later, bridged=True)), ("tool", SHOWN, None, None),
            ("assistant", "(empty)", "stop", None)]
    assert alerts_for(tmp_path, rows) == ["Sam Example: The build is red on main."]


def test_words_of_its_own_or_a_refused_card_alert_as_before(tmp_path):
    said = [("user", "Anything new?", None, None), ("assistant", "", "tool_calls", notifies(CARD)),
            ("tool", SHOWN, None, None), ("assistant", "Dana needs the deck review by 3.", "stop", None)]
    assert alerts_for(tmp_path, said) == ["Dana needs the deck review by 3."]
    refused = [("user", "Anything new?", None, None), ("assistant", "", "tool_calls", notifies(CARD)),
               ("tool", json.dumps({"status": "failed", "error": "…"}), None, None), ("assistant", "[SILENT]", "stop", None)]
    assert alerts_for(tmp_path / "refused", refused) == []
    # A card from an earlier turn doesn't speak for this one.
    earlier = [("user", "Anything new?", None, None), ("assistant", "", "tool_calls", notifies(CARD)),
               ("tool", SHOWN, None, None), ("assistant", "Here it is.", "stop", None),
               ("user", "[Cronjob inbox-watch] nothing new", None, None), ("assistant", "[SILENT]", "stop", None)]
    assert alerts_for(tmp_path / "earlier", earlier) == ["Here it is."]
