# 进阶：好几个 AI 各干各的？让收件箱给它们派活

默认版是“一个 AI + 你自己”。如果你同时在用好几个 AI（比如 Claude 管剪辑、Codex 管写代码、另一个 AI 管资讯），可以让收件箱按标签把活分给不同的 AI，各领各的，谁在做什么、做到哪，全在一张表里看得到。

## 1. 改配置
config.json：

```json
"owners": ["Claude", "Codex", "Muse", "我"],
"tags": {"#我": "我", "#claude": "Claude", "#codex": "Codex", "#muse": "Muse", "#学习": "Claude"}
```

表格「负责方」字段里加上同名选项；「项目」字段可以按每个 AI 名下的项目加选项（比如 视频剪辑、博客）。

## 2. 一个整理者，多个领取者
- **整理只由一个 AI 做**（谁都行，挑最稳定的那个），每天一次：collect → 拆条目 → ingest。
- **其他 AI 只领取**：各自的定时任务在整理之后跑，例如 09:00：

```bash
python3 inbox.py list --agent Codex
python3 inbox.py claim S-XXXX --agent Codex --session 'Codex 博客对话｜<ID>'
python3 inbox.py update S-XXXX --agent Codex --session '…' --status 完成 --result '…'
```

- **叫醒**：AI 的对话不会自己醒。每家的定时任务里写清楚：“查到负责方是我的新条目，就去对应项目的那个对话里处理”；没有新条目直接结束。

## 3. 交接和退回
- 对话太长要换新对话时：`handoff S-XXXX --session '旧对话' --to '新对话'`，条目跟着走。
- 分错了不归自己：`return S-XXXX --session '…' --reason '这是写代码的活'`，条目回到待分派，下次整理重新分。

## 4. 规矩（我们家实际在用的）
- 各家只读写负责方是自己的行，不看别人的、不看 `#我` 的原话。
- 领取写完立即读回，读回不是自己就放弃。
- 缺飞书权限只报告权限名，登录和授权只由用户本人做。
- 领取不等于用户授权了发布、付款、发信这类对外动作，那些仍要用户当次点头。
