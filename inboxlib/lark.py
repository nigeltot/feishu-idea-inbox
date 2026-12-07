"""Thin wrapper around lark-cli (飞书官方命令行).

All Feishu calls go through lark-cli, so authorization, token refresh and
rate limits are handled there. This module only builds arguments and parses
the JSON envelope: {"ok": true, "data": {...}} / {"ok": false, "error": {...}}.
"""
import json
import shutil
import subprocess


class LarkError(RuntimeError):
    pass


class Lark:
    def __init__(self, profile=""):
        self.profile = profile or ""
        if not shutil.which("lark-cli"):
            raise LarkError("找不到 lark-cli。先按 SETUP.md 第 1 步安装：npm install -g @larksuite/cli")

    def run(self, args, as_=None, fmt="json"):
        cmd = ["lark-cli"]
        if self.profile:
            cmd += ["--profile", self.profile]
        cmd += list(args)
        if as_:
            cmd += ["--as", as_]
        if fmt:
            cmd += ["--format", fmt]
        p = subprocess.run(cmd, capture_output=True, text=True)
        out = (p.stdout or "").strip()
        try:
            env = json.loads(out) if out else {}
        except json.JSONDecodeError:
            raise LarkError("lark-cli 输出不是 JSON：%s\n%s" % (out[:500], (p.stderr or "")[:500]))
        if isinstance(env, dict) and env.get("ok") is False:
            err = env.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else str(err)
            hint = err.get("hint", "") if isinstance(err, dict) else ""
            raise LarkError("lark-cli 报错：%s %s\n命令：%s" % (msg, hint, " ".join(args[:3])))
        if p.returncode != 0 and not env:
            raise LarkError("lark-cli 退出码 %s：%s" % (p.returncode, (p.stderr or "")[:500]))
        if isinstance(env, dict) and "data" in env:
            return env["data"]
        return env


def cell_text(v):
    """Normalize a Base cell value to plain text."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        if v and all(isinstance(x, dict) for x in v):
            # rich text segments: join without separator
            return "".join(x.get("text") or x.get("name") or x.get("link") or "" for x in v)
        # select options etc.
        return "、".join(str(x) for x in v if x not in (None, ""))
    if isinstance(v, dict):
        return v.get("text") or v.get("link") or v.get("name") or json.dumps(v, ensure_ascii=False)
    return str(v)


def rows_from_table_data(data):
    """+record-list / +record-search return {fields:[...], data:[[...]], record_id_list:[...]}.

    Returns list of dicts with "_record_id" plus field name -> raw value.
    """
    fields = data.get("fields") or []
    rows = data.get("data") or []
    ids = data.get("record_id_list") or [None] * len(rows)
    out = []
    for rid, row in zip(ids, rows):
        d = {"_record_id": rid}
        for name, val in zip(fields, row):
            d[name] = val
        out.append(d)
    return out
