#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FlowDeck L2 board server

本地看板的数据源，对应 TAKT Director Board 的「看板 + 人工门禁」：

  - 读 ~/.fd-plan/<slug>/checkpoint.json  (current_command / current_stage / saved_at)
  - 读 workspace/<task>/ 的 task.md / plan.md / report.md 判断阶段与产物
  - 页面上点的按钮，覆盖写回 ~/.fd-plan/board_state.json

用法：
  python board_server.py                  # http://127.0.0.1:20526/
  python board_server.py --port 8800

环境变量：
  FD_WORKSPACE   覆盖 workspace 目录（默认：本文件所在目录的上一级）
  FD_PLAN_DIR    覆盖 ~/.fd-plan
  FD_BOARD_PORT  覆盖端口

仅依赖 Python 标准库，不需要安装 fastapi。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PKG_DIR = Path(__file__).resolve().parent
HTML_FILE = PKG_DIR / "static" / "index.html"

_CWD = Path.cwd()
if (_CWD / "workspace").is_dir():
    _DEFAULT_WS = _CWD / "workspace"
elif (_CWD.parent / "workspace").is_dir():
    _DEFAULT_WS = _CWD.parent / "workspace"
else:
    _DEFAULT_WS = _CWD
WORKSPACE = Path(os.environ.get("FD_WORKSPACE") or _DEFAULT_WS)
FD_PLAN = Path(os.environ.get("FD_PLAN_DIR") or (Path.home() / ".fd-plan"))
BOARD_STATE = FD_PLAN / "board_state.json"
OPENCODE_SESSION = os.environ.get("OPENCODE_SESSION_ID", "")
SENT_LOG = FD_PLAN / "board_sent.jsonl"
WORKTREES = Path(os.environ.get("FD_WORKTREES") or (WORKSPACE.parent / "worktrees"))
HISTORY_LOG = FD_PLAN / "board_history.jsonl"
LAST_SNAP = FD_PLAN / "board_last.json"
_HIST_LOCK = threading.Lock()

STAGES = ["queue", "fd-task", "gate1", "fd-review", "fd-execute", "fd-verify", "fd-done", "closed"]
ORDER = {s: i for i, s in enumerate(STAGES)}
CHECKPOINT_CMDS = {"fd-task", "fd-review", "fd-execute", "fd-verify", "fd-done"}

# report.md 里写着这些词 → 交付还没完成（等待合并 / 确认）
_REPORT_PENDING = ("未合并", "暂不合并", "待用户确认", "待合并", "等待用户", "未 push", "未push")


def _report_state(report_path):
    """report.md 存在时判断任务是否已交付：

    - 报告里写着“未合并 / 暂不合并 / 待…确认” → 仍在 fd-done（86%，可执行）
    - 其余（已合并、或调研类没有合并步骤） → closed（已归档，100%）
    """
    try:
        text = report_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "fd-done"
    if any(w in text for w in _REPORT_PENDING):
        return "fd-done"
    return "closed"


# --------------------------------------------------------------------------- io
def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _load_overrides():
    data = _read_json(BOARD_STATE, {})
    if not isinstance(data, dict):
        return {}
    tasks = data.get("tasks")
    return tasks if isinstance(tasks, dict) else {}


def _save_override(task_id, stage, loop):
    data = _read_json(BOARD_STATE, {})
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
        data = {"tasks": {}}
    data["tasks"][task_id] = {
        "stage": stage,
        "loop": int(loop or 0),
        "updated": int(time.time() * 1000),
    }
    _write_json(BOARD_STATE, data)


def _parse_iso(value):
    if not value:
        return 0
    try:
        s = str(value).replace("Z", "+00:00")
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        return 0



def _record_history(tasks):
    """对比上一次快照，把阶段变化追加进 board_history.jsonl。"""
    with _HIST_LOCK:
        last = _read_json(LAST_SNAP, None)
        snap = {t["id"]: t["stage"] for t in tasks}
        now = int(time.time() * 1000)
        if isinstance(last, dict):
            rows = []
            for tid, st in snap.items():
                old = last.get(tid)
                if old is not None and old != st:
                    rows.append({"at": now, "id": tid, "from": old, "to": st})
            if rows:
                try:
                    with open(HISTORY_LOG, "a", encoding="utf-8") as f:
                        for r in rows:
                            f.write(json.dumps(r, ensure_ascii=False) + "\n")
                except OSError:
                    pass
        try:
            _write_json(LAST_SNAP, snap)
        except OSError:
            pass


def _history_for(task_id, limit=80):
    rows = []
    if HISTORY_LOG.is_file():
        try:
            for line in HISTORY_LOG.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if not task_id or r.get("id") == task_id:
                    rows.append(r)
        except OSError:
            pass
    return rows[-limit:]


# ------------------------------------------------------------------------ collect
def _worktrees_for(name):
    """worktrees/<name>/backend|frontend 或 worktrees/<name>"""
    d = WORKTREES / name
    if d.is_dir():
        subs = sorted(p.name for p in d.iterdir() if p.is_dir())
        if subs:
            return ["worktrees/%s/%s" % (name, s) for s in subs]
        return ["worktrees/" + name]
    return []


def collect_tasks():
    overrides = _load_overrides()
    found = {}

    # 1) workspace 目录：按产物判断阶段
    if WORKSPACE.is_dir():
        for d in sorted(WORKSPACE.iterdir()):
            if not d.is_dir():
                continue
            name = d.name
            arts = [f for f in ("task.md", "plan.md", "report.md") if (d / f).is_file()]
            if "report.md" in arts:
                stage = _report_state(d / "report.md")
            elif "plan.md" in arts:
                stage = "gate1"
            elif "task.md" in arts:
                stage = "fd-task"
            else:
                stage = "queue"
            try:
                mtime = max([(d / f).stat().st_mtime for f in arts] or [d.stat().st_mtime])
            except OSError:
                mtime = time.time()
            wts = _worktrees_for(name)
            if not wts and WORKTREES.is_dir():
                for wd in sorted(WORKTREES.iterdir(), key=lambda x: -len(x.name)):
                    if wd.is_dir() and wd.name and wd.name in name:
                        wts = _worktrees_for(wd.name)
                        break
            found[name] = {
                "id": name,
                "title": name,
                "stage": stage,
                "stageFrom": "workspace",
                "loop": 0,
                "updated": int(mtime * 1000),
                "artifacts": arts,
                "worktrees": wts,
            }

    # 2) ~/.fd-plan/<slug>/checkpoint.json
    if FD_PLAN.is_dir():
        for cp in sorted(FD_PLAN.glob("*/checkpoint.json")):
            slug = cp.parent.name
            doc = _read_json(cp, {})
            if not isinstance(doc, dict):
                continue
            cmd = str(doc.get("current_command") or "").strip()
            saved = _parse_iso(doc.get("saved_at"))
            item = found.get(slug)

            if item is None:
                item = {
                    "id": slug,
                    "title": slug,
                    "stage": cmd if cmd in CHECKPOINT_CMDS else "queue",
                    "stageFrom": "checkpoint",
                    "loop": 0,
                    "updated": saved or int(time.time() * 1000),
                    "artifacts": [],
                    "worktrees": [],
                }
                found[slug] = item

            wts = doc.get("worktrees") or []
            if isinstance(wts, list):
                for w in wts:
                    ws = str(w).replace("\\", "/").rstrip("/")
                    k = ws.find("worktrees/")
                    if k >= 0:
                        ws = ws[k:]
                    if ws and ws not in item.setdefault("worktrees", []):
                        item["worktrees"].append(ws)

            # 取“更靠后”的那个信号：checkpoint 只有更靠后才覆盖 workspace 判断
            if cmd in CHECKPOINT_CMDS and ORDER.get(cmd, -1) > ORDER.get(item["stage"], -1):
                if item.get("stage") != "fd-done":
                    item["stage"] = cmd
                    item["stageFrom"] = "checkpoint"
            if saved and saved > (item.get("updated") or 0):
                item["updated"] = saved

    # 3) 页面上的手工覆盖（人工门禁的点击）
    for tid, item in found.items():
        ov = overrides.get(tid)
        if isinstance(ov, dict):
            if ov.get("stage") in ORDER:
                item["stage"] = ov["stage"]
                item["stageFrom"] = "override"
            if isinstance(ov.get("loop"), int):
                item["loop"] = ov["loop"]
            if ov.get("updated"):
                item["updated"] = ov["updated"]

    return sorted(found.values(), key=lambda x: (ORDER.get(x["stage"], 0), -x.get("updated", 0)))


def state_payload():
    tasks = collect_tasks()
    _record_history(tasks)
    return {
        "generatedAt": int(time.time() * 1000),
        "sources": {"fdPlan": str(FD_PLAN), "workspace": str(WORKSPACE), "session": OPENCODE_SESSION},
        "tasks": tasks,
    }

def _task_detail(task_id):
    t = next((x for x in collect_tasks() if x["id"] == task_id), None)
    if t is None:
        return None
    d = WORKSPACE / task_id
    files = {}
    for name in ("task.md", "plan.md", "report.md"):
        p = d / name
        if p.is_file():
            try:
                files[name] = p.read_text(encoding="utf-8", errors="replace")[:6000]
            except OSError:
                files[name] = ""
    cp = FD_PLAN / task_id / "checkpoint.json"
    checkpoint = _read_json(cp, None) if cp.is_file() else None
    return {"task": t, "files": files, "checkpoint": checkpoint, "history": _history_for(task_id, 60)}


def _new_task_slug(title):
    base = re.sub(r'[\\/:*?"<>|\s]+', "-", title).strip("-")[:32] or "task"
    return time.strftime("%Y-%m-%d") + "-" + base


# ------------------------------------------------------------------------- http

def _opencode_exe():
    """Locate the opencode executable (prefer .exe; a .cmd wrapper needs a shell)."""
    cand = []
    if os.environ.get("FD_OPENCODE_EXE"):
        cand.append(os.environ["FD_OPENCODE_EXE"])
    w = shutil.which("opencode")
    if w:
        cand.append(w)
    for c in cand:
        if c.lower().endswith(".exe") and os.path.isfile(c):
            return c
        guess = Path(c).parent / "node_modules" / "@opencode" / "cli" / "bin" / "opencode.exe"
        if guess.is_file():
            return str(guess)
    for guess in (r"C:\Program Files\nodejs\node_modules\@opencode\cli\bin\opencode.exe",):
        if os.path.isfile(guess):
            return guess
    return None


def _dispatch_message(text, task_id):
    """Send a chat message to the orchestrator session: opencode run --session <id> <text>."""
    exe = _opencode_exe()
    if not exe or not OPENCODE_SESSION:
        return False

    def _run():
        try:
            with open(SENT_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"kind": "sent", "at": int(time.time() * 1000),
                                    "task": task_id, "text": text}, ensure_ascii=False) + "\n")
            proc = subprocess.run([exe, "run", "--session", OPENCODE_SESSION, text],
                                  capture_output=True, timeout=3600)
            with open(SENT_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"kind": "done", "at": int(time.time() * 1000), "task": task_id,
                                    "exit": proc.returncode,
                                    "out": (proc.stdout or b"").decode("utf-8", "replace")[-2000:],
                                    "err": (proc.stderr or b"").decode("utf-8", "replace")[-1000:]},
                                   ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            with open(SENT_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"kind": "error", "at": int(time.time() * 1000),
                                    "task": task_id, "error": str(exc)}, ensure_ascii=False) + "\n")

    threading.Thread(target=_run, daemon=True).start()
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "FlowDeckBoard/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[board] " + (fmt % args) + "\n")

    # --- helpers -----------------------------------------------------------
    def _write(self, code, body, ctype):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code=200):
        self._write(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8")

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # --- routes ------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                html = HTML_FILE.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._json({"error": "board.html not found: " + str(HTML_FILE)}, 500)
                return
            self._write(200, html, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(state_payload())
            return
        if path == "/api/health":
            self._json({"ok": True})
            return
        if path == "/api/sent":
            rows = []
            if SENT_LOG.is_file():
                for line in SENT_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
            self._json({"rows": rows})
            return
        if path == "/api/history":
            qs = parse_qs(urlparse(self.path).query)
            tid = (qs.get("id") or [""])[0]
            try:
                limit = int((qs.get("limit") or ["80"])[0])
            except ValueError:
                limit = 80
            self._json({"id": tid, "rows": _history_for(tid, limit)})
            return
        if path == "/api/task":
            qs = parse_qs(urlparse(self.path).query)
            tid = (qs.get("id") or [""])[0]
            detail = _task_detail(tid)
            if detail is None:
                self._json({"error": "task not found"}, 404)
            else:
                self._json(detail)
            return
        if path == "/api/file":
            qs = parse_qs(urlparse(self.path).query)
            tid = (qs.get("id") or [""])[0]
            name = (qs.get("name") or [""])[0]
            if not tid or name not in ("task.md", "plan.md", "report.md"):
                self._json({"error": "bad request"}, 400)
                return
            p = WORKSPACE / tid / name
            if not p.is_file():
                self._json({"error": "not found"}, 404)
                return
            self._write(200, p.read_text(encoding="utf-8", errors="replace"), "text/plain; charset=utf-8")
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_body()

        if path == "/api/advance":
            task_id = str(body.get("id") or "")
            stage = str(body.get("stage") or "")
            if not task_id or stage not in ORDER:
                self._json({"ok": False, "error": "bad id or stage"}, 400)
                return
            try:
                loop = int(body.get("loop", 0))
            except Exception:
                loop = 0
            _save_override(task_id, stage, loop)
            _record_history(collect_tasks())
            self._json({"ok": True, "id": task_id, "stage": stage, "loop": loop})
            return

        if path == "/api/task":
            title = str(body.get("title") or "").strip()
            if not title:
                self._json({"ok": False, "error": "empty title"}, 400)
                return
            slug = _new_task_slug(title)
            d = WORKSPACE / slug
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "task.md", "w", encoding="utf-8") as f:
                f.write("# " + title + "\n\n- 状态: queue\n- 来源: board\n")
            _save_override(slug, "queue", 0)
            self._json({"ok": True, "id": slug, "title": title})
            return

        if path == "/api/reset":
            if BOARD_STATE.exists():
                BOARD_STATE.unlink()
            self._json({"ok": True})
            return
        if path == "/api/send":
            text = str(body.get("text") or "").strip()
            task_id = str(body.get("task_id") or "")
            if not text:
                self._json({"ok": False, "error": "empty text"}, 400)
                return
            if len(text) > 4000:
                self._json({"ok": False, "error": "text too long"}, 400)
                return
            if not OPENCODE_SESSION:
                self._json({"ok": False, "error": "OPENCODE_SESSION_ID not set"}, 400)
                return
            if _dispatch_message(text, task_id):
                self._json({"ok": True, "session": OPENCODE_SESSION})
            else:
                self._json({"ok": False, "error": "opencode executable not found"}, 500)
            return

        self._json({"error": "not found"}, 404)


def serve(host="127.0.0.1", port=None):
    if port is None:
        port = int(os.environ.get("FD_BOARD_PORT", "20526"))
    httpd = ThreadingHTTPServer((host, port), Handler)
    print("FlowDeck board  ->  http://%s:%d/" % (host, port))
    print("  fd-plan   : %s" % FD_PLAN)
    print("  workspace : %s" % WORKSPACE)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main():
    serve()


if __name__ == "__main__":
    main()
