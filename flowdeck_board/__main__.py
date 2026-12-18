#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fdboard - FlowDeck 任务看板独立 CLI（零第三方依赖）。

用法：
  fdboard                 # = fdboard serve
  fdboard serve [--port 20526] [--host 127.0.0.1]
  fdboard state           # 打印任务状态 JSON
  fdboard history [task]  # 打印阶段变更历史
  fdboard advance <task> <stage> [--loop N]
  fdboard reset           # 清空手工覆盖
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import server


def _cmd_serve(args):
    server.serve(host=args.host, port=args.port)


def _cmd_state(args):
    print(json.dumps(server.state_payload(), ensure_ascii=False, indent=2))


def _cmd_history(args):
    for r in server._history_for(args.task or "", args.limit):
        print(json.dumps(r, ensure_ascii=False))


def _cmd_advance(args):
    server._save_override(args.task, args.stage, args.loop)
    server._record_history(server.collect_tasks())
    print("ok:", args.task, "->", args.stage)


def _cmd_reset(args):
    if server.BOARD_STATE.exists():
        server.BOARD_STATE.unlink()
    print("ok: board_state.json cleared")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fdboard", description="FlowDeck 任务看板（独立运行，零第三方依赖）")
    sub = parser.add_subparsers(dest="cmd")

    p_serve = sub.add_parser("serve", help="启动看板 HTTP 服务（默认 127.0.0.1:20526）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=int(os.environ.get("FD_BOARD_PORT", "20526")))
    p_serve.set_defaults(func=_cmd_serve)

    p_state = sub.add_parser("state", help="打印当前任务状态 JSON")
    p_state.set_defaults(func=_cmd_state)

    p_hist = sub.add_parser("history", help="打印阶段变更历史")
    p_hist.add_argument("task", nargs="?", help="只显示某个任务")
    p_hist.add_argument("--limit", type=int, default=50)
    p_hist.set_defaults(func=_cmd_history)

    p_adv = sub.add_parser("advance", help="写一条阶段覆盖（等价页面上的阶段按钮）")
    p_adv.add_argument("task")
    p_adv.add_argument("stage", choices=server.STAGES)
    p_adv.add_argument("--loop", type=int, default=0)
    p_adv.set_defaults(func=_cmd_advance)

    p_reset = sub.add_parser("reset", help="清空页面手工覆盖 board_state.json")
    p_reset.set_defaults(func=_cmd_reset)

    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["serve"]
    args = parser.parse_args(raw)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())