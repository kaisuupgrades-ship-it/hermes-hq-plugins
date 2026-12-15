"""Hermes HQ push core: device store, payloads, action tokens and APNs delivery.

No Hermes imports at module level, so the hooks (``__init__.py``), the dashboard routes
(``dashboard/plugin_api.py``, a separate module instance in ``hermes serve``) and the tests all
load it the same way. Alerts read like the app's own (alert_copy.py, docs/notifications.md): who (the bot)
and what (a masked, clipped preview of the reply or the command awaiting approval), or only who when the
device turned Show Previews off. Action tokens, keys and secrets never ride a payload.

A device that gives a seal key (every Hermes HQ build with the notification extension) gets its alerts sealed:
AES-256-GCM with that key, so Apple, and the relay in relay mode, see only "Hermes HQ: New notification" and the
phone's extension opens the real alert (docs/push-notifications.md, "Sealed alerts").

Until 0.5 this plugin was called dispatch-push. It adopts that plugin's state on first use (data_dir), reads its
DISPATCH_* settings when the HERMES_HQ_* ones aren't set (env), and silences a copy of it still loaded in the same
server so a phone isn't alerted twice (quiet_predecessor).
"""
from __future__ import annotations

import base64
import hashlib
import heapq
import hmac
import importlib.util
import itertools
import json
import logging
import math
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

NAME = "hermes-hq-push"
# The name this plugin had until 0.5, the module name it loads its core under, and its state directory's name.
PREDECESSOR = "dispatch-push"
PREDECESSOR_MODULE = "dispatch_push_core"

log = logging.getLogger(NAME)

_copy_spec = importlib.util.spec_from_file_location("hermes_hq_push_copy", Path(__file__).with_name("alert_copy.py"))
alert_copy = importlib.util.module_from_spec(_copy_spec)
_copy_spec.loader.exec_module(alert_copy)
_steps_spec = importlib.util.spec_from_file_location("hermes_hq_push_live_steps", Path(__file__).with_name("live_steps.py"))
live_steps = importlib.util.module_from_spec(_steps_spec)
sys.modules[_steps_spec.name] = live_steps  # its dataclass looks its module up there while it's made
_steps_spec.loader.exec_module(live_steps)

KINDS = ("turnDone", "approval", "outside", "input", "task", "sync")
# [omni] Omni's fork: the Omni iPhone app's bundle ID (HERMES_HQ_PUSH_TOPIC overrides it).
TOPIC = os.getenv("HERMES_HQ_PUSH_TOPIC") or "co.omniaiagency.hq"
APPROVAL_CATEGORY = "DISPATCH_APPROVAL"
CHOICES = ("once", "deny")
# Notification Center order, as the app's local alerts: what needs an answer first.
RELEVANCE = {"approval": 1.0, "input": 1.0, "task": 0.8, "turnDone": 0.6}
# on_human_input_request kinds an "input" alert covers: a bot waiting on a value (approvals have their own alert).
ASKS = ("sudo", "clarify", "secret", "vault_unlock", "vault_save_login", "vault_code", "browser_ask")
APP_PLATFORMS = {"desktop", "tui", "local"}
# Chats people have with a bot through another app (the desktop app's messaging sources). Their replies and approvals
# alert only a device that turned Outside Chats on (kind "outside", off unless the app says so), titled with the app.
OUTSIDE_LABELS = {
    "telegram": "Telegram", "discord": "Discord", "slack": "Slack", "whatsapp": "WhatsApp", "signal": "Signal",
    "matrix": "Matrix", "mattermost": "Mattermost", "email": "Email", "sms": "SMS", "bluebubbles": "iMessage",
    "homeassistant": "Home Assistant", "weixin": "WeChat", "wecom": "WeCom", "dingtalk": "DingTalk",
    "feishu": "Feishu", "qqbot": "QQ", "yuanbao": "Yuanbao", "webhook": "Webhook", "api_server": "API",
}
# Sealed alerts: what shows if the phone can't open one, and the associated data both sides bind the box to.
SEALED_ALERT = {"title": "Omni", "body": "New notification"}
# [push-peek] APNs takes alert payloads up to 4096 bytes; the whole-text alert stays under this with room to spare.
PEEK_PAYLOAD_MAX = 3900
# Unchanged by the rename: the phone opens boxes bound to it (DispatchSeal.aad).
SEAL_AAD = b"dispatch-push seal v1"
SEALS = importlib.util.find_spec("cryptography") is not None
# The public relay that holds the app's APNs key for every gateway that doesn't (a Cloudflare Worker, push-relay/).
DEFAULT_RELAY_URL = "https://push.getdispatchapp.com"


def env(name: str) -> str | None:
    """A setting: HERMES_HQ_<name>, or the DISPATCH_<name> it was called before 0.5, so an existing setup keeps working.
    [omni] A sender setting not in this process's environment is read from the Hermes .env file itself (checked on
    each send, cached by mtime), so adding the APNs key later needs no gateway or dashboard restart."""
    value = os.getenv("HERMES_HQ_" + name)
    if value is None:
        value = os.getenv("DISPATCH_" + name)
    if value is None and name in SENDER_ENV:
        value = _dotenv().get("HERMES_HQ_" + name)
    return value


_dotenv_cache: dict = {"key": None, "values": {}}


def _dotenv() -> dict:
    try:
        home = os.getenv("HERMES_HOME") or os.path.expanduser("~/.hermes")
        path = Path(home) / ".env"
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
        if _dotenv_cache["key"] != key:
            values = {}
            for line in path.read_text(errors="replace").splitlines():
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                if not line.startswith("HERMES_HQ_") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip('"').strip("'")
            _dotenv_cache.update(key=key, values=values)
        return _dotenv_cache["values"]
    except OSError:
        return {}


def data_dir() -> Path:
    """Root-level (not per-profile) so hooks in every profile and the serve routes share one store."""
    override = env("PUSH_DATA_DIR")
    if override:
        root = Path(override)
    else:
        from hermes_constants import get_default_hermes_root
        plugin_data = get_default_hermes_root() / "plugin-data"
        root = plugin_data / NAME
        adopt(plugin_data / PREDECESSOR, root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def adopt(old: Path, new: Path) -> bool:
    """First use after the rename: dispatch-push's state (registered devices, the action key, delivery health) is
    copied over, so phones keep their alerts without signing in again and an Approve on an alert the old plugin sent
    still checks. Copied, never moved: the old plugin may still be installed. Only while ``new`` doesn't exist yet;
    the copy lands under a temporary name and is renamed into place, so a second process never sees half of it."""
    if new.exists() or not old.is_dir():
        return False
    staging = new.with_name(f"{new.name}.adopting-{secrets.token_hex(4)}")
    try:
        shutil.copytree(old, staging, ignore=shutil.ignore_patterns("reply-watcher.lock"))
        os.chmod(staging, 0o700)
        os.rename(staging, new)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        return False
    log.info("%s adopted %s's devices from %s", NAME, PREDECESSOR, old)
    return True


def quiet_predecessor() -> bool:
    """dispatch-push (0.4 and earlier) still loaded beside this plugin in the same server would alert every phone a
    second time: after adopt() both stores hold the same devices. Its core is found under the module name it registers
    and its sender switched off, so only this plugin delivers (its routes still answer; the app asks this plugin's
    first). Returns whether it is loaded, for /status (`predecessor`), so the app can say so. Removing it (``hermes
    plugins remove dispatch-push``) is what the app's setup prompt asks for; this covers the time until then."""
    old = sys.modules.get(PREDECESSOR_MODULE)
    if old is None or old is sys.modules.get(__name__):
        return False
    if not getattr(old, "_quieted_by_successor", False):
        try:
            with old._senders_lock:
                old._new_sender = lambda: None
                old._senders.clear()
            old._quieted_by_successor = True
            log.warning("%s is still installed beside %s; only %s sends alerts. Remove it: hermes plugins remove %s",
                        PREDECESSOR, NAME, NAME, PREDECESSOR)
        except Exception:
            log.debug("%s couldn't quiet %s", NAME, PREDECESSOR, exc_info=True)
    return True


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------

@dataclass
class Device:
    device_id: str
    token: str
    environment: str  # "sandbox" | "production"
    topic: str        # the app's bundle id
    profile: str
    kinds: dict
    previews: bool = True  # the app's Settings › Notifications › Show Previews
    seal: str = ""     # base64 AES-256 key from the app: alerts to this device are sealed with it
    account: str = ""  # the app's opaque account tag, echoed in alerts so it knows which gateway sent them

    def wants(self, kind: str) -> bool:
        if kind in ("outside", "sync"):  # opt-in: a registration from before 0.9 (or [local-first]) never asked
            return self.kinds.get(kind) is True
        return self.kinds.get(kind, True) is not False


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self._db() as db:
            db.execute("""create table if not exists devices (
                device_id text primary key, token text not null, environment text not null,
                topic text not null, profile text not null, kinds text not null, updated_at real not null,
                previews integer not null default 1)""")
            columns = {row[1] for row in db.execute("pragma table_info(devices)")}
            if "previews" not in columns:
                db.execute("alter table devices add column previews integer not null default 1")
            for column in ("seal", "account"):
                if column not in columns:
                    db.execute(f"alter table devices add column {column} text not null default ''")
            # [live-steps] 0.9.22: a phone's Live Activities whose steps are pushed (one row per activity).
            db.execute("""create table if not exists live (
                device_id text not null, activity_id text not null, token text not null, profile text not null,
                session text not null default '', started_at real not null, trail text not null default '{}',
                registered_at real not null, primary key (device_id, activity_id))""")
            # [viewing] 0.9.66: the chat a device has on screen, in front of its person, right now (one row per device).
            db.execute("""create table if not exists viewing (
                device_id text primary key, session text not null, profile text not null, expires_at real not null)""")
            # [read] Chats whose reply alert went out and nobody has read since (a chat coming on screen clears them
            # from the other devices; app issue 784).
            db.execute("""create table if not exists alerted (
                session text not null, profile text not null, at real not null, primary key (session, profile))""")
            db.execute("create index if not exists live_session on live (session)")
            db.execute("create index if not exists live_profile on live (profile)")

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.execute("pragma journal_mode=wal")
        return db

    def upsert(self, device: Device) -> None:
        with self._db() as db:
            db.execute("insert or replace into devices (device_id, token, environment, topic, profile, kinds, updated_at, previews,"
                       " seal, account) values (?,?,?,?,?,?,?,?,?,?)",
                       (device.device_id, device.token, device.environment, device.topic, device.profile,
                        json.dumps(device.kinds), time.time(), int(device.previews), device.seal, device.account))
            # One row per APNs token: a reinstall mints a new device id for the same token.
            db.execute("delete from devices where token = ? and device_id != ?", (device.token, device.device_id))

    def remove(self, device_id: str) -> bool:
        with self._db() as db:
            db.execute("delete from live where device_id = ?", (device_id,))
            db.execute("delete from viewing where device_id = ?", (device_id,))
            return db.execute("delete from devices where device_id = ?", (device_id,)).rowcount > 0

    # [viewing] Which chat each device shows its person right now. A row lives for the seconds its device asked for
    # and is written again while the chat stays in front, so a device that sleeps, crashes or walks away stops
    # counting by itself.

    def set_viewing(self, device_id: str, session: str, profile: str, expires_at: float,
                    now: float | None = None) -> tuple | None:
        """Writes the row; returns the (session, profile) this device was still showing before, if any."""
        with closing(self._db()) as db, db:
            before = db.execute("select session, profile from viewing where device_id = ? and expires_at > ?",
                                (device_id, time.time() if now is None else now)).fetchone()
            db.execute("insert or replace into viewing (device_id, session, profile, expires_at) values (?,?,?,?)",
                       (device_id, session, profile, expires_at))
            return tuple(before) if before else None

    # [read] A reply alert went out for this chat (note_alerted); the first device to show it afterwards takes the
    # mark (take_alerted), and the others are told to clear it. Marks older than ALERTED_KEEP no longer matter.

    def note_alerted(self, session: str, profile: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with closing(self._db()) as db, db:
            db.execute("delete from alerted where at <= ?", (now - ALERTED_KEEP,))
            db.execute("insert or replace into alerted (session, profile, at) values (?,?,?)", (session, profile, now))

    def take_alerted(self, session: str, profile: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with closing(self._db()) as db, db:
            return db.execute("delete from alerted where session = ? and profile = ? and at > ?",
                              (session, profile, now - ALERTED_KEEP)).rowcount > 0

    def clear_viewing(self, device_id: str) -> bool:
        with closing(self._db()) as db, db:
            return db.execute("delete from viewing where device_id = ?", (device_id,)).rowcount > 0

    def viewed(self, now: float) -> list[tuple]:
        """(device_id, session, profile) for every chat on show now; rows past their time are dropped."""
        with closing(self._db()) as db, db:
            db.execute("delete from viewing where expires_at <= ?", (now,))
            return db.execute("select device_id, session, profile from viewing").fetchall()

    def remove_token(self, token: str) -> None:
        with self._db() as db:
            db.execute("delete from devices where token = ?", (token,))

    def devices(self) -> list[Device]:
        with self._db() as db:
            rows = db.execute("select device_id, token, environment, topic, profile, kinds, previews, seal, account"
                              " from devices").fetchall()
        return [Device(r[0], r[1], r[2], r[3], r[4], json.loads(r[5] or "{}"), bool(r[6]), r[7] or "", r[8] or "") for r in rows]

    def get(self, device_id: str) -> Device | None:
        return next((d for d in self.devices() if d.device_id == device_id), None)

    # [live-steps] Live Activity rows (LiveRow). Every Hermes process reads them here: the one running a bot's turn
    # pushes its steps, the server ends the card when the reply is written.

    _LIVE = "device_id, activity_id, token, profile, session, started_at, trail, registered_at"

    @staticmethod
    def _live_row(r) -> "LiveRow":
        try:
            trail = json.loads(r[6] or "{}")
        except ValueError:
            trail = {}
        return LiveRow(r[0], r[1], r[2], r[3], r[4], r[5], live_steps.Trail.from_words(trail), r[7])

    def put_live(self, row: "LiveRow") -> None:
        with closing(self._db()) as db, db:
            db.execute(f"insert or replace into live ({self._LIVE}) values (?,?,?,?,?,?,?,?)",
                       (row.device_id, row.activity_id, row.token, row.profile, row.session, row.started_at,
                        json.dumps(row.trail.words(), ensure_ascii=False), row.registered_at))
            # One row per push token: iOS gives an activity a new token, the app hands it over again.
            db.execute("delete from live where token = ? and not (device_id = ? and activity_id = ?)",
                       (row.token, row.device_id, row.activity_id))

    def live_row(self, device_id: str, activity_id: str) -> "LiveRow | None":
        with closing(self._db()) as db:
            r = db.execute(f"select {self._LIVE} from live where device_id = ? and activity_id = ?",
                           (device_id, activity_id)).fetchone()
        return self._live_row(r) if r else None

    def live_for(self, session: str, profile: str) -> list:
        """The rows a turn in ``session`` of ``profile`` may be for: that chat's, and every row of that bot (whose chat
        may have a new id after compression, or none at all)."""
        with closing(self._db()) as db:
            rows = db.execute(f"select {self._LIVE} from live where session = ? or profile = ?",
                              (session, profile)).fetchall()
        return [self._live_row(r) for r in rows]

    def live_count(self) -> int:
        with closing(self._db()) as db:
            return db.execute("select count(*) from live").fetchone()[0]

    def save_trail(self, device_id: str, activity_id: str, trail) -> bool:
        """False when the row is gone (withdrawn by the app, or its turn ended in another process)."""
        with closing(self._db()) as db, db:
            return db.execute("update live set trail = ? where device_id = ? and activity_id = ?",
                              (json.dumps(trail.words(), ensure_ascii=False), device_id, activity_id)).rowcount > 0

    def remove_live(self, device_id: str, activity_id: str) -> bool:
        """Also how a turn's end is claimed: only the process whose delete removed the row sends the end."""
        with closing(self._db()) as db, db:
            return db.execute("delete from live where device_id = ? and activity_id = ?",
                              (device_id, activity_id)).rowcount > 0

    def prune_live(self, now: float, max_age: float) -> int:
        with closing(self._db()) as db, db:
            return db.execute("delete from live where registered_at < ?", (now - max_age,)).rowcount


class RouteError(ValueError):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def check_device_id(device_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", device_id):
        raise RouteError(400, "Invalid device id.")


def registration(device_id: str, token: str, environment: str, topic: str,
                 profile: str = "*", kinds: dict | None = None, previews: bool = True,
                 seal: str | None = None, account: str | None = None, sealed_only: bool = False) -> Device:
    try:
        check_device_id(device_id)
        if (not re.fullmatch(r"[0-9a-f]{64,200}", token.lower()) or topic != TOPIC
                or environment not in ("sandbox", "production")
                or not re.fullmatch(r"\*|[A-Za-z0-9_.-]{1,64}", profile)):
            raise ValueError()
        if seal:
            seal_key(seal)
    except ValueError:
        raise RouteError(400, "Invalid device registration.") from None
    # Relay mode carries only sealed alerts: an app build without the notification extension keeps its own local
    # alerts instead (it reads anything but 200 as "not registered").
    if sealed_only and not seal:
        raise RouteError(409, "Update Hermes HQ to get notifications through the push relay.")
    # The tag is opaque; one that isn't the app's hash is dropped, not refused (alerts then carry none).
    tag = account.lower() if account and re.fullmatch(r"[0-9a-fA-F]{64}", account) else ""
    return Device(device_id, token.lower(), environment, topic, profile,
                  {k: bool(v) for k, v in (kinds or {}).items() if k in KINDS}, previews is not False, seal or "", tag)


def remove_device(root: Path, device_id: str) -> dict:
    check_device_id(device_id)
    return {"ok": True, "removed": Store(root / "devices.db").remove(device_id)}


# ---------------------------------------------------------------------------
# [live-steps] Live Activities (0.9.22, `liveSteps`): the steps on a bot turn's Lock Screen card, pushed once iOS has
# suspended the app (only ActivityKit pushes can change the card then).
# ---------------------------------------------------------------------------

LIVE_SUFFIX = ".push-type.liveactivity"
# Swift's Date encodes as seconds since 2001-01-01T00:00:00Z (JSONEncoder's default, what ActivityKit decodes
# content-state with): the card's dates are those, not Unix time.
APPLE_EPOCH = 978307200.0
LIVE_MAX_AGE_S = 8 * 3600
LIVE_STALE_S = 1800
LIVE_DISMISS_S = 900
# A reply that ran under a minute (0.9.24: the app shows a card for any reply still going when the phone is left, not
# only one past 20 s): its Done goes after a minute, its alert says the rest.
LIVE_QUICK_S = 60
LIVE_QUICK_DISMISS_S = 60
# The end goes again this long after, at priority 5 (outside iOS's ration of priority-10 Live Activity pushes): if the
# first was held back, the card still ends. Ending a card that already ended changes nothing.
LIVE_END_AGAIN_S = 30.0
# Apple's answers that mean this activity's token will never take a push: its row goes, never the phone's own.
LIVE_GONE_REASONS = frozenset({"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic", "ExpiredToken", "TopicDisallowed"})


@dataclass
class LiveRow:
    device_id: str
    activity_id: str
    token: str         # the activity's ActivityKit push token (hex), not the phone's
    profile: str       # the bot
    session: str       # its Bot Chat's stored id ("" when the app has none: any turn of the bot)
    started_at: float  # the card's startedAt, as the app sent it (Apple reference date), echoed back verbatim
    trail: object      # live_steps.Trail: what the card says now
    registered_at: float = 0.0

    @property
    def key(self) -> tuple:
        return (self.device_id, self.activity_id)


def check_activity_id(activity_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", activity_id or ""):
        raise RouteError(400, "Invalid activity id.")


VIEWING_TTL = (5.0, 120.0)   # the shortest and longest a device may ask its row to live, in seconds
ALERTED_KEEP = 7 * 86400.0    # [read] how long a chat's unread alert is remembered for clearing elsewhere
_readers: dict = {}           # [read] this process's Dispatcher per data folder, for the silent "read" pushes


def set_viewing(root: Path, device_id: str, session: str, profile: str, ttl=45, now: float | None = None,
                submit: Callable | None = None) -> dict:
    """PUT /viewing/<device> (or WS /viewing/<device>): this device has `session` (the chat's stored id, or '*' for
    all chats while actively using desktop) of bot `profile` (or '*' for all bots) on screen, in front of its person,
    for the next `ttl` seconds; the app says so again while that stays true. Any signed-in device may say it,
    registered for notifications or not (a desktop app with notifications off still shows the chat). Nothing but the
    chat's id and the bot's name is kept, and only until the row runs out or the socket closes."""
    check_device_id(device_id)
    valid_session = isinstance(session, str) and (session == "*" or bool(re.fullmatch(r"[A-Za-z0-9_.:@-]{1,200}", session)))
    valid_profile = isinstance(profile, str) and (profile == "*" or bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile)))
    # Wildcard profile ('*') is only valid when session is also '*'.
    if (not valid_session or not valid_profile or (profile == "*" and session != "*")
            or isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl)):
        raise RouteError(400, "Invalid viewing report.")
    ttl = min(max(float(ttl), VIEWING_TTL[0]), VIEWING_TTL[1])
    store = Store(root / "devices.db")
    at = time.time() if now is None else now
    before = store.set_viewing(device_id, session, profile, at + ttl, now=at)
    # [read] The chat just came on this screen (not a heartbeat of one already there) and a reply alert for it went
    # out unread: every other device takes that alert out of its Notification Center (app issue 784). Silent, sealed
    # like a settled approval; a device that doesn't know "read" only wakes for a moment.
    if session != "*" and profile != "*" and before != (session, profile):
        try:
            if store.take_alerted(session, profile, now=at):
                if submit is None:
                    reader = _readers.get(str(root))
                    if reader is None:
                        reader = _readers[str(root)] = Dispatcher(Store(root / "devices.db"))
                    submit = reader.submit
                submit(Push("read", session=session, profile=profile, settled=True, skip=device_id))
        except Exception as error:  # clearing elsewhere is a nicety: the report itself still counts
            log.info(f"{NAME} read push failed (%s)", type(error).__name__)
    return {"ok": True, "ttl": ttl}


def clear_viewing(root: Path, device_id: str) -> dict:
    """DELETE /viewing/<device>: the chat left the screen, or the app left the front."""
    check_device_id(device_id)
    Store(root / "devices.db").clear_viewing(device_id)
    return {"ok": True}


def register_live(root: Path, device_id: str, activity_id: str, token: str, profile: str, session: str,
                  started_at, trail=None, sealed_only: bool = False, now: float | None = None) -> dict:
    """PUT /live/<device>/<activity>: a bot turn's card on a registered phone, and its push token. Replaces the row (a
    new token, or the app's latest trail). 404 for a phone that isn't registered for notifications (its environment,
    seal key and relay-or-direct come from that row); 409 in relay mode for a phone without a seal key."""
    check_device_id(device_id)
    check_activity_id(activity_id)
    if (not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64,512}", token.lower())
            or not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile)
            or not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_.:@-]{0,200}", session)
            or isinstance(started_at, bool) or not isinstance(started_at, (int, float))
            or not math.isfinite(started_at) or abs(started_at) > 1e10):
        raise RouteError(400, "Invalid Live Activity registration.")
    store = Store(root / "devices.db")
    device = store.get(device_id)
    if device is None:
        raise RouteError(404, "This phone isn't registered for notifications.")
    if sealed_only and not device.seal:
        raise RouteError(409, "Update Hermes HQ to get Lock Screen steps through the push relay.")
    now = time.time() if now is None else now
    store.prune_live(now, LIVE_MAX_AGE_S)
    store.put_live(LiveRow(device_id, activity_id, token.lower(), profile, session, float(started_at),
                           live_steps.Trail.from_words(trail), now))
    return {"ok": True}


def remove_live(root: Path, device_id: str, activity_id: str) -> dict:
    """DELETE /live/<device>/<activity>: the card ended in the app; nothing more is pushed to it. 200 either way."""
    check_device_id(device_id)
    check_activity_id(activity_id)
    return {"ok": True, "removed": Store(root / "devices.db").remove_live(device_id, activity_id)}


def live_linger(row: LiveRow, ended: float) -> int:
    """How long a card ended at `ended` (Unix time) stays on the Lock Screen: a minute after a reply under a minute,
    else 15."""
    ran = ended - (row.started_at + APPLE_EPOCH)
    return LIVE_QUICK_DISMISS_S if 0 <= ran < LIVE_QUICK_S else LIVE_DISMISS_S


def live_payload(row: LiveRow, trail, event: str, now: float, device: Device, nonce: bytes | None = None,
                 ended: float | None = None) -> dict:
    """The ActivityKit push: `update` (working, its steps) or `end` (done). The steps ride sealed with the phone's push
    key, like an alert, so Apple and the relay carry no words; only a direct send to a phone without a key carries them
    plainly. An end says when the turn ended (`ended`, default now), so its copy sent later says the same."""
    state: dict = {"phase": "working" if event == "update" else "done", "startedAt": row.started_at}
    ended = now if ended is None else ended
    if event == "end":
        state["endedAt"] = ended - APPLE_EPOCH
    words = trail.words()
    if device.seal:
        state["seal"] = seal_box(words, seal_key(device.seal), nonce)
    else:
        state.update(words)
    aps: dict = {"timestamp": int(now), "event": event, "content-state": state}
    if event == "update":
        aps["stale-date"] = int(now) + LIVE_STALE_S
    else:
        aps["dismissal-date"] = int(ended) + live_linger(row, ended)
    return {"aps": aps}


def status_body(root: Path, sender) -> dict:
    """`seal`: registrations may carry a seal key (the app sends one only when this says so). `replies: "watcher"`
    (0.3): reply alerts cover every bot, scheduled jobs included (ReplyWatcher); the app offers an update without it.
    `health` (0.4): how deliveries went, across every process that sent (Health), for the app's Diagnostics.
    `plugin` (0.5): this plugin's name since the rename, and `predecessor`: dispatch-push is loaded too (and quieted).
    `desktopThemes` (0.6): it puts the Hermes HQ themes in the desktop app (desktop_theme.py); the app offers an update
    to a plugin without it. `restartGuard` (0.7): it blocks `launchctl submit` and removes a restart job that loops
    (restart_guard.py); the app offers an update to a plugin without it. `perfLogs` (0.8): it keeps the app's performance
    log on this computer (perf_logs.py), and `moments` (0.8): a marked moment's content-free bundle too (POST /logs/moment).
    `outside` (0.9): a device that registers kind "outside" also gets replies and approvals from chats in other apps.
    `ownChats` (0.9.1): a Nous sign-in can delete, archive and rename the chats it made (own_chats.py, loaded by the
    gateway); the app offers an update to a plugin without it. `cronWorking` (0.9.2): GET /cron/working lists the scheduled
    jobs whose output a bot is still working on (cron_working.py), so the Jobs page can say Running until the bot is done. `passwordChats` (0.9.3): the
    login the computer's owner names (`hermes_hq.password_chats_owner`) can delete, archive and rename the chats the old
    password login made (own_chats.py); the app offers an update to a plugin without it. `replyBack` (0.9.4): GET
    /outside/<bot>/<chat> names the Telegram or Discord chat one of a bot's chats came from, and POST .../answer posts that
    chat's newest answer there as the bot (reply_back.py); the app shows Also Send Answers only when this says so.
    `input` (0.9.5): kind "input" alerts when a bot in an app chat waits for a password, login, code, secret or answer
    (on_human_input_request; Hermes fires it for vault and secret prompts from feat/prompt-request-hook on), and
    withdraws the alert when the prompt ends. `sessionWorking` (0.9.6): GET /sessions/working lists the chats the gateway
    is running a turn in (session_working.py), so a chat shows Working… while another bot's message runs there. `quietStandIns`
    (0.9.9): a bot's bracketed stand-in for [SILENT] sends no alert (silent_reply); the app offers an update to a plugin
    without it. `desktopOpens` (0.9.11): the desktop app on this computer opens the chats the app made, instead of
    "Resume failed: not_found" (own_chats.py, loaded by the gateway). `askCards` (0.9.12): a bot in an app chat asks a
    question it needs answered on a clarify card rather than in text (ask_cards.py); off with plugin-data's
    ask-cards.off. `pagePreviews` (0.9.13): the Sessions list reads previews for its page only, not every chat's first
    message (page_previews.py, loaded by ``hermes serve``; 2 s per list on a bot with 8,700 scheduled runs). `warmup`
    (0.9.15): ``hermes serve`` loads every bot in the background after a restart, so the first chat opened doesn't sit on
    "Waking up…" while its plugins load, and a frozen server writes what froze it to logs/loop-stall-stacks.log
    (serve_warmup.py). `desktopForward` (0.9.16): a message from the app into a chat the desktop app has open goes to the
    gateway holding it instead of "open in another Hermes window", and the hand-off fits a long chat (desktop_forward.py).
    `gatewayLogins` (0.9.17): a bot's login, code or unlock asked in a turn the messaging gateway runs (another bot's
    message, a hand-off) shows as the card in the app's copy of the chat instead of being refused (gateway_logins.py).
    `namedSites` (0.9.18): a login or code asked without naming the site goes back to the bot to name it, so the card
    can't ask for whichever browser tab happened to be in front (gateway_logins.unnamed_site). `deviceAccess` (0.9.19):
    the app's Settings › Device Access shares Contacts from the phone with the bots (device_access.py): PUT
    /device-access/<device> says what it shares, POST .../pending fetches what bots asked, POST .../results/<id> answers;
    a bot's request wakes the phone with a silent push (kind "device", to that phone only). `serveWorking` (0.9.20): GET
    /serve/working lists the chats this server is running a turn in (serve_working.py), the ones /sessions/working can't
    see, so a host restart can wait for them. `deviceAccessKinds` (0.9.21): Device Access takes every kind the app shares
    (location, reminders, calendar, alarms, photos, Health, motion, music, drafts; device_access.OPERATIONS), POST
    .../pending gives each request's `profile`, and POST .../files/<id> takes a photo before its answer.
    `deviceAccessHealthTypes` (0.9.46): Health takes every type the app shares, each named by its HealthKit identifier
    (device_access.HEALTH_TYPE), besides the four old switches; device_health asks for them with `format: "types"`
    and lists them with action `types`; the app says on its Health page when the add-on is older. `liveSteps`
    (0.9.22): PUT /live/<device>/<activity> takes a bot turn's Live Activity push token, and the steps the bot takes are
    pushed to its Lock Screen card (sealed) until the turn ends; the app asks for a token only when this says so.
    `liveEnds` (0.9.23): the steps go at priority 5 and only the end at 10, sent again 30 s later at 5 (iOS rations
    priority-10 Live Activity pushes, and a long turn's steps used to spend it all, leaving the card counting after the
    turn ended); the app offers an update to a plugin without it. `liveQuick` (0.9.24): a card whose reply ran under a
    minute goes a minute after its Done, not 15 (the app now shows a card for any reply still going when the phone is
    left), and the end's copy says the same end time; the app offers an update to a plugin without it. `terminal` (0.9.25,
    added by dashboard/plugin_api.py from terminal.status): the /terminal websocket opens a shell on this computer for the
    app's Terminal page (terminal.py); `terminalOff`: plugin-data's terminal.off turns it off. 0.9.26 adds
    GET /voice/grok-live/status and POST /voice/grok-live/session (grok_live.py), their own routes rather than fields
    here: the app probes them directly to mint the Grok Live voice session's short-lived xAI token. `shortTitles`
    (0.9.28): the names Hermes gives new chats are 2 to 4 words and at most 28 characters, one line of an iPhone
    screen (short_titles.py). `tasks` (0.9.32, added by dashboard/plugin_api.py from tasks.status): the shared
    Tasks list's routes (tasks.py); kind "task" (now in `kinds`) alerts when a bot sets a task `ready` or
    `needs_you`, carrying only its title and never its notes, steps or made items. `tileFit` (0.9.50): the
    `viewing` (0.9.66): PUT /viewing/<device> says which chat a device has in front of its person; a reply written in
    that chat alerts no other device while it does (a tester: the iPhone buzzed for a reply being read on the Mac).
    dashboard-tile skill's template fits itself to its tile and its check draws the app's real windows (a tester's
    status boards came out cut off and crowded); the app can offer an update to a plugin without it."""
    store = Store(root / "devices.db")
    return {"ok": True, "version": 6, "plugin": NAME, "pluginVersion": PLUGIN_VERSION,
            "delivery": type(sender).__name__ if sender else None,
            "kinds": list(KINDS), "seal": SEALS, "replies": "watcher", "desktopThemes": True, "tileFit": True, "restartGuard": True, "perfLogs": True, "moments": True, "outside": True, "ownChats": True, "cronWorking": True, "passwordChats": True, "replyBack": True, "input": True, "sessionWorking": True, "quietStandIns": True, "desktopOpens": True, "askCards": True, "pagePreviews": True, "warmup": True, "desktopForward": True, "gatewayLogins": True, "namedSites": True, "deviceAccess": True, "serveWorking": True, "deviceAccessKinds": True, "deviceAccessHealthTypes": True, "liveSteps": True, "liveEnds": True, "liveQuick": True, "viewing": True, "localFirst": True, "viewingAll": True, "viewingWs": True, "shortTitles": True, "dashboardTile": True, "devices": len(store.devices()),
            "health": Health(store.path).summary(), "predecessor": quiet_predecessor()}


def answer_approval(root: Path, request_id: str, session_key: str, choice: str,
                    token: str, resolve: Callable) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        raise RouteError(400, "Invalid request id.")
    if not action_token_valid(root, request_id, session_key, token):
        raise RouteError(403, "This notification can't answer that request.")
    if choice not in CHOICES:
        raise RouteError(422, "Invalid approval choice.")
    return {"ok": True, "resolved": resolve(session_key, choice, request_id=request_id)}


# ---------------------------------------------------------------------------
# Action tokens: a notification's Approve/Deny can only answer the request it was sent for.
# ---------------------------------------------------------------------------

def _secret(root: Path) -> bytes:
    path = root / "action.key"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(32))
    return path.read_bytes()


def action_token(root: Path, request_id: str, session_key: str) -> str:
    return hmac.new(_secret(root), f"{request_id}\n{session_key}".encode(), hashlib.sha256).hexdigest()


def action_token_valid(root: Path, request_id: str, session_key: str, token: str) -> bool:
    return bool(token) and hmac.compare_digest(action_token(root, request_id, session_key), token)


# ---------------------------------------------------------------------------
# Events → pushes
# ---------------------------------------------------------------------------

@dataclass
class Push:
    kind: str
    session: str = ""
    request: str = ""
    session_key: str = ""
    token: str = ""
    profile: str = ""
    settled: bool = False  # the approval was answered elsewhere: replace its alert quietly
    sender: str = ""  # the bot's display name
    text: str = ""    # the reply, or the command awaiting approval
    about: str = ""   # an approval's description
    outside: str = ""  # the other app a chat runs in (OUTSIDE_LABELS key): only devices that asked for "outside"
    ask: str = ""      # an "input" alert's prompt (ASKS): what the bot is waiting for
    to: str = ""       # only this device (a Device Access wake-up goes to the phone the request is for)
    skip: str = ""     # [read] every device but this one (the one the chat was read on)
    queued: float = 0.0  # when the Dispatcher took it (its clock): a reply alert too late to matter isn't retried
    row: int = 0       # [push-peek] a reply alert's stored row (messages.id): the app draws the reply at once on a tap
    card: bool = False  # [push-peek] the alert shows an alert card's words, not a stored reply: no text for the app

    def payload(self, previews: bool = True, account: str = "") -> dict:
        dispatch = {k: v for k, v in {
            "kind": self.kind, "session": self.session, "request": self.request,
            "sessionKey": self.session_key, "token": self.token, "profile": self.profile, "account": account,
        }.items() if v}
        if self.kind == "sync":
            # [local-first] A message that doesn't alert (a turn's later reply in a burst, a reply to another bot, a
            # device with reply alerts off, a chat on a screen): a background push the app opens itself to keep the
            # message on the phone. Its row only with previews on (the text is added sealed, in for_device).
            if previews and self.row > 0:
                dispatch["row"] = self.row
            return {"aps": {"content-available": 1}, "dispatch": dispatch}
        if self.settled:
            # Background update: the app removes the delivered approval alert.
            return {"aps": {"content-available": 1}, "dispatch": {**dispatch, "settled": True}}
        if self.kind == "turnDone" and previews:
            # [push-peek] Which stored row the alert is for, so the app can show it in place before any read.
            if self.card:
                dispatch["card"] = 1
            elif self.row > 0:
                dispatch["row"] = self.row
        sender = self.sender or alert_copy.readable_profile(self.profile)
        if self.outside:
            sender = f"{sender} · {OUTSIDE_LABELS.get(self.outside, alert_copy.readable_profile(self.outside))}"
        alert = alert_copy.alert(self.kind, sender, self.text, previews, self.about, self.ask)
        # Time Sensitive needs an entitlement the app doesn't have: every alert is a normal (active) one.
        aps: dict = {"alert": alert, "sound": "default", "interruption-level": "active",
                     "relevance-score": RELEVANCE.get(self.kind, 0.5)}
        if self.session:
            aps["thread-id"] = self.session
        # Approve/Deny only while the alert shows the whole command being approved: one line, not clipped (the app's
        # local rule). A command with more lines, or one cut short, only opens the chat.
        # An outside chat's approval waits in the messaging gateway, which this server can't answer for: no buttons,
        # the alert only says it is waiting (answer it in that app).
        if (self.kind == "approval" and previews and self.token
                and alert_copy.approvable(alert_copy.command_summary(self.text))):
            aps["category"] = APPROVAL_CATEGORY
        return {"aps": aps, "dispatch": dispatch}

    @property
    def collapse_id(self) -> str:
        return (self.request or f"{self.kind}:{self.session}")[:64]

    def for_device(self, device: Device) -> tuple[dict, str]:
        """What one device gets: its payload and collapse id. Sealed for a device that gave a key, with a collapse id
        that still groups an alert's updates without naming its chat or request."""
        payload = self.payload(device.previews, device.account)
        if not device.seal:
            return payload, self.collapse_id
        key = seal_key(device.seal)
        collapse = hmac.new(hashlib.sha256(b"dispatch-push collapse\n" + key).digest(), self.collapse_id.encode(),
                            hashlib.sha256).hexdigest()[:32]
        # [local-first] A message's alert (or background push) also carries a fetch pass, sealed: the notification
        # extension reads a reply too long for the payload in full with it (GET /fetch), within its 30 s.
        stored_row = self.kind in ("turnDone", "sync") and device.previews and not self.card and self.row > 0
        if stored_row and device.device_id:
            try:
                payload = {**payload, "dispatch": {**payload["dispatch"], "fetch": fetch_token(data_dir(), device.device_id)}}
            except Exception as error:  # no pass: the phone keeps the preview, the app reads the rest when opened
                log.info(f"{NAME} fetch pass skipped (%s)", type(error).__name__)
        box = sealed(payload, key)
        # [push-peek] Sealed only (nobody but the phone reads it): the reply's whole text, so a tap shows the reply as
        # written before the app has asked the gateway for anything. Left out when the alert would pass Apple's size.
        if self.kind in ("turnDone", "sync") and device.previews and not self.card and self.text.strip():
            fuller = {**payload, "dispatch": {**payload["dispatch"], "text": self.text}}
            box_full = sealed(fuller, key)
            if len(json.dumps(box_full, separators=(",", ":")).encode()) <= PEEK_PAYLOAD_MAX:
                box = box_full
            elif stored_row:
                # [local-first] Too long: the payload says so (and how long), and the extension fetches the rest.
                box = sealed({**payload, "dispatch": {**payload["dispatch"], "long": len(self.text)}}, key)
        return box, collapse


# ---------------------------------------------------------------------------
# Sealed alerts: only the phone that made the key can read them.
# ---------------------------------------------------------------------------

def seal_key(value: str) -> bytes:
    """The app's key: standard base64 of 32 random bytes. Anything else is refused."""
    key = base64.b64decode(value.encode("ascii"), validate=True)
    if len(key) != 32:
        raise ValueError("A seal key is 32 bytes.")
    return key


def seal_kid(key: bytes) -> str:
    """Which of the phone's keys opens a box (it keeps one per account): the first 8 bytes of SHA-256, in hex."""
    return hashlib.sha256(key).hexdigest()[:16]


def sealed(payload: dict, key: bytes, nonce: bytes | None = None) -> dict:
    """AES-256-GCM over the whole payload; the box is nonce (12) + ciphertext + tag (16), as CryptoKit's
    AES.GCM.SealedBox(combined:) reads it. The visible alert says only "Hermes HQ: New notification" and asks for the
    extension (mutable-content); a settle stays a silent background push the app opens itself."""
    inner = payload.get("aps", {})
    if "alert" in inner:
        # No category outside: Approve/Deny come only from the opened alert (the extension sets them), never on a
        # "New notification" the phone couldn't open (before first unlock, no key, out of time), whose command nobody saw.
        aps = {"alert": dict(SEALED_ALERT), "mutable-content": 1, "sound": "default",
               "interruption-level": inner.get("interruption-level", "active"),
               "relevance-score": inner.get("relevance-score", 0.5)}
    else:
        aps = {"content-available": 1}
    return {"aps": aps, "seal": seal_box(payload, key, nonce)}


def seal_box(plain: dict, key: bytes, nonce: bytes | None = None) -> dict:
    """``{"v": 1, "kid", "box"}``: ``plain`` as compact JSON, AES-256-GCM with the phone's key, bound to SEAL_AAD. The
    box is nonce (12) + ciphertext + tag (16), as CryptoKit's AES.GCM.SealedBox(combined:) reads it. A sealed alert's
    plaintext is its whole payload; a Live Activity's only its card's words (live_payload)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = nonce or secrets.token_bytes(12)
    data = json.dumps(plain, separators=(",", ":"), ensure_ascii=False).encode()
    box = nonce + AESGCM(key).encrypt(nonce, data, SEAL_AAD)
    return {"v": 1, "kid": seal_kid(key), "box": base64.b64encode(box).decode("ascii")}


def unseal(outer: dict, key: bytes) -> dict:
    """The phone's side, for tests and the shared vectors: any object with a ``seal`` (an alert, a card's state)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    box = base64.b64decode(outer["seal"]["box"])
    return json.loads(AESGCM(key).decrypt(box[:12], box[12:], SEAL_AAD))


def turn_push(kwargs: dict, profile: str, sender: str = "", text: str = "") -> Push | None:
    """``on_session_end`` fires once per turn; a teardown repeat carries interrupted=True. ``text`` is the
    reply ``post_llm_call`` saw for the turn. (Reply alerts now come from ReplyWatcher; kept for its tests' rules.)"""
    if kwargs.get("platform") not in APP_PLATFORMS:
        return None
    if not kwargs.get("completed") or kwargs.get("interrupted") or not kwargs.get("session_id"):
        return None
    return Push("turnDone", session=str(kwargs["session_id"]), profile=profile, sender=sender, text=str(text or "")[:4000])


def outside_platform(session_key: str) -> str:
    """The messaging app a gateway session key names (``agent:<profile>:<platform>:...``), or ""."""
    parts = str(session_key or "").split(":")
    return next((part for part in parts[:3] if part in OUTSIDE_LABELS), "")


def bot_chat(session_key: str) -> bool:
    """A message another bot sent this one (Bot Chat), run in the messaging gateway
    (``agent:<profile>:local:dm:<chat>``): nobody watches that chat, so an approval asked there waited unseen until it
    timed out (owner, 2026-10-28: Maple's command sat 5 minutes while the voice kept saying "still checking")."""
    parts = str(session_key or "").split(":")
    return len(parts) >= 5 and parts[0] == "agent" and parts[2] == "local" and parts[3] == "dm"


# 0.9.82: the approval surfaces that alert. A name ending in "/" covers every surface under it ("mcp-trust/files").
CONFIRM_SURFACES = ("gateway", "vault-payment", "mcp-elicitation", "mcp-elicitation/", "mcp-trust", "mcp-trust/")


def _surface_allowed(surface: object, surfaces: tuple) -> bool:
    s = str(surface or "")
    return any(s == item or (item.endswith("/") and s.startswith(item)) for item in surfaces)


def approval_push(kwargs: dict, pending: Iterable[dict], root: Path, profile: str, sender: str = "",
                  outside: str = "", answerable: bool = True, surfaces: tuple = ("gateway",)) -> Push | None:
    """``pre_approval_request`` has no request id; the queued entry does (queued before the hook fires). ``outside``:
    the messaging app of a chat the messaging gateway runs; its alert carries no action token (nothing here can
    answer it), nor does one that isn't ``answerable`` (a Bot Chat approval, waiting in the messaging gateway).
    ``surfaces``: the approval surfaces that alert. A Bot Chat Hermes made itself reports ``cli`` (its session's
    platform), so a job's turn there that nobody can answer passes ``("gateway", "cli")`` (0.9.57); the alert's
    ``session`` opens that chat."""
    if not _surface_allowed(kwargs.get("surface"), surfaces) or kwargs.get("coalesced"):
        return None
    session_key = str(kwargs.get("session_key") or "")
    if not session_key:
        return None
    keys = list(kwargs.get("pattern_keys") or [])
    match = [e for e in pending if e.get("command") == kwargs.get("command")
             and list(e.get("pattern_keys") or []) == keys and e.get("request_id")]
    if not match:
        return None
    request_id = str(match[-1]["request_id"])
    return Push("approval", session=str(kwargs.get("session_id") or ""), request=request_id,
                session_key=session_key,
                token="" if outside or not answerable else action_token(root, request_id, session_key),
                profile=profile, sender=sender, text=str(kwargs.get("command") or ""),
                about=str(kwargs.get("description") or ""), outside=outside)


def input_push(kwargs: dict, profile: str, sender: str = "") -> Push | None:
    """``on_human_input_request`` in an app chat: the bot is waiting for a password, login, code, secret or answer
    (an approval has its own alert). The request id (shared with ``on_human_input_resolved``) names the alert so its
    settle can withdraw it. Only names reach the alert (the site, manager, variable or question): Hermes never passes
    the value typed, and the copy masks anything that looks like one."""
    ask = str(kwargs.get("kind") or "")
    session = str(kwargs.get("session_id") or "")
    request = str(kwargs.get("request_id") or "")
    if ask not in ASKS or kwargs.get("platform") not in APP_PLATFORMS or not session \
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request):
        return None
    if ask in ("vault_save_login", "vault_code"):
        detail = kwargs.get("site") or kwargs.get("prompt")
    elif ask == "vault_unlock":
        detail = kwargs.get("manager") or kwargs.get("prompt")
    elif ask == "secret":
        detail = kwargs.get("env_var")
    else:
        detail = kwargs.get("prompt")
    return Push("input", session=session, request=request, session_key=str(kwargs.get("session_key") or ""),
                profile=profile, sender=sender, text=str(detail or "")[:4000], ask=ask)


def remember_input(sent: dict, push: Push, limit: int = 256) -> None:
    sent[push.request] = push
    while len(sent) > limit:
        sent.pop(next(iter(sent)))


def settled_input(kwargs: dict, sent: dict[str, Push]) -> Push | None:
    """``on_human_input_resolved`` (answered, skipped, timed out or withdrawn): withdraw the alert sent for it."""
    push = sent.pop(str(kwargs.get("request_id") or ""), None)
    if push is None:
        return None
    return Push("input", session=push.session, request=push.request, session_key=push.session_key,
                profile=push.profile, settled=True)


def approval_signature(kwargs: dict) -> tuple:
    return (str(kwargs.get("session_key") or ""), kwargs.get("command"), tuple(kwargs.get("pattern_keys") or ()))


def remember_approval(sent: dict, kwargs: dict, push: Push, limit: int = 256) -> None:
    """Keyed by request id, so two identical requests pending in one chat each keep their own alert."""
    sent[push.request] = (approval_signature(kwargs), push)
    while len(sent) > limit:
        sent.pop(next(iter(sent)))


def settled_push(kwargs: dict, sent: dict[str, tuple[tuple, Push]]) -> Push | None:
    """``post_approval_response`` (same payload as the request, plus the choice; no request id):
    withdraw the alert we sent for it — answered in the app, on another device, or timed out. Identical requests
    in one chat are answered in the order they were asked, so the oldest alert with this signature goes."""
    signature = approval_signature(kwargs)
    request = next((request for request, (sent_for, _) in sent.items() if sent_for == signature), None)
    if request is None:
        return None
    push = sent.pop(request)[1]
    return Push("approval", session=push.session, request=push.request, session_key=push.session_key,
                profile=push.profile, settled=True, outside=push.outside)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

class Gone(Exception):
    """APNs says the token is dead (uninstalled app or rotated token)."""


class LiveGone(Exception):
    """[live-steps] APNs won't take pushes for one Live Activity's token (ended, expired, or not this app's): drop that
    activity's row, not the phone."""


class DeliveryError(Exception):
    """A push that didn't go. ``code`` names it in /status (an HTTP status, ``timeout`` or ``unreachable``). A
    ``transient`` one (Apple or the relay busy or briefly out of reach: 429, 5xx, a timeout) is tried again; anything
    else Apple or the relay refused (4xx) would only be refused again, so it never is."""

    def __init__(self, code: str, detail: str, transient: bool = False, retry_after: float | None = None):
        super().__init__(detail)
        self.code, self.transient, self.retry_after = code, transient, retry_after


def retry_after(value: str | None) -> float | None:
    """A Retry-After in seconds (the HTTP-date form isn't used by Apple or the relay)."""
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


# Apple asks for a provider token to be refreshed no more than once every 20 minutes and refuses one over an hour
# old. Each token is issued at the start of a 40-minute window, so every sender (this process's, another process's)
# signs with the same issue time and a new one is made at most once a window.
TOKEN_WINDOW_S = 40 * 60


def token_window(now: float | None = None) -> int:
    now = time.time() if now is None else now
    return int(now) // TOKEN_WINDOW_S * TOKEN_WINDOW_S


class DirectAPNs:
    """Token-based APNs with the app developer's own key. HTTP/2 through the system curl
    (the Hermes runtime has no h2 package). The JWT is reused for its 40-minute window, as Apple requires."""

    def __init__(self, key_path: str, key_id: str, team_id: str, runner: Callable = subprocess.run):
        self.key_path, self.key_id, self.team_id, self.run = key_path, key_id, team_id, runner
        self._jwt: tuple[int, str] | None = None
        self._expired = False  # Apple called the window's token expired (a clock off by more than 20 minutes)
        self.signed = 0

    def _bearer(self) -> str:
        window = token_window()
        if self._jwt and self._jwt[0] == window:
            return self._jwt[1]
        import jwt
        key = Path(os.path.expanduser(self.key_path)).read_text()
        issued = int(time.time()) if self._expired else window
        token = jwt.encode({"iss": self.team_id, "iat": issued}, key, algorithm="ES256", headers={"kid": self.key_id})
        self._jwt, self._expired = (window, token), False
        self.signed += 1
        return token

    def send(self, device: Device, push: Push) -> None:
        payload, collapse = push.for_device(device)
        status, reason, stderr = self._post(device.environment, device.token, [
            f"apns-topic: {device.topic}", f"apns-push-type: {'background' if push.settled else 'alert'}",
            f"apns-priority: {5 if push.settled else 10}", f"apns-collapse-id: {collapse}"], payload)
        if status == "200":
            return
        if status == "410" or reason in ("BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"):
            raise Gone(reason or status)
        raise self._failure(status, reason, stderr)

    def send_live(self, device: Device, token: str, payload: dict, priority: int, expires: int | None = None) -> None:
        """[live-steps] An ActivityKit push to one activity's token. A token Apple won't take raises LiveGone: that
        activity's row goes, never the phone's registration. ``expires`` (Unix seconds): Apple keeps the push and tries
        again until then if the phone can't be reached at once (the end: until the card would go anyway)."""
        headers = [f"apns-topic: {device.topic}{LIVE_SUFFIX}", "apns-push-type: liveactivity", f"apns-priority: {priority}"]
        if expires is not None:
            headers.append(f"apns-expiration: {int(expires)}")
        status, reason, stderr = self._post(device.environment, token, headers, payload)
        if status == "200":
            return
        if status == "410" or reason in LIVE_GONE_REASONS:
            raise LiveGone(reason or status)
        raise self._failure(status, reason, stderr)

    def _post(self, environment: str, token: str, headers: list, payload: dict) -> tuple:
        """(status, reason, stderr) for one POST to Apple."""
        host = "api.push.apple.com" if environment == "production" else "api.sandbox.push.apple.com"
        headers = [f"authorization: bearer {self._bearer()}", *headers]
        # Headers go through a 0600 file so the bearer token never appears in the process list.
        with tempfile.NamedTemporaryFile("w", delete=False) as handle:
            handle.write("\n".join(headers))
            header_file = handle.name
        try:
            result = self.run(["curl", "-sS", "--http2", "--max-time", "10", "-X", "POST",
                               "-H", f"@{header_file}", "--data-binary", "@-", "-w", "\n%{http_code}",
                               f"https://{host}/3/device/{token}"],
                              input=json.dumps(payload), capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            raise DeliveryError("timeout", "APNs didn't answer in time", transient=True) from None
        finally:
            os.unlink(header_file)
        body, _, status = (result.stdout or "").rpartition("\n")
        reason = ""
        if status != "200":
            try:
                reason = json.loads(body or "{}").get("reason", "")
            except ValueError:
                pass
        return status, reason, result.stderr

    def _failure(self, status: str, reason: str, stderr) -> "DeliveryError":
        if status == "403" and reason == "ExpiredProviderToken":
            self._jwt, self._expired = None, True  # the retry signs a new one, issued now
            return DeliveryError("403", "APNs 403 ExpiredProviderToken", transient=True)
        code = status if status and status != "000" else "unreachable"
        transient = code in ("unreachable", "429") or code.startswith("5")
        return DeliveryError(code, f"APNs {code} {reason or (stderr or '').strip()[:120]}".strip(), transient)


PLUGIN_VERSION = "0.9.103"   # keep in step with plugin.yaml (test_tasks.py: test_the_reported_version_is_the_manifests)


class Relay:
    """A relay holds the APNs key so a gateway never needs it: how every Hermes user but the app's developer gets
    push. It carries only sealed alerts, so it learns a device token, when, and whether an alert could be approved,
    never what an alert says. ``key`` is optional: the public relay needs none."""

    def __init__(self, url: str, key: str = ""):
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or any(c.isspace() or ord(c) < 32 for c in url)):
            raise ValueError("Relay URL must use HTTPS with a host and no user info.")
        self.url, self.key = url.rstrip("/"), key

    def body(self, device: Device, push: Push) -> dict:
        payload, collapse = push.for_device(device)
        return {"token": device.token, "environment": device.environment, "topic": device.topic,
                "pushType": "background" if push.settled else "alert", "collapseId": collapse, "payload": payload}

    def send(self, device: Device, push: Push) -> None:
        response = self._post(self.body(device, push))
        status = response.status_code
        if status == 410:
            raise Gone("relay")
        if 200 <= status < 300:
            return
        raise self._failure(response, self._said(response))

    def live_body(self, device: Device, token: str, payload: dict, priority: int) -> dict:
        """[live-steps] The relay accepts an ActivityKit push only to the app's Live Activity topic, sealed."""
        return {"token": token, "environment": device.environment, "topic": device.topic + LIVE_SUFFIX,
                "pushType": "liveactivity", "priority": priority, "payload": payload}

    def send_live(self, device: Device, token: str, payload: dict, priority: int, expires: int | None = None) -> None:
        # The relay's own request has no expiration field (it sends what Apple's default keeps): ``expires`` stays here.
        response = self._post(self.live_body(device, token, payload, priority))
        status = response.status_code
        if 200 <= status < 300:
            return
        said = self._said(response, as_dict=True)
        if status == 410 or (status == 400 and said.get("reason") in LIVE_GONE_REASONS):
            raise LiveGone(str(said.get("reason") or status))
        raise self._failure(response, " ".join(str(said.get(k) or "") for k in ("error", "reason")).strip())

    def _post(self, body: dict):
        import httpx
        headers = {"user-agent": f"{NAME}/{PLUGIN_VERSION}"}
        if self.key:
            headers["authorization"] = f"Bearer {self.key}"
        try:
            return httpx.post(f"{self.url}/v1/push", timeout=10, headers=headers, json=body)
        except httpx.TimeoutException:
            raise DeliveryError("timeout", "The push relay didn't answer in time", transient=True) from None
        except httpx.TransportError as error:
            raise DeliveryError("unreachable", f"The push relay is unreachable ({type(error).__name__})", transient=True) from None

    @staticmethod
    def _said(response, as_dict: bool = False):
        try:
            said = response.json()
            if as_dict:
                return said if isinstance(said, dict) else {}
            return " ".join(str(said.get(k) or "") for k in ("error", "reason")).strip()
        except Exception:
            return {} if as_dict else ""

    @staticmethod
    def _failure(response, said: str) -> "DeliveryError":
        status = response.status_code
        return DeliveryError(str(status), f"Relay {status} {said}".strip(), status == 429 or status >= 500,
                             retry_after(response.headers.get("retry-after")))


# Read through env(): HERMES_HQ_<name>, else DISPATCH_<name>.
SENDER_ENV = ("PUSH_RELAY_URL", "PUSH_RELAY_KEY", "APNS_KEY_PATH", "APNS_KEY_ID", "APNS_TEAM_ID")
_senders: dict = {}
_senders_lock = threading.Lock()


def sender_from_env() -> DirectAPNs | Relay | None:
    """The app's developer sends straight to Apple with the app's key; everyone else goes through the public relay.
    HERMES_HQ_PUSH_RELAY_URL (or DISPATCH_PUSH_RELAY_URL) picks another relay, or `off` turns delivery off; one that isn't a valid HTTPS URL
    also turns it off (never a silent fallback to another sender). One sender per configuration for the process,
    so direct mode's provider token is reused for its whole window instead of signed again for every push."""
    config = (SEALS, *(env(name) for name in SENDER_ENV))
    with _senders_lock:
        if config in _senders:
            return _senders[config]
        sender = _new_sender()
        if sender is not None:
            _senders.clear()
            _senders[config] = sender
        return sender


def _new_sender() -> DirectAPNs | Relay | None:
    url = env("PUSH_RELAY_URL")
    if url is not None and url.strip().lower() in ("off", "none", "0", "false"):
        return None
    if url is None:
        path, key_id, team = (env(n) for n in ("APNS_KEY_PATH", "APNS_KEY_ID", "APNS_TEAM_ID"))
        if path and key_id and team:
            return DirectAPNs(path, key_id, team)
        # [omni] The upstream public relay only holds the upstream app's key: without Omni's own key nothing is sent
        # (and no device token leaves this computer), rather than posting to a relay that can't deliver.
        return None
    if not SEALS:
        log.warning(f"{NAME} relay mode needs the cryptography package to seal alerts")
        return None
    try:
        return Relay(DEFAULT_RELAY_URL if url is None else url, env("PUSH_RELAY_KEY") or "")
    except ValueError:
        log.warning(f"{NAME} relay URL must use HTTPS with a host and no user info")
        return None


class Health:
    """How deliveries went, for /status and the app's Diagnostics: counts by outcome, when the last push went and the
    last thing that went wrong. Kept beside the devices (devices.db), so the server shows what every process that
    delivers saw (its reply watcher, approval hooks). Names: ``sent``, ``gone`` (a dead token removed),
    ``retried:<code>``, ``failed:<code>`` (given up), ``dropped:<why>``, and ``replies:<finish_reason>`` (the
    watcher's tally of finished assistant rows in app chats, to show a bot whose replies never end in `stop`)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("create table if not exists delivery (name text primary key, count integer not null default 0,"
                           " at real, detail text not null default '')")
        except sqlite3.Error:
            log.debug(f"{NAME} health table unavailable", exc_info=True)

    def record(self, name: str, detail: str = "", count: int = 1) -> None:
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("insert into delivery (name, count, at, detail) values (?, ?, ?, ?) on conflict(name) do update"
                           " set count = count + excluded.count, at = excluded.at, detail = excluded.detail",
                           (name, count, time.time(), detail[:300]))
        except sqlite3.Error:
            log.debug(f"{NAME} couldn't record %s", name, exc_info=True)

    def summary(self) -> dict:
        out = {"sent": 0, "retried": 0, "failed": 0, "dropped": 0, "gone": 0, "byStatus": {}, "replyRows": {},
               "lastSuccessAt": None, "lastFailureAt": None, "lastProblemAt": None, "lastProblem": ""}
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db:
                rows = db.execute("select name, count, at, detail from delivery").fetchall()
        except sqlite3.Error:
            return out
        for name, count, at, detail in rows:
            kind, _, code = name.partition(":")
            if kind == "replies":
                out["replyRows"][code] = count
                continue
            if kind not in out:
                continue
            out[kind] += count
            if kind == "sent":
                out["lastSuccessAt"] = at
            if kind == "failed":
                out["byStatus"][code] = out["byStatus"].get(code, 0) + count
                out["lastFailureAt"] = max(out["lastFailureAt"] or 0, at)
            if kind in ("failed", "retried", "dropped") and at > (out["lastProblemAt"] or 0):
                out["lastProblemAt"], out["lastProblem"] = at, detail
        return out


def profile_sender(profile: str) -> str:
    """The bot's name as the Bots roster shows it: its Bot Mode title, the profile's display name, or its id
    in words. Read-only profile.yaml metadata through Hermes' own helper."""
    try:
        from hermes_cli.profiles import get_profile_dir, read_profile_meta
        meta = read_profile_meta(get_profile_dir(profile))
        return meta.get("bot_title") or meta.get("display_name") or alert_copy.readable_profile(profile)
    except Exception:
        return alert_copy.readable_profile(profile)


# A finished reply: the turn's last assistant message, in a chat people have with a bot in an app (Hermes HQ, the
# desktop app, the TUI) or through another app (Telegram, Discord…: sent only to devices that asked, see Dispatcher),
# never a subagent's working session (Hermes marks those `_delegate_from`), a cron job's own run or a tool session.
_CHAT_SOURCES = ", ".join(f"'{source}'" for source in sorted(APP_PLATFORMS | set(OUTSIDE_LABELS)))
_APP_REPLY = f"""m.role = 'assistant' AND COALESCE(m.content, '') != ''
    AND s.source IN ({_CHAT_SOURCES}) AND json_extract(s.model_config, '$._delegate_from') IS NULL"""
_REPLIES_SQL = f"""SELECT m.id, m.session_id, m.content, s.source FROM messages m JOIN sessions s ON s.id = m.session_id
  WHERE m.id > ? AND m.id <= ? AND m.finish_reason = 'stop' AND {_APP_REPLY} {{replay}}
  ORDER BY m.id"""
# The same rows by how they ended (Health's replyRows), and the ones not ended yet (rechecked: see ReplyWatcher).
_ENDINGS_SQL = f"""SELECT COALESCE(m.finish_reason, 'none'), COUNT(*) FROM messages m JOIN sessions s ON s.id = m.session_id
  WHERE m.id > ? AND m.id <= ? AND {_APP_REPLY} {{replay}} GROUP BY 1"""
_OPEN_SQL = f"""SELECT m.id FROM messages m JOIN sessions s ON s.id = m.session_id
  WHERE m.id > ? AND m.id <= ? AND m.finish_reason IS NULL AND {_APP_REPLY} {{replay}}"""
# [local-first] A turn's words on its way (an assistant row that goes on to call tools): kept on the phone quietly.
_STEPS_SQL = f"""SELECT m.id, m.session_id, m.content, s.source FROM messages m JOIN sessions s ON s.id = m.session_id
  WHERE m.id > ? AND m.id <= ? AND m.finish_reason = 'tool_calls' AND {_APP_REPLY} {{replay}}
  ORDER BY m.id"""


def reply_history_filter(db: sqlite3.Connection, cutoff: float) -> tuple[str, tuple]:
    """Compaction reissues the retained tail with fresh row ids, but its original epoch timestamps.

    In-place compaction keeps archived originals; rotating compaction keeps them in an ancestor session
    (Hermes v0.23.5: agent/conversation_compression.py and persistence/sqlite/conversation/_store/messages.py).
    Neither `active` nor `compacted` marks the *copy*. Match earlier occurrences even when inactive, and
    reject stale timestamps even if the originals were deleted. No timestamp column/value: legacy behavior.
    The age budget covers ReplyWatcher's entire pending window plus a minute for polling/scheduling.
    Apply this to Health and live-card endings too: replayed history did not finish a new turn.
    """
    if "timestamp" not in {row[1] for row in db.execute("PRAGMA table_info(messages)")}:
        return "", ()
    sessions = "old.session_id = m.session_id"
    if "parent_session_id" in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}:
        # UNION (not UNION ALL) also terminates if a malformed lineage contains a cycle.
        sessions = """old.session_id IN (
            WITH RECURSIVE lineage(id) AS (
                SELECT m.session_id UNION
                SELECT s.parent_session_id FROM sessions s JOIN lineage l ON s.id = l.id
                WHERE s.parent_session_id IS NOT NULL
            ) SELECT id FROM lineage)"""
    return f"""AND (typeof(m.timestamp) NOT IN ('integer', 'real') OR (
        m.timestamp >= ? AND NOT EXISTS (
            SELECT 1 FROM messages old WHERE {sessions} AND old.id < m.id
            AND old.role = m.role AND old.content = m.content AND old.timestamp = m.timestamp
        )))""", (cutoff,)


# A reply that is only Hermes's "[SILENT]" (a bot that read a scheduled job's or another bot's message and has nothing
# to add) says nothing, so it alerts nothing; the app draws no line for it either. Models also write their own one-line
# bracketed stand-in for it ("[Notification processed; no additional user-facing response.]", "(no user-facing
# response)", "*[No reply needed]*"): the same rule as the app's Hydration.isSilentWords, so neither draws nor alerts.
_SILENT_REPLY = re.compile(r"\s*\[\s*SILENT\s*\]\s*", re.IGNORECASE)
_SILENT_STAND_IN = re.compile(
    r"\b(?:no (?:additional|further) (?:\S+ ){0,2}(?:response|reply)|no (?:user[-\u2010\u2011 ]facing|visible) "
    r"(?:response|reply)|no (?:response|reply) (?:is )?(?:needed|required|necessary)|nothing (?:further |more )?to "
    r"(?:report|add|say))\b", re.IGNORECASE)
_CLOSERS = {"[": "]", "(": ")"}
# A group chat's member answers "(pass)" when it has nothing to add (the app's room prompt asks for exactly that, and
# the app shows no line for it). Its turn runs in a hidden session the app titles "Group: <room> · <thread>", so a
# pass there alerts nothing either; the app alerts a member's real room reply itself.
_ROOM_PASS = re.compile(r"\(?\s*pass\s*\)?\.?", re.IGNORECASE)
ROOM_TITLE_PREFIX = "Group: "


def room_pass(content) -> bool:
    return bool(_ROOM_PASS.fullmatch(str(content or "").strip()))


# Hermes's own silence markers (gateway/response_filters.py LIVE_GATEWAY_SILENT_MARKERS, the app's
# Hydration.silenceMarkers): a reply that is only "NO_REPLY" (a bot answering another bot's message) is silence too.
# Keep the three lists in step; the gateway's own rule is used as well when this process can import it.
SILENCE_MARKERS = frozenset({"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY", "[静默]", "静默", "[沉默]", "沉默"})


def _edge_punctuation(ch: str) -> bool:
    return ch not in "[]" and unicodedata.category(ch).startswith("P")  # a broken "[SILENT" isn't "SILENT"


def silence_marker(content) -> bool:
    """The gateway's is_intentional_silence_response: exactly a marker, give or take case, spaces and edge
    punctuation ("NO_REPLY.", "*NO_REPLY*"). Prose that mentions NO_REPLY is a reply."""
    text = str(content or "").strip()
    if not 0 < len(text) <= 64:
        return False
    core = text
    while core and _edge_punctuation(core[0]):
        core = core[1:]
    while core and _edge_punctuation(core[-1]):
        core = core[:-1]
    if any(" ".join(form.upper().split()) in SILENCE_MARKERS for form in (text, core)):
        return True
    try:
        from gateway.response_filters import is_intentional_silence_response
    except Exception:
        return False
    try:
        return bool(is_intentional_silence_response(text))
    except Exception:
        return False


def without_closing_marker(content: str) -> str:
    """"Here is the answer.\n\nNO_REPLY" alerts "Here is the answer.": the gateway delivers it so too
    (strip_trailing_silence_marker)."""
    head, _, tail = content.rstrip().rpartition("\n")
    return head.rstrip() if head.strip() and silence_marker(tail) else content


def silent_reply(content) -> bool:
    text = str(content or "")
    if _SILENT_REPLY.fullmatch(text) or silence_marker(text):
        return True
    text = text.strip()
    while len(text) > 2 and text[0] in "*_" and text[-1] == text[0]:  # "*(no reply needed)*" is the same stand-in
        text = text[1:-1]
    close = _CLOSERS.get(text[:1])
    if len(text) > 200 or not close or text[-1] != close:
        return False
    inside = text[1:-1]
    if text[0] in inside or close in inside or "\n" in inside:
        return False
    return bool(_SILENT_STAND_IN.search(text))


# A reply written to another bot, not to the owner: Hermes hands it back to the bot that wrote, and the app folds it
# into the "From Otto" line (UpdateGroups.Rows.writesToBot), so an alert for it opens a chat with nothing new in it
# (owner, 2026-11-11: "a notification … from a message that a bot sent to my inbox bot. … there was no message there
# for me"). The app's rule, from the same rows: the turn began with another bot's message ("Message from 🤖 otto
# (@otto): …"), and either that bot wrote first (this bot hadn't messaged it since the owner's last message or a
# scheduled job's report) or the reply opens by speaking to it by name ("Thanks, Otto. …"). A reply to a bot's answer
# to what this bot asked it still alerts unless it names that bot: it is the news that bot brought the owner.
_DELIVERY = re.compile(r"(?:Message from (?:🤖\s*)?([^:\n(]{1,64}?)(?:\s*\(@([a-z0-9][a-z0-9_-]{0,63})"
                       r"(?:@[a-zA-Z0-9][a-zA-Z0-9_-]{0,63})?\))?:\s*|\[Message from agent '([^']{1,64})'\]\s*)")
_PEER_TARGET = re.compile(r"\bpeer\s+dm\s+'?([^\s']+)")
_PROFILE_FLAG = re.compile(r"/hermes\s+-p\s+'?([^\s']+)'?\s*$")
_GREETINGS = ("hi|hey|hello|thanks|thank you|understood|got it|noted|ok|okay|confirmed|acknowledged|agreed|received|"
              "copy that|roger")
BOT_TALK_REACH = 80  # messages looked back for "this bot asked that bot first"


def _bot_handle(name: str) -> str:
    handle = str(name or "").rsplit("/", 1)[-1].strip("@ ").lower()
    return "hermes" if handle == "default" else handle  # the default bot is written to as "hermes"


def delivery_from(text) -> tuple[str, ...]:
    """The names of the bot whose message this is (its name and its handle), or () when it isn't a bot's message."""
    match = _DELIVERY.match(str(text or ""))
    if not match:
        return ()
    name = (match.group(1) or match.group(3) or "").strip()
    return tuple(dict.fromkeys(n for n in (name, match.group(2) or match.group(3) or name) if n))


def runner_target(text) -> str:
    """The bot a finished `message_agent` runner wrote to (the note that carries that bot's answer), or ""."""
    text = str(text or "")
    if not (text.startswith("[IMPORTANT:") and "bot_mode_dm.py" in text and "--run-delivery" in text):
        return ""
    command = next((line for line in text.split("\n") if line.startswith("Command:")), "")
    found = _PEER_TARGET.search(command) or _PROFILE_FLAG.search(command)
    return found.group(1) if found else ""


def speaks_to(names: Iterable[str], text) -> bool:
    """The app's BotDMs.speaksTo: the first sentence addresses one of these bots ("Thanks, Otto.", "@otto: done",
    "Otto, your diagnosis…"); "Otto found the cause" is about the bot, not to it."""
    opening = str(text or "").lstrip().lstrip("*_#>` \t\n")[:160].split("\n", 1)[0]
    opening = re.split(r"[.!?](?:\s|$)", opening, maxsplit=1)[0]
    opening = re.sub(r"[*_`]", "", opening)
    for name in {str(n).strip("@ ").lower() for n in names}:
        if len(name) < 2:
            continue
        bot = r"@?" + re.escape(name) + r"(?![\w-])"
        closes = r"\s*(?:[,:—–]|-\s|$)"
        patterns = (r"^" + bot + closes, r"^@" + re.escape(name) + r"(?![\w-])", r",\s*" + bot + closes,
                    r"^(?:" + _GREETINGS + r")[,\s]+" + bot + closes)
        if any(re.search(pattern, opening, re.IGNORECASE) for pattern in patterns):
            return True
    return False


def _messaged(tool_calls, handles: set[str]) -> bool:
    """One of these `message_agent` calls went to that bot."""
    if not tool_calls or "message_agent" not in tool_calls:
        return False
    try:
        calls = json.loads(tool_calls)
    except ValueError:
        return False
    for call in calls if isinstance(calls, list) else []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or function.get("name") != "message_agent":
            continue
        try:
            arguments = function.get("arguments")
            arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
        except ValueError:
            continue
        if isinstance(arguments, dict) and _bot_handle(arguments.get("target", "")) in handles:
            return True
    return False


def admitted_author(db: sqlite3.Connection, session: str, text) -> tuple[str, ...]:
    """The bot Hermes recorded as the author of this queued turn, for a request that came without the "Message from"
    label (a bot's scheduled job running the delivery itself): the app can't tell those from a background note, the
    gateway's own record can. () on a Hermes without that table."""
    try:
        rows = db.execute("SELECT payload_json FROM session_admissions WHERE target_session_id = ?"
                          " ORDER BY seq DESC LIMIT 12", (session,)).fetchall()
    except sqlite3.Error:
        return ()
    for (payload,) in rows:
        try:
            body = json.loads(payload)
            author = body["local_automation_v1"]["turn_author"]
        except (ValueError, KeyError, TypeError):
            continue
        if body.get("text") == text and isinstance(author, dict) and author.get("is_bot"):
            names = (str(author.get("name") or ""), str(author.get("id") or "").removeprefix("bot:"))
            return tuple(dict.fromkeys(n for n in names if n))
    return ()


# A turn that showed an alert card (notify_message) may end with no words of its own: the card is the news. Hermes
# writes such an ending as "(empty)" (its empty-reply sentinel) or the bot answers [SILENT]; either way the reply alert
# says what the card does, "<from>: <body>", instead of "(empty)", "New reply" or nothing.
ALERT_TOOL = "notify_message"


def says_nothing(content) -> bool:
    return silent_reply(content) or str(content or "").strip() in ("", "(empty)")


def _notify_args(tool_calls) -> list[dict]:
    """The arguments of the notify_message calls in one assistant row, direct or through Hermes's tool_call bridge."""
    try:
        calls = json.loads(tool_calls) if isinstance(tool_calls, str) else None
    except ValueError:
        return []
    found: list[dict] = []
    for call in calls if isinstance(calls, list) else []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        try:
            arguments = function.get("arguments")
            arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
        except ValueError:
            continue
        if function.get("name") == ALERT_TOOL:
            found.append(arguments)
        elif function.get("name") == "tool_call" and isinstance(arguments, dict):
            found += [c.get("arguments") for c in arguments.get("calls") or []
                      if isinstance(c, dict) and c.get("name") == ALERT_TOOL]
    return [a for a in found if isinstance(a, dict)]


def shown_alert(db: sqlite3.Connection, session: str, reply_id: int) -> str:
    """The alert card this reply's turn showed, as "<from>: <body>": its last notify_message call, once a call in the
    turn was shown (a refused card has nothing to say alone); "" for none."""
    try:
        start = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id = ? AND id < ? AND role = 'user'",
                           (session, reply_id)).fetchone()[0]
        turn = db.execute("SELECT role, content, tool_calls FROM messages WHERE session_id = ? AND id > ? AND id < ?"
                          " ORDER BY id", (session, start, reply_id)).fetchall()
    except sqlite3.Error:
        return ""
    if not any(role == "tool" and '"alert": "shown"' in str(content or "") for role, content, _ in turn):
        return ""
    lines = [alert_copy.alert_card_line(args) for role, _, calls in turn
             if role == "assistant" and ALERT_TOOL in str(calls or "") for args in _notify_args(calls)]
    return next((line for line in reversed(lines) if line), "")


def written_to_bot(db: sqlite3.Connection, session: str, reply_id: int, content) -> bool:
    """See the note above `_DELIVERY`. Any doubt (no prompt found, a database it can't read) alerts as before."""
    try:
        prompt = db.execute("SELECT id, content FROM messages WHERE session_id = ? AND id < ? AND role = 'user'"
                            " ORDER BY id DESC LIMIT 1", (session, reply_id)).fetchone()
        if not prompt:
            return False
        answered = runner_target(prompt[1])
        if answered:  # that bot's answer to this bot's own question
            return speaks_to((answered, _bot_handle(answered)), content)
        names = delivery_from(prompt[1]) or admitted_author(db, session, prompt[1])
        if not names:
            return False
        if speaks_to(names, content):
            return True
        handles = {_bot_handle(name) for name in names}
        earlier = db.execute("SELECT role, content, tool_calls FROM messages WHERE session_id = ? AND id < ?"
                             " AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?",
                             (session, prompt[0], BOT_TALK_REACH))
        for role, text, tool_calls in earlier:
            if role == "assistant":
                if _messaged(tool_calls, handles):
                    return False  # this bot asked first: the reply is the news it brought back
                continue
            text = str(text or "")
            if text.startswith("[Cronjob ") or not (text.startswith("[") or delivery_from(text)
                                                     or admitted_author(db, session, text)):
                break  # a scheduled job's report, or the owner's own message: the talk before it was about something else
        return True
    except (sqlite3.Error, TypeError):
        return False


class ReplyWatcher:
    """Reply alerts for every bot from one place. A hook runs only in processes whose profile loaded this plugin, and
    Hermes loads plugins per profile, so a bot's scheduled job (a `hermes chat -Q` child in its own profile posting
    to its Bot Chat) or any turn outside `hermes serve` would never alert. Every reply ends up in its profile's
    state.db, so the one process that has the plugin (the server Hermes HQ talks to) reads them all, read-only.
    Starts at each database's newest message: nothing from before it started alerts.

    A reply row written before its finish_reason (set to `stop` afterwards) would be passed over for good once the
    watcher moved past its id, so rows with no finish_reason yet are rechecked for ten minutes. How rows end, by
    finish_reason, is tallied in Health: a bot whose replies never end in `stop` shows there instead of just never
    alerting."""

    RECHECK_S = 600.0
    RECHECK_MAX = 256
    # [local-first] A chat's words on the way go to the phone at most this often (iOS rations background pushes).
    STEP_GAP_S = 45.0

    def __init__(self, root: Path, submit: Callable[[Push], None], sender: Callable[[str], str] = profile_sender,
                 health: Health | None = None, clock: Callable[[], float] = time.monotonic,
                 turn_ended: Callable[[str, str], None] | None = None):
        self.root, self.submit, self.sender, self.health, self.clock = Path(root), submit, sender, health, clock
        # [live-steps] (profile, session) of each chat whose turn just wrote its finished reply, silent ones too: its
        # Lock Screen card ends (LiveFeed.ended).
        self.turn_ended = turn_ended
        self.seen: dict[Path, int] = {}
        self.open: dict[Path, dict[int, float]] = {}
        self.stepped: dict[tuple, float] = {}   # [local-first] (profile, session) -> when its last step went

    def databases(self) -> list[tuple[str, Path]]:
        found = [("default", self.root / "state.db")]
        profiles = self.root / "profiles"
        if profiles.is_dir():
            found += [(home.name, home / "state.db") for home in sorted(profiles.iterdir()) if home.is_dir()]
        return [(name, path) for name, path in found if path.is_file()]

    def poll(self) -> int:
        """One pass over every profile; returns how many replies it alerted."""
        sent = 0
        now = self.clock()
        for profile, path in self.databases():
            pending = self.open.setdefault(path, {})
            try:
                with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
                    newest = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                    if path not in self.seen:
                        self.seen[path] = newest
                        continue
                    since = self.seen[path]
                    rows, endings, unended, steps = [], [], [], []
                    rooms: set[str] = set()
                    replay, replay_params = reply_history_filter(db, time.time() - self.RECHECK_S - 60.0)
                    if newest > since:
                        params = (since, newest, *replay_params)
                        rows = db.execute(_REPLIES_SQL.format(replay=replay), params).fetchall()
                        endings = db.execute(_ENDINGS_SQL.format(replay=replay), params).fetchall()
                        unended = [row[0] for row in db.execute(_OPEN_SQL.format(replay=replay), params)]
                        try:
                            steps = db.execute(_STEPS_SQL.format(replay=replay), params).fetchall()
                        except sqlite3.Error:
                            steps = []
                    if pending:
                        marks = ",".join("?" * len(pending))
                        rows += db.execute(f"SELECT m.id, m.session_id, m.content, s.source FROM messages m"
                                           f" JOIN sessions s ON s.id = m.session_id WHERE m.id IN ({marks})"
                                           f" AND m.finish_reason = 'stop' {replay} ORDER BY m.id",
                                           (*pending, *replay_params)).fetchall()
                    self.seen[path] = max(since, newest)
                    passes = sorted({session for _, session, content, _ in rows if room_pass(content)})
                    if passes:
                        marks = ",".join("?" * len(passes))
                        try:  # a database without titles has no rooms: its passes alert as before
                            rooms = {sid for (sid,) in db.execute(
                                f"SELECT id FROM sessions WHERE id IN ({marks}) AND substr(COALESCE(title, ''), 1, ?) = ?",
                                (*passes, len(ROOM_TITLE_PREFIX), ROOM_TITLE_PREFIX))}
                        except sqlite3.Error:
                            rooms = set()
                    to_bots = {row_id for row_id, session, content, _ in rows
                               if not silent_reply(content) and written_to_bot(db, session, row_id, content)}
                    cards = {row_id: card for row_id, session, content, _ in rows
                             if says_nothing(content) and (card := shown_alert(db, session, row_id))}
            except sqlite3.Error:
                continue  # busy, or not a Hermes database yet: next pass
            for row_id, *_ in rows:
                pending.pop(row_id, None)
            for row_id in unended:
                pending[row_id] = now
            for row_id, at in list(pending.items()):
                if now - at > self.RECHECK_S:
                    del pending[row_id]
            while len(pending) > self.RECHECK_MAX:
                del pending[next(iter(pending))]
            if self.health:
                for ending, count in endings:
                    self.health.record(f"replies:{ending}", count=count)
            if self.turn_ended:
                for session in dict.fromkeys(session for _, session, _, _ in sorted(rows)):
                    try:
                        self.turn_ended(profile, session)
                    except Exception:
                        log.debug(f"{NAME} live end skipped", exc_info=True)
            last: dict[str, tuple[str, str, int, bool]] = {}
            quiet: dict[str, tuple[str, str, int]] = {}   # [local-first] no alert, still kept on the phone
            for row_id, session, content, source in sorted(rows):
                card = cards.get(row_id, "")
                if not card and (silent_reply(content) or (session in rooms and room_pass(content))):
                    continue
                if row_id in to_bots:
                    # for another bot: nothing new for the owner (a reply to them in the same burst alerts)
                    quiet[session] = (without_closing_marker(str(content)), source, int(row_id or 0))
                    continue
                # a burst: its last reply
                last[session] = (card or without_closing_marker(str(content)), source, int(row_id or 0), bool(card))
            for row_id, session, content, source in sorted(steps):
                if session in quiet or silent_reply(content) or says_nothing(content):
                    continue
                if now - self.stepped.get((profile, session), -1e9) < self.STEP_GAP_S:
                    continue
                quiet[session] = (str(content), source, int(row_id or 0))
            for session, (content, source, row_id, is_card) in last.items():
                self.submit(Push("turnDone", session=session, profile=profile, sender=self.sender(profile),
                                 text=str(content)[:4000], outside=source if source in OUTSIDE_LABELS else "",
                                 row=row_id, card=is_card))
                sent += 1
            for session, (content, source, row_id) in quiet.items():
                if session in last or row_id <= 0:
                    continue  # the alert covers the chat: its app reads the rest on open
                self.stepped[(profile, session)] = now
                self.submit(Push("sync", session=session, profile=profile, sender=self.sender(profile),
                                 text=str(content)[:4000], outside=source if source in OUTSIDE_LABELS else "",
                                 row=row_id, settled=True))
            if len(self.stepped) > 512:
                self.stepped = {k: at for k, at in self.stepped.items() if now - at < self.STEP_GAP_S}
        return sent

    def run(self, interval: float = 4.0, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        while not stop.is_set():
            try:
                quiet_predecessor()  # it may load after this plugin did
                self.poll()
            except Exception:
                log.debug(f"{NAME} reply watcher pass failed", exc_info=True)
            stop.wait(interval)


_watcher_started = False


def start_reply_watcher(root: Path | None = None) -> bool:
    """In the server Hermes HQ talks to (dashboard/plugin_api.py). One watcher per machine: a lock file, released
    when its process exits, keeps a second server from alerting twice."""
    global _watcher_started
    if _watcher_started:
        return False
    try:
        if root is None:
            from hermes_constants import get_default_hermes_root  # outside Hermes (the plugin's tests): no watcher
            root = get_default_hermes_root()
        import fcntl
        lock = open(data_dir() / "reply-watcher.lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ImportError):
        return False
    _watcher_started = True
    dispatcher = Dispatcher(Store(data_dir() / "devices.db"))
    feed = LiveFeed(lambda: Store(data_dir() / "devices.db"), lineage=Lineage(lambda: root))
    watcher = ReplyWatcher(root, dispatcher.submit, health=dispatcher.health,
                           turn_ended=lambda profile, session: feed.ended(session, profile))
    thread = threading.Thread(target=watcher.run, name=f"{NAME}-replies", daemon=True)
    thread._push_lock = lock  # held for the process's life
    thread.start()
    return True


# A push Apple or the relay couldn't take for a moment is tried again after these waits (or the Retry-After it came
# with, up to a minute), then given up. A reply alert that would land over two minutes late is dropped instead.
RETRY_DELAYS = (2.0, 10.0, 30.0)
RETRY_AFTER_MAX = 60.0
REPLY_MAX_AGE = 120.0


def priority(push: Push) -> int:
    """Approvals and questions (and their withdrawals) before replies: an agent is waiting on them."""
    return 0 if push.kind in ("approval", "input", "device") else 1


class Dispatcher:
    """Hooks only enqueue (the approval hook blocks the agent thread); one daemon thread delivers, approvals first,
    for the life of the process (a thread that quit when idle could miss a push queued as it quit). Transient failures
    are retried (RETRY_DELAYS) without holding up other pushes; every outcome is counted in Health."""

    def __init__(self, store: Store, sender_factory: Callable = sender_from_env, debounce_s: float = 3.0,
                 clock: Callable[[], float] = time.monotonic):
        self.store, self.sender_factory, self.debounce_s, self.clock = store, sender_factory, debounce_s, clock
        self.health = Health(store.path)
        self.queue: queue.PriorityQueue = queue.PriorityQueue(maxsize=256)
        self.retries: list = []  # heap of (due, priority, seq, attempt, device_id, push); the delivery thread's alone
        self.last_turn: dict[str, float] = {}
        self.lineage = None   # [viewing] made on first use
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._seq = itertools.count()

    def submit(self, push: Push | None) -> None:
        if push is None:
            return
        now = self.clock()
        if push.kind == "turnDone":
            # Goal and auto-continue loops end several turns back to back: one alert per burst.
            with self._lock:
                if now - self.last_turn.get(push.session, -1e9) < self.debounce_s:
                    # [local-first] One alert per burst, but the burst's later reply still reaches the phone quietly.
                    push = as_sync(push)
                else:
                    self.last_turn[push.session] = now
                if len(self.last_turn) > 64:  # only sessions still inside their burst window matter
                    self.last_turn = {s: at for s, at in self.last_turn.items() if now - at < self.debounce_s}
        push.queued = push.queued or now
        try:
            self.queue.put_nowait((priority(push), next(self._seq), push))
        except queue.Full:
            log.warning(f"{NAME} queue full; dropping %s", push.kind)
            self.health.record("dropped:queue", f"Queue full; a {push.kind} alert was dropped")
            return
        with self._lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name=NAME, daemon=True)
                self.thread.start()

    def deliver(self, push: Push, attempt: int = 0, only: str = "") -> int:
        quiet_predecessor()  # one alert per event, even with dispatch-push still loaded beside this plugin
        sender = self.sender_factory()
        if sender is None:
            return 0
        push.queued = push.queued or self.clock()
        if push.settled and self.retries:
            # Answered: a retry of its alert would only put back what this withdraws.
            kept = [item for item in self.retries if item[5].request != push.request or item[5].settled]
            if len(kept) != len(self.retries):
                self.health.record("dropped:settled", "An approval was answered before its alert could be sent", len(self.retries) - len(kept))
                self.retries = kept
                heapq.heapify(self.retries)
        if push.kind == "turnDone" and not only and not push.to and self.being_read(push):
            # [viewing] The reply is on a screen in front of its person now: no device buzzes for it. Only replies:
            # an approval, a question or a task still alerts everywhere, because a bot is waiting on it.
            self.health.record("quiet:viewing", "A reply was already on screen on one of your devices, so no alert was sent")
            # [local-first] Still kept on every phone that asked for messages, quietly (the one reading it has it).
            return self.deliver(as_sync(push), attempt, only) if push.row > 0 and not push.card else 0
        sent = 0
        # [local-first] A quiet message skips the device it is on screen on (that one has it live).
        viewers = self.viewers(push) if push.kind == "sync" else set()
        for device in self.store.devices():
            if push.kind == "sync" and device.device_id in viewers:
                continue
            if (push.kind == "turnDone" and not push.card and push.row > 0 and not device.wants("turnDone")
                    and device.wants("sync")):
                # [local-first] Reply alerts off on this phone: the reply still reaches it, without a sound.
                if (device.topic == TOPIC and device.profile in ("*", push.profile)
                        and not (push.outside and not device.wants("outside"))
                        and not (only and device.device_id != only) and not (push.to and device.device_id != push.to)
                        and not (push.skip and device.device_id == push.skip)
                        and not (isinstance(sender, Relay) and not device.seal)):
                    sent += self._send(sender, device, as_sync(push), attempt)
                continue
            if (device.topic != TOPIC or device.profile not in ("*", push.profile)
                    or not device.wants(push.kind) or (push.outside and not device.wants("outside"))
                    or (only and device.device_id != only) or (push.to and device.device_id != push.to)
                    or (push.skip and device.device_id == push.skip)):
                continue
            # Registered before relay mode, without a key: the relay takes only sealed alerts.
            if isinstance(sender, Relay) and not device.seal:
                continue
            sent += self._send(sender, device, push, attempt)
        if sent and push.kind == "turnDone" and push.session and not push.settled:
            try:  # [read] so the first device to show the chat can clear this alert from the others
                self.store.note_alerted(push.session, push.profile)
            except Exception as error:
                log.info(f"{NAME} alerted mark failed (%s)", type(error).__name__)
        return sent

    def viewers(self, push: Push) -> set:
        """[local-first] The devices showing this push's chat now (or every chat of its bot, a desktop's '*')."""
        if not push.session:
            return set()
        try:
            rows = self.store.viewed(time.time())
            if not rows:
                return set()
            ancestors: frozenset = frozenset()
            if any(row[2] == push.profile and row[1] not in ("*", push.session) for row in rows):
                if self.lineage is None:
                    self.lineage = Lineage()
                _, ancestors = self.lineage.info(push.profile, push.session)
            return {row[0] for row in rows
                    if (row[1] == "*" and row[2] in ("*", push.profile))
                    or (row[2] == push.profile and (row[1] == push.session or row[1] in ancestors))}
        except Exception as error:
            log.info(f"{NAME} viewers check failed (%s)", type(error).__name__)
            return set()

    def being_read(self, push: Push) -> bool:
        """A device reports this reply's chat (or desktop-wide '*' presence) as active on screen now. The chat may have
        changed id mid-turn (compression): the id the device knows is then one of the new id's ancestors."""
        if not push.session:
            return False
        try:
            all_rows = self.store.viewed(time.time())
            if not all_rows:
                return False
            if any(row[1] == "*" and row[2] in ("*", push.profile) for row in all_rows):
                return True
            rows = [row for row in all_rows if row[2] == push.profile]
            if not rows:
                return False
            if any(row[1] == push.session for row in rows):
                return True
            if self.lineage is None:
                self.lineage = Lineage()
            _, ancestors = self.lineage.info(push.profile, push.session)
            return any(row[1] in ancestors for row in rows)
        except Exception as error:  # a check that can't be made never costs an alert
            log.info(f"{NAME} viewing check failed (%s)", type(error).__name__)
            return False

    def _send(self, sender, device: Device, push: Push, attempt: int) -> int:
        try:
            sender.send(device, push)
        except Gone:
            self.store.remove_token(device.token)
            self.health.record("gone", "A device's push token was retired")
            return 0
        except DeliveryError as error:
            if error.transient and attempt < len(RETRY_DELAYS):
                wait = RETRY_DELAYS[attempt]
                if error.retry_after is not None:
                    wait = min(max(wait, error.retry_after), RETRY_AFTER_MAX)
                heapq.heappush(self.retries, (self.clock() + wait, priority(push), next(self._seq), attempt + 1, device.device_id, push))
                self.health.record(f"retried:{error.code}", str(error))
                log.info(f"{NAME} delivery failed (%s); retrying in %.0f s", error, wait)
            else:
                self.health.record(f"failed:{error.code}", str(error))
                log.warning(f"{NAME} delivery failed: %s", error)
            return 0
        except Exception as error:  # delivery is best effort; never disturb the agent
            self.health.record("failed:error", f"{type(error).__name__}: {error}")
            log.warning(f"{NAME} delivery failed: %s", error)
            return 0
        self.health.record("sent")
        return 1

    def retry_due(self) -> int:
        """Sends the retries whose time has come; returns how many went."""
        sent, now = 0, self.clock()
        while self.retries and self.retries[0][0] <= now:
            _, _, _, attempt, device_id, push = heapq.heappop(self.retries)
            if push.kind == "turnDone" and now - push.queued > REPLY_MAX_AGE:
                self.health.record("dropped:stale", "A reply alert was dropped: too late to be useful")
                continue
            sent += self.deliver(push, attempt, device_id)
        return sent

    def _run(self) -> None:
        while True:
            try:
                wait = max(0.0, self.retries[0][0] - self.clock()) if self.retries else None
                try:
                    push = self.queue.get(timeout=wait)[2]
                except queue.Empty:
                    push = None
                if push is not None:
                    self.deliver(push)
                self.retry_due()
            except Exception:
                log.warning(f"{NAME} delivery pass failed", exc_info=True)


# ---------------------------------------------------------------------------
# [live-steps] Pushing a turn's steps to its Lock Screen card (0.9.22)
# ---------------------------------------------------------------------------

def _hermes_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root()


class Lineage:
    """A chat can change id in the middle of a turn: compression carries it on in a new session row whose parent ended
    with ``end_reason = 'compression'``. The app registered the id it knew; the hook then sees the new one. This reads
    a session's compression ancestors (and its source: a helper's own session, ``subagent``, is never the bot's turn)
    from the bot's state.db, read-only, once per session id."""

    HOPS = 4
    LIMIT = 256

    def __init__(self, root: Callable[[], Path] = _hermes_root):
        self.root = root
        self.known: dict = {}

    def path(self, profile: str) -> Path:
        root = Path(self.root())
        return root / "state.db" if profile in ("", "default") else root / "profiles" / profile / "state.db"

    def info(self, profile: str, session: str) -> tuple:
        """(source, frozenset of ancestor ids) for ``session``; ("", ∅) when it can't be read."""
        key = (profile, session)
        if key in self.known:
            return self.known[key]
        nothing = ("", frozenset())
        if not session or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile or "default"):
            return nothing
        path = self.path(profile)
        if not path.is_file():
            return nothing
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)) as db:
                row = db.execute("SELECT source, parent_session_id FROM sessions WHERE id = ?", (session,)).fetchone()
                if row is None:
                    return nothing  # not written yet: asked again next time
                source, parent = row
                ancestors = []
                settled = not parent
                while parent and len(ancestors) < self.HOPS:
                    up = db.execute("SELECT end_reason, parent_session_id FROM sessions WHERE id = ?", (parent,)).fetchone()
                    if up is None or up[0] != "compression":
                        break
                    ancestors.append(str(parent))
                    parent = up[1]
                settled = settled or bool(ancestors)
        except sqlite3.Error:
            return nothing
        found = (str(source or ""), frozenset(ancestors))
        if settled:  # a parent not (yet) marked compressed is asked again: its mark may land a moment later
            if len(self.known) >= self.LIMIT:
                self.known.pop(next(iter(self.known)))
            self.known[key] = found
        return found


    def chat(self, profile: str, session: str) -> str:
        """The chat a person has open for ``session``: a helper's own working session (``delegate_task``: marked
        ``_delegate_from``, or source ``subagent``) answers with the chat that started it, a helper of a helper with
        the first one. An alert that names the helper's session opens a page with only the helper's errand on it and
        no card to answer (tester, 2026-11-14: "redirected me to an empty session"); the approval waits in the chat
        above. Anything else, or a row that can't be read, is ``session`` itself."""
        if not session or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile or "default"):
            return session
        path = self.path(profile)
        if not path.is_file():
            return session
        found = session
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)) as db:
                for _ in range(self.HOPS):
                    row = db.execute("SELECT source, parent_session_id, json_extract(model_config, '$._delegate_from')"
                                     " FROM sessions WHERE id = ?", (found,)).fetchone()
                    if row is None:
                        break
                    source, parent, started_by = row
                    above = str(started_by or (parent if source == "subagent" else "") or "")
                    if not above or above == found:
                        break
                    found = above
        except sqlite3.Error:
            return session
        return found


class LiveFeed:
    """The steps a bot takes, pushed to the Lock Screen cards the app registered (PUT /live): each new step (from
    ``pre_tool_call``, in the process running the turn) updates its card, at most one push per activity every 3 s with
    the last step always landing (live_steps.Pacer); the turn's end (``on_session_end``, or the server's ReplyWatcher
    seeing the finished reply) ends the card Done. Hooks only queue (``step``, ``ended``): one daemon thread reads the
    rows, words the step and sends, so nothing here delays a tool or raises into Hermes. Step words, arguments and
    tokens are never logged.

    A card is matched to a turn by its chat (the row's ``session``, or one it was compressed from: Lineage); a row
    without a chat matches any turn of its bot except a helper's. Updates that fail are dropped (the next step sends the
    whole trail again); an end that fails for a moment is tried once more. Steps go at priority 5, the end at 10 and
    again ``LIVE_END_AGAIN_S`` later at 5 (iOS rations priority-10 pushes; see live_steps.Pacer)."""

    def __init__(self, store: Callable[[], "Store"], sender_factory: Callable = sender_from_env,
                 clock: Callable[[], float] = time.time, lineage: Lineage | None = None):
        self._store_factory, self._store, self._health = store, None, None
        self.sender_factory, self.clock = sender_factory, clock
        self.lineage = lineage or Lineage()
        self.pacer = live_steps.Pacer()
        self.inbox: queue.Queue = queue.Queue(maxsize=256)
        self.retries: list = []  # heap of (due, seq, row, priority, ended): an end to send (again)
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._seq = itertools.count()
        self._idle: tuple | None = None  # the store's file signature when it last held no live rows

    @property
    def store(self) -> "Store":
        if self._store is None:
            self._store = self._store_factory()
        return self._store

    @property
    def health(self) -> Health:
        if self._health is None:
            self._health = Health(self.store.path)
        return self._health

    # Hooks (any thread): queue it, nothing more.

    def step(self, tool_name, args, session, profile) -> None:
        if live_steps.is_silent(tool_name):
            return
        self._put(("step", str(tool_name or ""), dict(args) if isinstance(args, dict) else {}, str(session or ""),
                   str(profile or "default")))

    def ended(self, session, profile) -> None:
        self._put(("end", str(session or ""), str(profile or "default")))

    def _put(self, item: tuple) -> None:
        try:
            self.inbox.put_nowait(item)
        except queue.Full:
            return
        with self._lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name=f"{NAME}-live", daemon=True)
                self.thread.start()

    def _run(self) -> None:
        while True:
            try:
                due = self.next_due()
                wait = None if due is None else max(0.0, due - self.clock())
                try:
                    item = self.inbox.get(timeout=wait)
                except queue.Empty:
                    item = None
                if item is not None:
                    self.handle(item)
                self.flush()
            except Exception:
                log.debug(f"{NAME} live pass failed", exc_info=True)

    def handle(self, item: tuple) -> int:
        if item[0] == "step":
            return self.on_step(*item[1:])
        return self.on_end(*item[1:])

    def next_due(self) -> float | None:
        dues = [at for at in (self.pacer.next_due(), self.retries[0][0] if self.retries else None) if at is not None]
        return min(dues) if dues else None

    # The delivery thread's own (tests call these directly).

    def _signature(self) -> tuple:
        out = []
        for path in (self.store.path, Path(f"{self.store.path}-wal")):
            try:
                st = os.stat(path)
                out.append((st.st_mtime_ns, st.st_size))
            except OSError:
                out.append(None)
        return tuple(out)

    def rows(self, session: str, profile: str) -> list:
        """The cards a turn in ``session`` of ``profile`` is for. While the store has no live rows at all and hasn't
        changed since, nothing is read."""
        if self._idle is not None and self._idle == self._signature():
            return []
        signature = self._signature()
        rows = self.store.live_for(session, profile)
        if not rows and self.store.live_count() == 0:
            self._idle = signature
            return []
        self._idle = None
        now = self.clock()
        fresh = []
        for row in rows:
            if now - row.registered_at > LIVE_MAX_AGE_S:
                self.store.remove_live(*row.key)
                self.pacer.forget(row.key)
            else:
                fresh.append(row)
        matched = [row for row in fresh if row.session and row.session == session]
        others = [row for row in fresh if row.profile == profile and row not in matched]
        if not others:
            return matched
        source, ancestors = self.lineage.info(profile, session) if session else ("", frozenset())
        matched += [row for row in others if row.session and row.session in ancestors]
        if source != "subagent":
            matched += [row for row in others if not row.session]
        return matched

    def on_step(self, tool_name: str, args: dict, session: str, profile: str) -> int:
        """A tool starts: each card it is for names it, pushed now or when its gap is up. Returns pushes sent now."""
        if live_steps.is_silent(tool_name):
            return 0
        rows = self.rows(session, profile)
        if not rows:
            return 0
        words = live_steps.phrase(tool_name, args)
        now, sent = self.clock(), 0
        for row in rows:
            if not row.trail.follow(words):
                continue
            if not self.store.save_trail(row.device_id, row.activity_id, row.trail):
                continue  # withdrawn meanwhile
            if self.pacer.offer(row.key, now):
                sent += self._deliver(row, "update", row.trail, self.pacer.sent(row.key, now))
        return sent

    def on_end(self, session: str, profile: str) -> int:
        """The turn ended: its cards end Done, the step it was on a finished one, and their rows go. Only the process
        whose delete took a row sends its end (the turn's own process and the server may both hear the end)."""
        sent = 0
        for row in self.rows(session, profile):
            if not self.store.remove_live(*row.key):
                continue
            self.pacer.forget(row.key)
            ended = self.clock()
            heapq.heappush(self.retries, (ended + LIVE_END_AGAIN_S, next(self._seq), row, 5, ended))
            sent += self._deliver(row, "end", row.trail.settled(), 10, ended=ended)
        return sent

    def flush(self) -> int:
        """Trailing updates whose gap is up (the card's trail as stored now), and ends to send again."""
        now, sent = self.clock(), 0
        for key in self.pacer.take_due(now):
            row = self.store.live_row(*key)
            if row is not None:
                sent += self._deliver(row, "update", row.trail, self.pacer.sent(key, now))
        while self.retries and self.retries[0][0] <= now:
            _, _, row, priority, ended = heapq.heappop(self.retries)
            sent += self._deliver(row, "end", row.trail.settled(), priority, retry=False, ended=ended)
        return sent

    def _deliver(self, row: LiveRow, event: str, trail, priority: int, retry: bool = True, ended: float | None = None) -> int:
        sender = self.sender_factory()
        if sender is None:
            return 0
        device = self.store.get(row.device_id)
        if device is None or (isinstance(sender, Relay) and not device.seal):
            self._drop(row)  # the phone unregistered, or can't take sealed pushes
            return 0
        now = self.clock()
        ended = now if ended is None else ended
        expires = int(ended) + live_linger(row, ended) if event == "end" else None
        try:
            sender.send_live(device, row.token, live_payload(row, trail, event, now, device, ended=ended), priority,
                             expires=expires)
        except LiveGone as gone:
            self._drop(row)
            self.health.record("live:gone", f"A Live Activity's push token was retired ({gone})")
            return 0
        except DeliveryError as error:
            if event == "end" and retry and error.transient:
                wait = RETRY_DELAYS[0]
                if error.retry_after is not None:
                    wait = min(max(wait, error.retry_after), RETRY_AFTER_MAX)
                heapq.heappush(self.retries, (now + wait, next(self._seq), row, priority, ended))
                self.health.record(f"live:retried:{error.code}", str(error))
            else:
                self.health.record(f"live:failed:{error.code}", str(error))
            log.info(f"{NAME} Live Activity {event} not sent (%s)", error)
            return 0
        except Exception as error:  # best effort; never disturb the agent
            self.health.record("live:failed:error", type(error).__name__)
            log.info(f"{NAME} Live Activity {event} not sent (%s)", type(error).__name__)
            return 0
        self.health.record("live:end-again" if event == "end" and priority == 5 else f"live:{event}")
        return 1

    def _drop(self, row: LiveRow) -> None:
        """Nothing more goes to this card: its row, its pacing and any end still to send."""
        self.store.remove_live(*row.key)
        self.pacer.forget(row.key)
        kept = [item for item in self.retries if item[2].key != row.key]
        if len(kept) != len(self.retries):
            self.retries = kept
            heapq.heapify(self.retries)



# ---------------------------------------------------------------------------
# [local-first] Every message on the phone as it is written, like a messaging app (app 1.0.9 build 131+).
# ---------------------------------------------------------------------------
# A reply alert carries its whole reply (sealed) when it fits, else `long` and a fetch pass: the notification
# extension reads the reply in full (GET /fetch, the pass as its bearer) inside its 30 s and keeps it on the phone.
# A message that doesn't alert goes as a quiet background push (kind "sync", opt-in). Opening the app, one call
# (GET /sync) brings every message and chat change since the phone's cursor, across every bot.

FETCH_TTL_S = 24 * 3600          # a pass lives as long as the phone keeps an alert's reply (PushReplyInbox.lifetime)
FETCH_PREFIX = "hqpf1"
FETCH_ROUTE = "/api/plugins/hermes-hq-push/fetch"
FETCH_PROVIDER = "hq-push-fetch"
FETCH_SCOPE = "hq-push:fetch"
SYNC_ROWS_MAX = 200
SYNC_BYTES_MAX = 400_000
SYNC_TEXT_MAX = 16_000
_PROFILE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_.:@-]{1,200}")


def as_sync(push: Push) -> Push:
    """The quiet copy of a reply alert: the same message, as a background push the phone keeps without a sound."""
    return Push("sync", session=push.session, profile=push.profile, sender=push.sender, text=push.text,
                outside=push.outside, to=push.to, skip=push.skip, queued=push.queued, row=push.row, settled=True)


def _fetch_key(root: Path) -> bytes:
    return hmac.new(_secret(root), b"hermes-hq-push fetch pass v1", hashlib.sha256).digest()


def fetch_token(root: Path, device_id: str, now: float | None = None, ttl: float = FETCH_TTL_S) -> str:
    """A pass for one device to read its own alerts' rows until it expires. Only ever sent sealed to that device."""
    check_device_id(device_id)
    exp = int((time.time() if now is None else now) + ttl)
    sig = hmac.new(_fetch_key(root), f"{device_id}\n{exp}".encode(), hashlib.sha256).hexdigest()[:40]
    return f"{FETCH_PREFIX}.{device_id}.{exp}.{sig}"


def fetch_token_device(root: Path, token: str, now: float | None = None) -> str | None:
    """The device a valid, unexpired pass is for; None for anything else (never raises)."""
    try:
        prefix, device_id, exp, sig = str(token or "").split(".")
        if prefix != FETCH_PREFIX or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", device_id) or not exp.isdigit():
            return None
        if int(exp) <= (time.time() if now is None else now):
            return None
        want = hmac.new(_fetch_key(root), f"{device_id}\n{exp}".encode(), hashlib.sha256).hexdigest()[:40]
        return device_id if hmac.compare_digest(want, sig) else None
    except Exception:
        return None


def profile_db(hermes_root: Path, profile: str) -> Path | None:
    if profile in ("", "default"):
        return Path(hermes_root) / "state.db"
    if not _PROFILE_NAME.fullmatch(profile) or profile in (".", ".."):
        return None
    return Path(hermes_root) / "profiles" / profile / "state.db"


def _row_text(content) -> str:
    text = without_closing_marker(str(content or "")).strip()
    return text[:SYNC_TEXT_MAX]


def fetch_body(root: Path, hermes_root: Path, device_id: str, profile: str, session: str, row: int) -> dict:
    """GET /fetch: one stored reply of one of this device's chats, sealed with the device's own key."""
    device = Store(root / "devices.db").get(device_id)
    if device is None or not device.seal or not device.previews:
        raise RouteError(403, "This device can't read messages here.")
    if device.profile not in ("*", profile) or not _SESSION_ID.fullmatch(session or "") or not isinstance(row, int) or row <= 0:
        raise RouteError(400, "Invalid message.")
    path = profile_db(hermes_root, profile)
    if path is None or not path.is_file():
        raise RouteError(404, "No such message.")
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
        found = db.execute(f"SELECT m.id, m.session_id, m.content, m.timestamp, m.finish_reason FROM messages m"
                           f" JOIN sessions s ON s.id = m.session_id WHERE m.id = ? AND m.session_id = ? AND {_APP_REPLY}",
                           (row, session)).fetchone()
    if found is None or silent_reply(found[2]):
        raise RouteError(404, "No such message.")
    rows = [{"row": int(found[0]), "session": found[1], "profile": profile, "text": _row_text(found[2]),
             "at": found[3] if isinstance(found[3], (int, float)) else None, "final": found[4] == "stop"}]
    return {"ok": True, "seal": seal_box({"rows": rows}, seal_key(device.seal))}


def sync_cursor_decode(cursor: str) -> dict | None:
    """The marks a cursor names ({profile: last row id}); None for no cursor or one this server didn't make."""
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        body = json.loads(raw)
        marks = body.get("m") if isinstance(body, dict) and body.get("v") == 1 else None
        if not isinstance(marks, dict):
            return None
        return {p: int(v) for p, v in marks.items()
                if isinstance(p, str) and _PROFILE_NAME.fullmatch(p) and isinstance(v, int) and v >= 0}
    except Exception:
        return None


def sync_cursor_encode(marks: dict) -> str:
    raw = json.dumps({"v": 1, "m": marks}, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


_SYNC_SQL = f"""SELECT m.id, m.session_id, m.content, m.timestamp, m.finish_reason FROM messages m
  JOIN sessions s ON s.id = m.session_id
  WHERE m.id > ? AND m.id <= ? AND (m.finish_reason IN ('stop', 'tool_calls')) AND {_APP_REPLY} {{replay}}
  ORDER BY m.id LIMIT ?"""


def sync_body(hermes_root: Path, cursor: str = "", limit: int = SYNC_ROWS_MAX) -> dict:
    """GET /sync: every bot's new messages and the chats they changed since `cursor`, oldest first, in one answer.
    No cursor (or one from another server): nothing old, just a cursor at now. `more`: ask again with the new cursor."""
    limit = max(1, min(int(limit or SYNC_ROWS_MAX), SYNC_ROWS_MAX))
    marks = sync_cursor_decode(cursor)
    fresh = marks is None
    marks = dict(marks or {})
    watcher = ReplyWatcher(hermes_root, submit=lambda _push: None)
    messages: list[dict] = []
    touched: dict[tuple, dict] = {}
    budget, more = SYNC_BYTES_MAX, False
    for profile, path in watcher.databases():
        try:
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as db:
                newest = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                since = marks.get(profile)
                if fresh or since is None or since > newest:
                    marks[profile] = newest   # a new bot, or a database that started over: from now on
                    continue
                if newest <= since or more:
                    continue
                room = limit - len(messages)
                if room <= 0:
                    more = True
                    continue
                replay, replay_params = reply_history_filter(db, 0.0)
                rows = db.execute(_SYNC_SQL.format(replay=replay), (since, newest, *replay_params, room + 1)).fetchall()
                last = since
                for index, (row_id, session, content, at, finish) in enumerate(rows):
                    if index >= room or budget <= 0:
                        more = True
                        break
                    last = int(row_id)
                    if silent_reply(content) or says_nothing(content):
                        continue
                    text = _row_text(content)
                    if not text:
                        continue
                    budget -= len(text.encode()) + 160
                    messages.append({"profile": profile, "session": session, "row": int(row_id), "text": text,
                                     "at": at if isinstance(at, (int, float)) else None, "final": finish == "stop"})
                    seen = touched.setdefault((profile, session), {"last_active": None, "row": 0})
                    seen["row"] = max(seen["row"], int(row_id))
                    if isinstance(at, (int, float)):
                        seen["last_active"] = max(seen["last_active"] or 0, at)
                marks[profile] = last if more else newest
                sessions = sorted({s for (p, s) in touched if p == profile})
                for start in range(0, len(sessions), 200):
                    chunk = sessions[start:start + 200]
                    names = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
                    cols = [c for c in ("title", "last_read_at", "message_count", "source") if c in names]
                    for found in db.execute(f"SELECT id, {', '.join(cols) or 'NULL'} FROM sessions WHERE id IN"
                                            f" ({','.join('?' * len(chunk))})", chunk):
                        info = dict(zip(cols, found[1:]))
                        seen = touched[(profile, found[0])]
                        seen.update({k: info.get(k) for k in cols})
        except sqlite3.Error:
            continue   # busy or not a Hermes database yet: its mark stays, the next call reads it
    chats = []
    for (profile, session), seen in touched.items():
        active, read_at = seen.get("last_active"), seen.get("last_read_at")
        chats.append({"profile": profile, "session": session, "row": seen["row"], "title": seen.get("title"),
                      "last_active": active, "message_count": seen.get("message_count"),
                      "unread": bool(isinstance(read_at, (int, float)) and isinstance(active, (int, float)) and active > read_at)})
    return {"ok": True, "cursor": sync_cursor_encode(marks), "fresh": fresh, "more": more,
            "messages": messages, "sessions": chats}
