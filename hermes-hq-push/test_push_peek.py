"""[push-peek] A reply alert tells the phone the reply, so a tap shows it before the app has read anything."""
import base64
import json

import push
from push import Device, Push, sealed, unseal


def _device(previews=True, seal=True):
    key = base64.b64encode(bytes(range(32))).decode() if seal else ""
    return Device("d1", "tok", "production", "app.example", "default", {}, previews=previews, seal=key, account="acct")


def test_sealed_reply_alert_carries_its_whole_text_and_row():
    p = Push("turnDone", session="s1", profile="default", sender="Otto", text="**Done.** The venue confirmed Friday.", row=812)
    box, _ = p.for_device(_device())
    inner = unseal(box, push.seal_key(_device().seal))
    assert inner["dispatch"]["text"] == "**Done.** The venue confirmed Friday."
    assert inner["dispatch"]["row"] == 812
    assert box["aps"]["alert"] == push.SEALED_ALERT  # nothing readable outside


def test_plain_and_previews_off_alerts_never_carry_text():
    p = Push("turnDone", session="s1", profile="default", sender="Otto", text="Private words", row=5)
    plain, _ = p.for_device(_device(seal=False))
    assert "text" not in plain["dispatch"] and plain["dispatch"]["row"] == 5
    off = unseal(p.for_device(_device(previews=False))[0], push.seal_key(_device().seal))
    assert "text" not in off["dispatch"] and "row" not in off["dispatch"]


def test_card_alerts_and_oversized_text_fall_back_to_the_preview():
    card = Push("turnDone", session="s1", profile="default", sender="Otto", text="Pick a time", row=9, card=True)
    inner = unseal(card.for_device(_device())[0], push.seal_key(_device().seal))
    assert inner["dispatch"].get("card") == 1 and "text" not in inner["dispatch"]
    big = Push("turnDone", session="s1", profile="default", sender="Otto", text="word " * 800, row=9)
    box, _ = big.for_device(_device())
    assert len(json.dumps(box, separators=(",", ":")).encode()) <= 4096
    assert "text" not in unseal(box, push.seal_key(_device().seal))["dispatch"]
