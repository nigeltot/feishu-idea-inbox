"""Config, state, lock and table helpers shared by all commands."""
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import time

from .lark import Lark, LarkError, cell_text, rows_from_table_data

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "config.json")
STATE_DIR = os.path.join(ROOT, "state")
WORK_DIR = os.path.join(ROOT, "work")

# ---- table schema (15 fields). Order matters: first one is the primary field.
TYPES = ["待办", "想法", "学习资料"]
BASIS = ["标签指定", "推断", "人工确认"]
STATUSES = ["新", "已领取", "处理中", "搁置", "完成", "不做"]
FINAL = {"完成", "搁置", "不做"}


def schema(owners):
    return [
        {"type": "text", "name": "事项", "description": "一句话标题，动词开头"},
        {"type": "text", "name": "条目编号", "description": "S- 加 12 位，由来源键算出，用来去重和领取"},
        {"type": "text", "name": "原话", "description": "群里属于这一项的原话片段"},
        {"type": "text", "name": "消息链接", "style": {"type": "url"}},
        {"type": "datetime", "name": "收件时间", "style": {"format": "yyyy/MM/dd HH:mm"}},
        {"type": "select", "name": "类型", "multiple": False, "options": [{"name": x} for x in TYPES]},
        {"type": "select", "name": "负责方", "multiple": False,
         "options": [{"name": x} for x in owners], "description": "留空 = 待分派"},
        {"type": "select", "name": "项目", "multiple": False, "options": [{"name": "默认"}],
         "description": "进阶用：负责方名下的项目，一个 AI 时可不填"},
        {"type": "select", "name": "分派依据", "multiple": False, "options": [{"name": x} for x in BASIS]},
        {"type": "select", "name": "状态", "multiple": False, "options": [{"name": x} for x in STATUSES]},
        {"type": "text", "name": "领取会话", "description": "领取时写：对话名｜会话 ID"},
        {"type": "text", "name": "处理结果", "description": "成果位置，或搁置 / 不做的原因；改派会追加一行留痕"},
        {"type": "datetime", "name": "截止", "style": {"format": "yyyy/MM/dd HH:mm"}},
        {"type": "text", "name": "关联飞书任务"},
        {"type": "text", "name": "来源键", "description": "群 ID:消息 ID:拆项序号，用于去重"},
    ]


# ---- config / state
def load_config(required=("chat_id", "base_token", "table_id")):
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit("还没有 config.json。先运行：python3 inbox.py init")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    missing = [k for k in required if not cfg.get(k)]
    if missing:
        raise SystemExit("config.json 缺少：%s（按 SETUP.md 补齐）" % "、".join(missing))
    cfg.setdefault("agent_name", "AI")
    cfg.setdefault("owners", ["AI", "我"])
    cfg.setdefault("utc_offset_hours", 8)
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")


def read_state(name, default):
    p = os.path.join(STATE_DIR, name)
    if not os.path.exists(p):
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def write_state(name, value):
    os.makedirs(STATE_DIR, exist_ok=True)
    p = os.path.join(STATE_DIR, name)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


@contextlib.contextmanager
def lock(timeout=60):
    """One file lock shared by ingest and claim, so they never edit a row at the same time."""
    os.makedirs(STATE_DIR, exist_ok=True)
    fd = open(os.path.join(STATE_DIR, ".lock"), "w")
    start = time.time()
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() - start > timeout:
                raise SystemExit("等锁超时：另一个整理或领取还在跑，稍后再试")
            time.sleep(1)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


# ---- time
def tz(cfg):
    return dt.timezone(dt.timedelta(hours=cfg.get("utc_offset_hours", 8)))


def now(cfg):
    return dt.datetime.now(tz(cfg))


def fmt_dt(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def parse_local(s, cfg):
    """Accept 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM[:SS]' or ISO with offset."""
    s = (s or "").strip()
    if not s:
        return None
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s, f)
            if f == "%Y-%m-%d":
                d = d.replace(hour=18)  # 只写了日期：默认当天 18:00 到期
            return d.replace(tzinfo=tz(cfg))
        except ValueError:
            pass
    try:
        d = dt.datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=tz(cfg))
    except ValueError:
        raise SystemExit("看不懂的时间：%s（用 YYYY-MM-DD HH:MM）" % s)


def entry_id(source_key):
    return "S-" + hashlib.sha256(source_key.encode("utf-8")).hexdigest()[:12].upper()


# ---- table access
class Table:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lark = Lark(cfg.get("profile", ""))
        self.base = cfg["base_token"]
        self.table = cfg["table_id"]

    def _common(self):
        return ["--base-token", self.base, "--table-id", self.table]

    def query(self, conditions, logic="and", limit=200):
        args = ["base", "+record-list"] + self._common() + ["--limit", str(limit)]
        if conditions:
            args += ["--filter-json", json.dumps({"logic": logic, "conditions": conditions}, ensure_ascii=False)]
        data = self.lark.run(args, as_="user")
        return [normalize_row(r) for r in rows_from_table_data(data)]

    def get(self, eid):
        rows = self.query([["条目编号", "==", eid]])
        return rows[0] if rows else None

    def create(self, fields):
        data = self.lark.run(["base", "+record-upsert"] + self._common()
                             + ["--json", json.dumps(fields, ensure_ascii=False)], as_="user")
        rid = _find_record_id(data)
        if not rid and fields.get("条目编号"):
            row = self.get(fields["条目编号"])
            rid = row and row["_record_id"]
        return rid

    def update(self, record_id, fields):
        self.lark.run(["base", "+record-upsert"] + self._common()
                      + ["--record-id", record_id, "--json", json.dumps(fields, ensure_ascii=False)], as_="user")


def _find_record_id(obj):
    if isinstance(obj, dict):
        for k in ("record_id", "id"):
            v = obj.get(k)
            if isinstance(v, str) and v.startswith("rec"):
                return v
        for v in obj.values():
            r = _find_record_id(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_record_id(v)
            if r:
                return r
    elif isinstance(obj, str) and obj.startswith("rec") and len(obj) > 10:
        return obj
    return None


_MD_LINK = re.compile(r"^\[(.*?)\]\((.*?)\)$")


def normalize_row(r):
    out = {"_record_id": r.get("_record_id")}
    for k, v in r.items():
        if k == "_record_id":
            continue
        t = cell_text(v)
        m = _MD_LINK.match(t)
        out[k] = m.group(2) if m else t
    return out


def send_to_chat(cfg, text):
    lark = Lark(cfg.get("profile", ""))
    return lark.run(["im", "+messages-send", "--chat-id", cfg["chat_id"], "--text", text], as_="bot")


__all__ = [
    "Lark", "LarkError", "Table", "schema", "load_config", "save_config", "read_state", "write_state",
    "lock", "now", "fmt_dt", "parse_local", "entry_id", "send_to_chat", "TYPES", "BASIS", "STATUSES",
    "FINAL", "ROOT", "CONFIG_PATH", "WORK_DIR", "tz",
]
