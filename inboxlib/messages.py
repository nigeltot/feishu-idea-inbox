"""Read new messages from the inbox group, continuing from where the last run stopped."""
import datetime as dt
import json

from .core import Lark, fmt_dt, now, tz


def _ts_ms(m):
    v = m.get("create_time") or m.get("created_at") or m.get("time")
    if v is None:
        return 0
    if isinstance(v, (int, float)) or str(v).isdigit():
        n = int(v)
        return n if n > 10 ** 12 else n * 1000
    try:
        return int(dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        pass
    try:  # "2026-12-07 20:01:02" style, local time
        return int(dt.datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S").timestamp() * 1000)
    except ValueError:
        return 0


def _text_of(m):
    c = m.get("content")
    if c is None:
        c = (m.get("body") or {}).get("content")
    if isinstance(c, str):
        try:
            c2 = json.loads(c)
        except (json.JSONDecodeError, TypeError):
            return c
        c = c2
    return _flatten(c).strip()


def _flatten(c):
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(_flatten(x) for x in c) if c and not isinstance(c[0], list) else "\n".join(_flatten(x) for x in c)
    if isinstance(c, dict):
        if "text" in c and isinstance(c["text"], str):
            return c["text"]
        if c.get("tag") == "a":
            return c.get("href") or c.get("text", "")
        parts = []
        if c.get("title"):
            parts.append(c["title"])
        for k in ("content", "elements", "zh_cn", "en_us"):
            if k in c:
                parts.append(_flatten(c[k]))
        if c.get("file_name"):
            parts.append("[文件] " + c["file_name"])
        if c.get("image_key") and not parts:
            parts.append("[图片]")
        return "\n".join(p for p in parts if p)
    return str(c)


def _sender_is_bot(m):
    s = m.get("sender") or {}
    st = (s.get("sender_type") or s.get("type") or m.get("sender_type") or "").lower()
    return st in ("app", "bot")


def _link(chat_id, m):
    if m.get("message_app_link"):
        return m["message_app_link"]
    pos = m.get("message_position") or m.get("position")
    base = "https://applink.feishu.cn/client/chat/open?openChatId=%s" % chat_id
    return base + ("&position=%s" % pos if pos not in (None, "") else "")


def fetch_new_messages(cfg, cursor, lookback_hours=24):
    """Return (messages, cursor_after). Cursor = {last_ms, last_time, seen_ids}.

    Reads in ascending time order from the cursor. Messages at exactly the cursor
    millisecond are de-duplicated with seen_ids, so a missed day is simply read
    next time and nothing is read twice.
    """
    lark = Lark(cfg.get("profile", ""))
    if cursor and cursor.get("last_ms"):
        start_ms = int(cursor["last_ms"])
        seen = set(cursor.get("seen_ids") or [])
    else:
        start_ms = int((now(cfg) - dt.timedelta(hours=lookback_hours)).timestamp() * 1000)
        seen = set()
    start_iso = dt.datetime.fromtimestamp(start_ms / 1000, tz(cfg)).isoformat(timespec="seconds")
    raw, token = [], None
    for _ in range(100):  # at most 5000 messages per run
        args = ["im", "+chat-messages-list", "--chat-id", cfg["chat_id"], "--start", start_iso,
                "--order", "asc", "--page-size", "50", "--no-reactions"]
        if token:
            args += ["--page-token", token]
        data = lark.run(args, as_="user")
        batch = data.get("messages") or data.get("items") or []
        raw.extend(batch)
        token = data.get("page_token") or data.get("next_page_token")
        if not (data.get("has_more") and token):
            break
    msgs = []
    last_ms, last_ids = start_ms, set(seen)
    for m in raw:
        mid = m.get("message_id") or m.get("id")
        ms = _ts_ms(m)
        if not mid or mid in seen or ms < start_ms:
            continue
        if m.get("deleted") or _sender_is_bot(m) or (m.get("msg_type") == "system"):
            pass
        else:
            text = _text_of(m)
            if text:
                msgs.append({
                    "message_id": mid,
                    "time": fmt_dt(dt.datetime.fromtimestamp(ms / 1000, tz(cfg))),
                    "msg_type": m.get("msg_type") or m.get("message_type") or "",
                    "text": text,
                    "link": _link(cfg["chat_id"], m),
                })
        if ms > last_ms:
            last_ms, last_ids = ms, {mid}
        elif ms == last_ms:
            last_ids.add(mid)
    cursor_after = {"last_ms": last_ms,
                    "last_time": fmt_dt(dt.datetime.fromtimestamp(last_ms / 1000, tz(cfg))),
                    "seen_ids": sorted(last_ids)}
    return msgs, cursor_after
