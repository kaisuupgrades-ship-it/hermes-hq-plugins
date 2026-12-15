"""[local-first] Every message reaches the phone as it is written: quiet pushes for messages that don't alert, a fetch
pass for a reply too long for its alert, and one delta read (GET /sync) of everything new since the phone's cursor."""
import base64
import json
import sqlite3
import time

import push
from push import Device, Dispatcher, Push, ReplyWatcher, Store, unseal

KEY = base64.b64encode(bytes(range(32))).decode()


def _device(device_id="device-0001", previews=True, seal=True, kinds=None, profile="*"):
    return Device(device_id, (device_id[-2:] * 32)[:64].lower().replace("-", "0"), "production", push.TOPIC, profile, kinds if kinds is not None else {"sync": True},
                  previews=previews, seal=KEY if seal else "", account="cd" * 32)


def _hermes(tmp_path, rows):
    """A Hermes root with one default profile state.db holding `rows` (id, session, role, content, finish, ts)."""
    db = sqlite3.connect(tmp_path / "state.db")
    db.execute("create table sessions (id text primary key, source text, model_config text, title text,"
               " last_read_at real, message_count integer, parent_session_id text)")
    db.execute("create table messages (id integer primary key, session_id text, role text, content text,"
               " finish_reason text, timestamp real)")
    for sid in sorted({r[1] for r in rows}):
        db.execute("insert into sessions values (?, 'local', '{}', ?, ?, 3, null)", (sid, f"Chat {sid}", 100.0))
    db.executemany("insert into messages values (?,?,?,?,?,?)", rows)
    db.commit()
    db.close()
    return tmp_path


def test_sync_pushes_are_quiet_opt_in_and_carry_text_and_a_fetch_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path))
    p = push.as_sync(Push("turnDone", session="s1", profile="default", sender="Otto", text="All set for Friday.", row=42))
    assert p.kind == "sync" and p.settled
    box, _ = p.for_device(_device())
    assert box["aps"] == {"content-available": 1}          # background: no sound, no banner
    inner = unseal(box, push.seal_key(KEY))["dispatch"]
    assert inner["kind"] == "sync" and inner["row"] == 42 and inner["text"] == "All set for Friday."
    assert push.fetch_token_device(tmp_path, inner["fetch"]) == "device-0001"
    assert not _device(kinds={}).wants("sync") and _device().wants("sync")   # old apps never get them


def test_a_reply_too_long_for_its_alert_says_so_and_carries_a_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path))
    long = "word " * 900
    box, _ = Push("turnDone", session="s1", profile="default", sender="Otto", text=long, row=7).for_device(_device())
    assert len(json.dumps(box, separators=(",", ":")).encode()) <= 4096
    inner = unseal(box, push.seal_key(KEY))["dispatch"]
    assert "text" not in inner and inner["long"] == len(long) and inner["row"] == 7 and inner["fetch"].startswith("hqpf1.")
    # previews off: no row, no pass, no words
    off = unseal(Push("turnDone", session="s1", profile="default", text=long, row=7).for_device(_device(previews=False))[0],
                 push.seal_key(KEY))["dispatch"]
    assert not {"row", "fetch", "long", "text"} & set(off)


def test_fetch_pass_expires_and_cannot_be_forged(tmp_path):
    token = push.fetch_token(tmp_path, "device-0001", now=1000.0, ttl=60)
    assert push.fetch_token_device(tmp_path, token, now=1030.0) == "device-0001"
    assert push.fetch_token_device(tmp_path, token, now=1061.0) is None
    prefix, device, exp, sig = token.split(".")
    assert push.fetch_token_device(tmp_path, f"{prefix}.device-0002.{exp}.{sig}", now=1030.0) is None
    assert push.fetch_token_device(tmp_path, f"{prefix}.{device}.{int(exp) + 999}.{sig}", now=1030.0) is None
    assert push.fetch_token_device(tmp_path, "garbage", now=1030.0) is None


def test_fetch_body_is_sealed_for_the_device_and_only_its_chats_rows(tmp_path):
    hermes = _hermes(tmp_path, [
        (10, "s1", "user", "hi", None, 1.0), (11, "s1", "assistant", "Long answer " * 500, "stop", 2.0)])
    data = tmp_path / "data"
    data.mkdir()
    Store(data / "devices.db").upsert(_device())
    body = push.fetch_body(data, hermes, "device-0001", "default", "s1", 11)
    rows = unseal(body, push.seal_key(KEY))["rows"]
    assert rows[0]["row"] == 11 and rows[0]["text"].startswith("Long answer") and rows[0]["final"]
    for bad in ((10, "s1"), (11, "s2")):   # a prompt, or another chat's id
        try:
            push.fetch_body(data, hermes, "device-0001", "default", bad[1], bad[0])
            raise AssertionError("read a row it shouldn't")
        except push.RouteError as error:
            assert error.status_code == 404
    Store(data / "devices.db").upsert(_device(previews=False))
    try:
        push.fetch_body(data, hermes, "device-0001", "default", "s1", 11)
        raise AssertionError("previews off read words")
    except push.RouteError as error:
        assert error.status_code == 403


def test_sync_body_starts_at_now_then_brings_every_new_message_once(tmp_path):
    hermes = _hermes(tmp_path, [(1, "s1", "assistant", "old", "stop", 1.0)])
    first = push.sync_body(hermes, "")
    assert first["fresh"] and first["messages"] == [] and push.sync_cursor_decode(first["cursor"]) == {"default": 1}
    db = sqlite3.connect(hermes / "state.db")
    db.executemany("insert into messages values (?,?,?,?,?,?)", [
        (2, "s1", "user", "status?", None, 200.0),
        (3, "s1", "assistant", "Checking the venue now.", "tool_calls", 201.0),
        (4, "s1", "tool", "{}", None, 202.0),
        (5, "s1", "assistant", "[SILENT]", "stop", 203.0),
        (6, "s2", "assistant", "Booked for Friday.", "stop", 204.0)])
    db.execute("insert into sessions values ('s2', 'local', '{}', 'Chat s2', 100.0, 1, null)")
    db.commit()
    db.close()
    second = push.sync_body(hermes, first["cursor"])
    assert [m["row"] for m in second["messages"]] == [3, 6]
    assert second["messages"][0]["final"] is False and second["messages"][1]["text"] == "Booked for Friday."
    chats = {c["session"]: c for c in second["sessions"]}
    assert chats["s2"]["row"] == 6 and chats["s2"]["title"] == "Chat s2" and chats["s2"]["unread"] is True
    assert push.sync_body(hermes, second["cursor"])["messages"] == []


def test_sync_body_pages_with_more(tmp_path):
    hermes = _hermes(tmp_path, [(1, "s1", "assistant", "x", "stop", 1.0)])
    cursor = push.sync_body(hermes, "")["cursor"]
    db = sqlite3.connect(hermes / "state.db")
    db.executemany("insert into messages values (?,?,?,?,?,?)",
                   [(i, "s1", "assistant", f"reply {i}", "stop", float(i)) for i in range(2, 9)])
    db.commit()
    db.close()
    page = push.sync_body(hermes, cursor, limit=3)
    assert [m["row"] for m in page["messages"]] == [2, 3, 4] and page["more"]
    rest = push.sync_body(hermes, page["cursor"], limit=50)
    assert [m["row"] for m in rest["messages"]] == [5, 6, 7, 8] and not rest["more"]


class _Sender:
    def __init__(self):
        self.sent = []

    def send(self, device, p):
        self.sent.append((device.device_id, p.kind))


def test_a_debounced_reply_and_a_chat_on_screen_still_reach_the_phone_quietly(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path))
    store = Store(tmp_path / "devices.db")
    store.upsert(_device("device-0001", kinds={"sync": True}))
    store.upsert(_device("device-0002", kinds={"sync": True, "turnDone": False}))
    sender = _Sender()
    d = Dispatcher(store, sender_factory=lambda: sender)
    d.deliver(Push("turnDone", session="s1", profile="default", text="Done.", row=5))
    assert sorted(sender.sent) == [("device-0001", "turnDone"), ("device-0002", "sync")]   # alerts off: quiet copy
    sender.sent.clear()
    store.set_viewing("device-0001", "s1", "default", time.time() + 60)
    d.deliver(Push("turnDone", session="s1", profile="default", text="Done again.", row=6))
    assert sender.sent == [("device-0002", "sync")]   # on screen on 0001: nobody buzzes, 0002 keeps it quietly


def test_watcher_sends_a_quiet_push_for_a_turns_words_on_the_way(tmp_path):
    hermes = _hermes(tmp_path, [(1, "s1", "assistant", "old", "stop", time.time())])
    got = []
    w = ReplyWatcher(hermes, got.append, sender=lambda p: "Otto")
    w.poll()   # starts at the newest row
    db = sqlite3.connect(hermes / "state.db")
    db.execute("insert into messages values (2, 's1', 'assistant', 'Looking at the calendar first.', 'tool_calls', ?)",
               (time.time(),))
    db.commit()
    w.poll()
    assert [(p.kind, p.row, p.settled) for p in got] == [("sync", 2, True)]
    db.execute("insert into messages values (3, 's1', 'assistant', 'Next step.', 'tool_calls', ?)", (time.time(),))
    db.execute("insert into messages values (4, 's1', 'assistant', 'All booked.', 'stop', ?)", (time.time(),))
    db.commit()
    db.close()
    w.poll()
    assert [(p.kind, p.row) for p in got[1:]] == [("turnDone", 4)]   # the alert covers the chat
