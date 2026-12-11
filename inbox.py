#!/usr/bin/env python3
"""飞书想法收件箱：一个命令行入口。

  python3 inbox.py init                      # 生成 config.json，自动填你的 open_id 和机器人 app_id
  python3 inbox.py create-chat --name 想法收件箱  # 建私群并把机器人拉进来
  python3 inbox.py create-base --name 想法收件箱  # 建多维表格、15 个字段和 2 个视图
  python3 inbox.py doctor                    # 体检：登录、配置、群、表
  python3 inbox.py collect                   # ① 读群里的新消息 → work/new_messages.json
  python3 inbox.py ingest work/items.json    # ① 把 AI 拆好的条目写进表、建提醒、发回执
  python3 inbox.py list                      # ③ 看分给我（这个 AI）的新条目
  python3 inbox.py claim  S-XXXX --session '对话名｜ID'
  python3 inbox.py update S-XXXX --session '…' --status 完成 --result '成果位置'
  python3 inbox.py handoff S-XXXX --session '旧' --to '新'
  python3 inbox.py return S-XXXX --session '…' --reason '为什么分错'
  python3 inbox.py remind                    # 到点提醒（备用方案：机器人在群里发）
  python3 inbox.py sync-tasks                # 飞书里勾完成的任务 → 表里标完成
  python3 inbox.py send '文字'               # 机器人往群里发一句话

只依赖 Python 3.8+ 标准库和 lark-cli。所有密钥都在 lark-cli 自己那里，本仓库不存。
"""
import argparse
import datetime as dt
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from inboxlib.core import (
    BASIS, CONFIG_PATH, FINAL, ROOT, STATUSES, TYPES, WORK_DIR, Lark, LarkError, Table, entry_id,
    fmt_dt, load_config, lock, now, parse_local, read_state, save_config, schema, send_to_chat,
    tz, write_state,
)
from inboxlib.messages import fetch_new_messages

EXAMPLE = os.path.join(ROOT, "config.example.json")


def out(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- setup
def cmd_init(a):
    if os.path.exists(CONFIG_PATH):
        cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    else:
        cfg = json.load(open(EXAMPLE, encoding="utf-8"))
        cfg.pop("_说明", None)
    if a.profile is not None:
        cfg["profile"] = a.profile
    lark = Lark(cfg.get("profile", ""))
    who = lark.run(["auth", "status"], fmt=None)
    cfg["bot_app_id"] = who.get("appId", cfg.get("bot_app_id", ""))
    user = (who.get("identities") or {}).get("user") or {}
    if user.get("openId"):
        cfg["me_open_id"] = user["openId"]
    save_config(cfg)
    print("已写 config.json：机器人 app_id=%s，你的 open_id=%s" % (
        cfg.get("bot_app_id") or "（未取到）", cfg.get("me_open_id") or "（未登录，先 lark-cli auth login）"))


def cmd_create_chat(a):
    cfg = load_config(required=("bot_app_id",))
    if cfg.get("chat_id") and not a.force:
        raise SystemExit("config.json 已有 chat_id=%s；要换新群加 --force" % cfg["chat_id"])
    lark = Lark(cfg.get("profile", ""))
    data = lark.run(["im", "+chat-create", "--name", a.name, "--type", "private",
                     "--bots", cfg["bot_app_id"],
                     "--description", "随手发想法、待办、视频链接；AI 每天整理进收件箱表"], as_="user")
    chat_id = data.get("chat_id") or (data.get("chat") or {}).get("chat_id")
    if not chat_id:
        out(data)
        raise SystemExit("没拿到 chat_id，看上面的返回")
    cfg["chat_id"] = chat_id
    save_config(cfg)
    print("群已建好：%s（chat_id 已写进 config.json）。打开飞书就能看到这个群。" % a.name)


def cmd_create_base(a):
    cfg = load_config(required=())
    if cfg.get("base_token") and not a.force:
        raise SystemExit("config.json 已有 base_token；要重建加 --force")
    owners = cfg.get("owners") or ["AI", "我"]
    lark = Lark(cfg.get("profile", ""))
    data = lark.run(["base", "+base-create", "--name", a.name, "--time-zone", a.time_zone,
                     "--table-name", "收件箱", "--fields", json.dumps(schema(owners), ensure_ascii=False)],
                    as_="user")
    base = data.get("base") or data.get("app") or data
    token = base.get("base_token") or base.get("app_token") or data.get("base_token")
    url = base.get("url") or data.get("url") or ""
    table_id = data.get("table_id") or (data.get("table") or {}).get("table_id") or ""
    if not table_id:
        tables = lark.run(["base", "+table-list", "--base-token", token], as_="user")
        items = tables.get("items") or tables.get("tables") or tables.get("data") or []
        for t in items:
            if (t.get("name") or t.get("table_name")) == "收件箱":
                table_id = t.get("table_id") or t.get("id")
        if not table_id and items:
            table_id = items[0].get("table_id") or items[0].get("id")
    if not token or not table_id:
        out(data)
        raise SystemExit("建表返回里没找到 base_token / table_id，看上面的返回")
    cfg.update({"base_token": token, "table_id": table_id, "base_url": url})
    save_config(cfg)
    common = ["--base-token", token, "--table-id", table_id]
    views = [
        {"name": "今日分派·待扫一眼", "type": "grid",
         "filter": {"logic": "and", "conditions": [["收件时间", "==", "Today"], ["分派依据", "intersects", ["推断"]]]}},
        {"name": "我的待办", "type": "grid",
         "filter": {"logic": "and", "conditions": [["负责方", "intersects", ["我"]], ["状态", "disjoint", ["完成", "不做"]]]}},
    ]
    for v in views:
        flt = v.pop("filter")
        try:
            res = lark.run(["base", "+view-create"] + common + ["--json", json.dumps(v, ensure_ascii=False)], as_="user")
            vid = _find_id(res, "view_id")
            lark.run(["base", "+view-set-filter"] + common + ["--view-id", vid or v["name"],
                      "--json", json.dumps(flt, ensure_ascii=False)], as_="user")
        except LarkError as e:
            print("视图「%s」没建好（不影响使用，可以在飞书里手动建）：%s" % (v["name"], e))
    print("多维表格已建好：%s\nbase_token / table_id 已写进 config.json。" % (url or "（打开飞书云文档能看到）"))


def _find_id(obj, key):
    if isinstance(obj, dict):
        if obj.get(key):
            return obj[key]
        for v in obj.values():
            r = _find_id(v, key)
            if r:
                return r
    if isinstance(obj, list):
        for v in obj:
            r = _find_id(v, key)
            if r:
                return r
    return None


def cmd_doctor(a):
    ok = True
    if not shutil.which("lark-cli"):
        print("✗ 没装 lark-cli")
        return 1
    print("✓ lark-cli 已安装")
    if not os.path.exists(CONFIG_PATH):
        print("✗ 没有 config.json，先运行 python3 inbox.py init")
        return 1
    cfg = json.load(open(CONFIG_PATH, encoding="utf-8"))
    lark = Lark(cfg.get("profile", ""))
    who = lark.run(["auth", "status"], fmt=None)
    user = (who.get("identities") or {}).get("user") or {}
    bot = (who.get("identities") or {}).get("bot") or {}
    print(("✓" if user.get("available") else "✗") + " 用户登录：%s" % (user.get("userName") or "未登录，运行 lark-cli auth login"))
    print(("✓" if bot.get("available") else "✗") + " 机器人：%s" % (who.get("appId") or "无"))
    ok &= bool(user.get("available")) and bool(bot.get("available"))
    for k, label in (("chat_id", "收件箱群"), ("base_token", "多维表格"), ("table_id", "数据表")):
        print(("✓" if cfg.get(k) else "✗") + " %s：%s" % (label, cfg.get(k) or "未配置"))
        ok &= bool(cfg.get(k))
    if cfg.get("base_token") and cfg.get("table_id"):
        try:
            Table(cfg).query([], limit=1)
            print("✓ 表可以读")
        except (LarkError, SystemExit) as e:
            print("✗ 表读不了：%s" % e)
            ok = False
    cur = read_state("cursor.json", None)
    print("· 上次整理读到：%s" % (cur.get("last_time") if cur else "还没整理过"))
    return 0 if ok else 1


# ---------------------------------------------------------------- ① 整理
def cmd_collect(a):
    cfg = load_config()
    cur = read_state("cursor.json", None)
    msgs, cursor_after = fetch_new_messages(cfg, cur, lookback_hours=a.lookback_hours)
    os.makedirs(WORK_DIR, exist_ok=True)
    path = os.path.join(WORK_DIR, "new_messages.json")
    payload = {"chat_id": cfg["chat_id"], "collected_at": fmt_dt(now(cfg)),
               "cursor_after": cursor_after, "messages": msgs}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("读到 %d 条新消息 → %s" % (len(msgs), os.path.relpath(path)))
    if msgs:
        print("下一步：按 prompts/每日整理.md 把它们拆成条目，写到 work/items.json，再运行 python3 inbox.py ingest work/items.json")
    else:
        print("没有新消息。仍可运行 python3 inbox.py ingest --empty 发一条“今天没有新消息”的回执（可选）。")


def _validate_item(it, msgs, owners):
    errs = []
    if it.get("message_id") not in msgs:
        errs.append("message_id 不在本次读到的消息里")
    if not str(it.get("事项", "")).strip():
        errs.append("事项为空")
    if it.get("类型") not in TYPES:
        errs.append("类型只能是 %s" % "/".join(TYPES))
    if it.get("负责方", "") not in owners + [""]:
        errs.append("负责方只能是 %s 或留空" % "/".join(owners))
    if it.get("分派依据") not in ("标签指定", "推断"):
        errs.append("分派依据只能是 标签指定/推断")
    try:
        int(it.get("part", 1))
    except (TypeError, ValueError):
        errs.append("part 要是数字")
    return errs


def cmd_ingest(a):
    cfg = load_config()
    owners = cfg.get("owners") or ["AI", "我"]
    nm_path = os.path.join(WORK_DIR, "new_messages.json")
    if not os.path.exists(nm_path):
        raise SystemExit("没有 work/new_messages.json，先运行 collect")
    nm = json.load(open(nm_path, encoding="utf-8"))
    msgs = {m["message_id"]: m for m in nm.get("messages", [])}
    items = []
    if not a.empty:
        items = json.load(open(a.items, encoding="utf-8"))
        if isinstance(items, dict):
            items = items.get("items", [])
    # 负责方写成通用的“AI”时，换成 config.json 里 AI 的名字（用户可能把 AI 改名成 Claude / Codex）
    agent = cfg.get("agent_name", "AI")
    for it in items:
        if str(it.get("负责方", "")).strip().lower() == "ai" and "AI" not in owners:
            it["负责方"] = agent
    problems = {}
    for i, it in enumerate(items):
        e = _validate_item(it, msgs, owners)
        if e:
            problems[i] = e
    if problems:
        out({"条目有问题，没写入任何一行": problems})
        return 2
    table = Table(cfg)
    created, dup, tasks = [], 0, 0
    task_map = read_state("tasks.json", {})
    with lock():
        for it in items:
            m = msgs[it["message_id"]]
            part = int(it.get("part", 1))
            key = "%s:%s:%d" % (cfg["chat_id"], m["message_id"], part)
            eid = entry_id(key)
            if table.get(eid):
                dup += 1
                continue
            fields = {
                "事项": it["事项"].strip(), "条目编号": eid,
                "原话": (it.get("原话") or m.get("text", ""))[:2000],
                "消息链接": m.get("link", ""), "收件时间": m["time"],
                "类型": it["类型"], "分派依据": it["分派依据"], "状态": "新", "来源键": key,
            }
            if it.get("负责方"):
                fields["负责方"] = it["负责方"]
            due = parse_local(it.get("截止"), cfg) if it.get("截止") else None
            if due:
                fields["截止"] = fmt_dt(due)
            rid = table.create(fields)
            created.append({"条目编号": eid, "事项": fields["事项"], "负责方": it.get("负责方") or "待分派",
                            "截止": fields.get("截止", "")})
            if due and cfg.get("reminder", "feishu_task") == "feishu_task" and rid:
                try:
                    url, guid = create_task(cfg, fields, due)
                    task_map[eid] = guid
                    table.update(rid, {"关联飞书任务": url or guid})
                    tasks += 1
                except LarkError as e:
                    print("建飞书任务失败（条目已写入，提醒改由 remind 兜底）：%s" % e)
        write_state("tasks.json", task_map)
        write_state("cursor.json", nm["cursor_after"])
    # archive work files so the next run starts clean
    day = now(cfg).strftime("%Y%m%d-%H%M")
    done = os.path.join(WORK_DIR, "done", day)
    os.makedirs(done, exist_ok=True)
    shutil.move(nm_path, os.path.join(done, "new_messages.json"))
    if not a.empty and os.path.exists(a.items):
        shutil.move(a.items, os.path.join(done, os.path.basename(a.items)))
    receipt = build_receipt(cfg, table, len(msgs), created, tasks)
    if not a.no_receipt:
        send_to_chat(cfg, receipt)
    out({"新增": created, "重复跳过": dup, "建飞书任务": tasks, "回执": receipt})
    return 0


def create_task(cfg, fields, due):
    lark = Lark(cfg.get("profile", ""))
    desc = "原话：%s\n来自收件箱 %s %s" % (fields.get("原话", ""), fields["条目编号"], fields.get("消息链接", ""))
    args = ["task", "+create", "--summary", fields["事项"], "--description", desc[:3000],
            "--due", due.isoformat(), "--idempotency-key", fields["条目编号"]]
    if cfg.get("me_open_id"):
        args += ["--assignee", cfg["me_open_id"]]
    data = Lark(cfg.get("profile", "")).run(args, as_="user")
    task = data.get("task") or data
    guid = task.get("guid") or task.get("task_id") or task.get("id") or ""
    url = task.get("url") or task.get("applink") or ""
    minutes = cfg.get("remind_before_minutes", 0)
    if guid:
        try:
            lark.run(["task", "+reminder", "--task-id", guid, "--set", "%dm" % minutes], as_="user")
        except LarkError as e:
            print("设置任务提醒失败：%s" % e)
    return url, guid


def build_receipt(cfg, table, n_msgs, created, n_tasks):
    today = now(cfg).strftime("%m-%d")
    by_owner = {}
    for c in created:
        by_owner[c["负责方"]] = by_owner.get(c["负责方"], 0) + 1
    lines = ["📥 收件箱 %s：收到 %d 条消息，拆成 %d 项。" % (today, n_msgs, len(created))]
    if by_owner:
        lines.append("分给：" + "，".join("%s %d 项" % (k, v) for k, v in by_owner.items())
                     + ("；%d 项有截止，已建飞书任务" % n_tasks if n_tasks else ""))
    try:
        stale = stale_rows(cfg, table)
        if stale:
            lines.append("⚠️ 超过 1 天还没人领：%d 项（%s）" % (len(stale), "、".join(r["条目编号"] for r in stale[:5])))
    except LarkError:
        pass
    if cfg.get("base_url"):
        lines.append("看表 / 改分派：%s" % cfg["base_url"])
    return "\n".join(lines)


def stale_rows(cfg, table):
    rows = table.query([["状态", "intersects", ["新"]]])
    cutoff = now(cfg) - dt.timedelta(days=1)
    res = []
    for r in rows:
        if r.get("负责方") == "我":
            continue
        t = _row_time(r.get("收件时间"), cfg)
        if t and t < cutoff:
            res.append(r)
    return res


def _row_time(v, cfg):
    if not v:
        return None
    if v.isdigit():
        return dt.datetime.fromtimestamp(int(v) / 1000, tz(cfg))
    try:
        return parse_local(v.replace("T", " ")[:19], cfg) if "T" in v else parse_local(v[:19].replace("/", "-"), cfg)
    except SystemExit:
        return None


# ---------------------------------------------------------------- ③④ 领取 / 回写
def _agent(cfg, a):
    return a.agent or cfg.get("agent_name", "AI")


def _brief(r):
    keys = ["条目编号", "事项", "类型", "负责方", "项目", "状态", "领取会话", "截止", "原话", "消息链接", "处理结果"]
    return {k: r.get(k, "") for k in keys}


def cmd_list(a):
    cfg = load_config()
    agent = _agent(cfg, a)
    statuses = ["新"] if not a.open else ["新", "已领取", "处理中", "搁置"]
    rows = Table(cfg).query([["负责方", "intersects", [agent]], ["状态", "intersects", statuses]])
    out([_brief(r) for r in rows])


def _load_row(table, eid):
    r = table.get(eid)
    if not r:
        raise SystemExit("表里没有 %s" % eid)
    return r


def _trail(r, line, cfg):
    old = r.get("处理结果", "")
    stamp = now(cfg).strftime("%m-%d %H:%M")
    return (old + "\n" if old else "") + "[%s] %s" % (stamp, line)


def cmd_claim(a):
    cfg = load_config()
    agent = _agent(cfg, a)
    table = Table(cfg)
    with lock():
        r = _load_row(table, a.entry)
        if r.get("负责方") != agent:
            raise SystemExit("%s 的负责方是「%s」，不是 %s，不领" % (a.entry, r.get("负责方") or "待分派", agent))
        if r.get("状态") != "新":
            raise SystemExit("%s 已经是「%s」（领取会话：%s），不领" % (a.entry, r.get("状态"), r.get("领取会话")))
        table.update(r["_record_id"], {"状态": "已领取", "领取会话": a.session})
        back = _load_row(table, a.entry)
    if back.get("领取会话") != a.session:
        raise SystemExit("读回发现领取会话是「%s」，不是你。放弃，不动工。" % back.get("领取会话"))
    print("已领取 %s：%s" % (a.entry, back.get("事项")))
    out(_brief(back))


def cmd_update(a):
    cfg = load_config()
    if a.status not in ("处理中", "搁置", "完成", "不做"):
        raise SystemExit("状态只能是 处理中/搁置/完成/不做")
    if a.status in FINAL and not a.result:
        raise SystemExit("%s 必须写 --result（成果位置或原因）" % a.status)
    table = Table(cfg)
    with lock():
        r = _load_row(table, a.entry)
        if r.get("领取会话") != a.session:
            raise SystemExit("%s 的领取会话是「%s」，不是你，不改" % (a.entry, r.get("领取会话")))
        fields = {"状态": a.status}
        if a.result:
            fields["处理结果"] = _trail(r, "%s：%s" % (a.status, a.result), cfg)
        table.update(r["_record_id"], fields)
    if a.status == "完成" and a.close_task:
        guid = read_state("tasks.json", {}).get(a.entry)
        if guid:
            try:
                Lark(cfg.get("profile", "")).run(["task", "+complete", "--task-id", guid], as_="user")
            except LarkError as e:
                print("飞书任务没能自动勾完成：%s" % e)
    print("%s → %s" % (a.entry, a.status))


def cmd_handoff(a):
    cfg = load_config()
    table = Table(cfg)
    with lock():
        r = _load_row(table, a.entry)
        if r.get("领取会话") != a.session:
            raise SystemExit("%s 的领取会话是「%s」，不是你，不能转" % (a.entry, r.get("领取会话")))
        table.update(r["_record_id"], {"领取会话": a.to, "处理结果": _trail(r, "交接给 %s" % a.to, cfg)})
        back = _load_row(table, a.entry)
    print("%s 已转给 %s（读回：%s）" % (a.entry, a.to, back.get("领取会话")))


def cmd_return(a):
    cfg = load_config()
    table = Table(cfg)
    with lock():
        r = _load_row(table, a.entry)
        if r.get("领取会话") not in (a.session, "") and r.get("状态") != "新":
            raise SystemExit("%s 的领取会话是「%s」，不是你，不能退" % (a.entry, r.get("领取会话")))
        table.update(r["_record_id"], {"负责方": None, "状态": "新", "领取会话": "", "分派依据": "推断",
                                       "处理结果": _trail(r, "退回待分派：%s" % a.reason, cfg)})
    print("%s 已退回待分派" % a.entry)


# ---------------------------------------------------------------- 提醒 / 发消息
def cmd_remind(a):
    """Fallback reminder: bot posts due items to the group. Run it hourly (or daily) by a scheduled task."""
    cfg = load_config()
    table = Table(cfg)
    sent = read_state("reminded.json", {})
    t_now = now(cfg)
    horizon = t_now + dt.timedelta(minutes=a.ahead_minutes)
    rows = table.query([["截止", "non_empty"], ["状态", "disjoint", ["完成", "不做"]]])
    due = []
    for r in rows:
        t = _row_time(r.get("截止"), cfg)
        if t and t <= horizon and sent.get(r["条目编号"]) != r.get("截止"):
            due.append((t, r))
    if not due:
        print("没有到点的提醒")
        return 0
    due.sort(key=lambda x: x[0])
    lines = ["⏰ 到点提醒："]
    for t, r in due:
        late = "（已过期）" if t < t_now else ""
        lines.append("· %s —— 截止 %s%s" % (r["事项"], t.strftime("%m-%d %H:%M"), late))
        sent[r["条目编号"]] = r.get("截止")
    send_to_chat(cfg, "\n".join(lines))
    write_state("reminded.json", sent)
    print("\n".join(lines))
    return 0


def cmd_sync_tasks(a):
    """飞书里勾完成的任务 → 表里对应条目标“完成”（只动状态还没结束的行）。"""
    cfg = load_config()
    table = Table(cfg)
    task_map = read_state("tasks.json", {})
    lark = Lark(cfg.get("profile", ""))
    done = []
    with lock():
        for eid, guid in task_map.items():
            r = table.get(eid)
            if not r or r.get("状态") in ("完成", "不做"):
                continue
            data = lark.run(["api", "GET", "/open-apis/task/v2/tasks/%s" % guid], as_="user", fmt=None)
            t = (data or {}).get("task") or {}
            if t.get("status") == "done" or str(t.get("completed_at", "0")) not in ("0", ""):
                table.update(r["_record_id"], {"状态": "完成",
                                               "处理结果": _trail(r, "完成：飞书任务已勾完成", cfg)})
                done.append(eid)
    print("飞书任务已完成、表里同步标完成：%s" % ("、".join(done) if done else "无"))


def cmd_send(a):
    cfg = load_config(required=("chat_id",))
    send_to_chat(cfg, a.text.replace("\\n", "\n"))
    print("已发到群里")


# ---------------------------------------------------------------- main
def main():
    os.chdir(ROOT)
    p = argparse.ArgumentParser(description="飞书想法收件箱")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init"); s.add_argument("--profile", default=None, help="lark-cli 配置名，不填用默认"); s.set_defaults(f=cmd_init)
    s = sub.add_parser("create-chat"); s.add_argument("--name", default="想法收件箱"); s.add_argument("--force", action="store_true"); s.set_defaults(f=cmd_create_chat)
    s = sub.add_parser("create-base"); s.add_argument("--name", default="想法收件箱"); s.add_argument("--time-zone", default="Asia/Shanghai"); s.add_argument("--force", action="store_true"); s.set_defaults(f=cmd_create_base)
    s = sub.add_parser("doctor"); s.set_defaults(f=cmd_doctor)
    s = sub.add_parser("collect"); s.add_argument("--lookback-hours", type=int, default=24, help="第一次运行往回读多少小时"); s.set_defaults(f=cmd_collect)
    s = sub.add_parser("ingest"); s.add_argument("items", nargs="?", default="work/items.json"); s.add_argument("--empty", action="store_true", help="今天没有条目，只推进进度"); s.add_argument("--no-receipt", action="store_true"); s.set_defaults(f=cmd_ingest)
    for name in ("list", "claim", "update", "handoff", "return"):
        s = sub.add_parser(name)
        s.add_argument("--agent", default=None, help="负责方名字，默认取 config.json 的 agent_name")
        if name == "list":
            s.add_argument("--open", action="store_true", help="连同已领取 / 处理中 / 搁置的一起列")
            s.set_defaults(f=cmd_list)
            continue
        s.add_argument("entry")
        s.add_argument("--session", required=True, help="对话名｜会话 ID")
        if name == "update":
            s.add_argument("--status", required=True); s.add_argument("--result", default="")
            s.add_argument("--close-task", action="store_true", help="同时把关联的飞书任务勾完成")
        if name == "handoff":
            s.add_argument("--to", required=True)
        if name == "return":
            s.add_argument("--reason", required=True)
        s.set_defaults(f={"claim": cmd_claim, "update": cmd_update, "handoff": cmd_handoff, "return": cmd_return}[name])
    s = sub.add_parser("remind"); s.add_argument("--ahead-minutes", type=int, default=0, help="提前多少分钟提醒"); s.set_defaults(f=cmd_remind)
    s = sub.add_parser("sync-tasks"); s.set_defaults(f=cmd_sync_tasks)
    s = sub.add_parser("send"); s.add_argument("text"); s.set_defaults(f=cmd_send)

    a = p.parse_args()
    try:
        sys.exit(a.f(a) or 0)
    except LarkError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
