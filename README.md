# flowdeck-board (`fdboard`)

FlowDeck 任务看板的**独立版本**：一个零第三方依赖的 Python 包，自带 HTTP 服务 + 单页 UI。
数据直接读 `~/.fd-plan/` 与 `workspace/`，不需要 Node / 数据库 / 前端构建。

## 安装 / 运行

方式 A —— 直接跑（不用装）：

```bash
cd flowdeck-board
python -m flowdeck_board serve            # http://127.0.0.1:20526/
```

方式 B —— 安装成命令（生成 `fdboard`）：

```bash
pip install -e .
fdboard serve
```

> 在 workspace 根目录下也可 `python -m flowdeck_board serve`
> （需要 `flowdeck_board` 在 `sys.path`：装过 -e 或设置 `PYTHONPATH`）。

## 命令

| 命令 | 说明 |
|---|---|
| `fdboard` | 不带参数 = `fdboard serve` |
| `fdboard serve [--host 127.0.0.1] [--port 20526]` | 启动看板服务 |
| `fdboard state` | 打印当前任务状态 JSON（59 条） |
| `fdboard history [task] [--limit 50]` | 打印阶段变更历史（`board_history.jsonl`） |
| `fdboard advance <task> <stage> [--loop N]` | 写一条阶段覆盖（等价页面阶段按钮） |
| `fdboard reset` | 清空 page 手工覆盖 `board_state.json` |

`stage` 可选：`queue` `fd-task` `gate1` `fd-review` `fd-execute` `fd-verify` `fd-done` `closed`

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `FD_WORKSPACE` | cwd（或 cwd/workspace、cwd 父级/workspace） | workspace 目录 |
| `FD_WORKTREES` | `<workspace 父级>/worktrees` | worktree 目录 |
| `FD_PLAN_DIR` | `~/.fd-plan` | fd-plan 目录（checkpoint / overlay / 历史） |
| `FD_BOARD_PORT` | `20526` | 端口 |
| `OPENCODE_SESSION_ID` | 继承 | 页面「发给 orchestrator」用的会话 ID |
| `FD_OPENCODE_EXE` | 自动探测 | opencode.exe 路径 |

## 数据来源

| 文件 | 用途 |
|---|---|
| `~/.fd-plan/<slug>/checkpoint.json` | `current_command` → 阶段 |
| `workspace/<task>/task.md` | 阶段 = fd-task |
| `workspace/<task>/plan.md` | 阶段 = gate1 |
| `workspace/<task>/report.md` | 阶段 = fd-done/closed（有"未合并"等字样 → 待交付 fd-done） |
| `worktrees/<task>/…` | worktree 列表（检索用） |
| `~/.fd-plan/board_state.json` | 页面 / `fdboard advance` 写入的覆盖 |
| `~/.fd-plan/board_history.jsonl` | 阶段变化历史（自动记录） |

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 看板页面 |
| GET | `/api/state` | 全部任务 + 数据源 |
| GET | `/api/task?id=` | 任务详情（含 files / checkpoint / history） |
| GET | `/api/file?id=&name=` | 产物全文（task.md / plan.md / report.md） |
| GET | `/api/history?id=&limit=` | 阶段历史 |
| GET | `/api/sent` | 最近发给 orchestrator 的指令（`board_sent.jsonl`） |
| POST | `/api/advance` | `{"id","stage","loop"}` 写覆盖 |
| POST | `/api/send` | `{"text","task_id"}` → `opencode run --session <id>` |
| POST | `/api/task` | `{"title"}` 新建 `workspace/<日期>-<标题>/task.md` |
| POST | `/api/reset` | 清空 `board_state.json` |

## 文件结构

```
flowdeck-board/
├─ pyproject.toml
├─ README.md
└─ flowdeck_board/
   ├─ __init__.py
   ├─ __main__.py        # fdboard CLI
   ├─ server.py          # 逻辑 + HTTP 服务（stdlib only）
   └─ static/
      └─ index.html      # 单页看板 UI
```