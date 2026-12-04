#!/usr/bin/env python3
"""dual-board 看板操作工具（唯一合法写板通道）· v1.2

设计目标：把 PROTOCOL.md §2 的「读 revision → O_EXCL 建锁 → 写 → revision+1 → 删锁」
从"靠双方 LLM 自觉执行"固化成代码，任何一方写 board.json 都必须经过本工具。

v1.2 变更（2026-09-27，lead 裁决后落地）：
  - 移除 reopen：completed 不可复改（采纳 codex 提案 ②），任务出问题开新任务引用旧任务
  - 归档改 JSONL：archive/tasks-YYYY-MM.jsonl + archive/inbox-<who>-YYYY-MM.jsonl（提案 ③）
  - 新增 scope-check：用 dispatch 基线 commit 机械校验 write_scopes 越界（提案 ⑥）
  - 新增 inbox-archive：已读段按月转档
  - 时间基准（裁定）：机器字段一律 ISO-8601 UTC；人类入口（inbox 标题）用北京时间 [MM-DD HH:MM]

退出码约定：
  0 成功 / 1 一般错误 / 2 用法错误 / 3 CAS 冲突（revision 不匹配）
  4 依赖未完成 / 5 状态非法 / 6 锁超时 / 7 scope 越界 / 8 无 git 基线（降级未验证）
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

BOARD_DIR = os.environ.get("DUAL_BOARD_DIR") or os.path.dirname(os.path.abspath(__file__))
BOARD = os.path.join(BOARD_DIR, "board.json")
LOCK = os.path.join(BOARD_DIR, "board.json.lock")
ARCHIVE_DIR = os.path.join(BOARD_DIR, "archive")
AUDIT_DIR = os.path.join(BOARD_DIR, "audit")   # 完成审计（人确认/自签留痕）；与 archive 语义分开，见 PROTOCOL §12.2
# --reviewed-by 的两个合法值：human = 用户确认过；auto = 低风险自签（审计按原值记录，不归一）
REVIEWED_BY_VALUES = ("human", "auto")
# Keep aligned with the protocol's two-round rework limit.
MAX_REWORK_ROUNDS = 2
# 证据行（$ <命令> / exit=N）不是授权原话，判「用户授权原话」时先剔掉
EVIDENCE_LINE_RE = re.compile(r"^(?:\$[^\S\n]+\S[^\n]*|exit=[0-9]+[ \t]*)$")
DISPATCH_DIR = os.path.join(BOARD_DIR, ".dispatch")
STALE_SEC = 600
LOCK_TRIES = 50          # 50 × 0.1s = 5s
LOCK_SLEEP = 0.1
DEFAULT_ROLES = {"lead": {"inbox": "inbox-lead.md", "engine": "dsh"},
                 "codex": {"inbox": "inbox-codex.md", "engine": "codex"},
                 "pi": {"inbox": "inbox-pi.md", "engine": "pi"},
                 "claude": {"inbox": "inbox-claude.md", "engine": "claude"}}

_INBOX_LOCKS = {}
_INBOX_LOCKS_GUARD = threading.Lock()

def _inbox_lock(path):
    key = os.path.abspath(path)
    with _INBOX_LOCKS_GUARD:
        return _INBOX_LOCKS.setdefault(key, threading.RLock())

def _atomic_text(path, text):
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try: os.unlink(tmp)
        except OSError: pass
        raise
VALID_STATUS = ("pending", "in_progress", "blocked", "completed", "abandoned")
TERMINAL = ("completed", "abandoned")
TASK_TEMPLATE_KEYS = ("frame", "session", "write_scopes", "blocked_by", "acceptance", "result", "steps")
FRAME = "双方都是用户目标的执行者，质疑前提是分内事不是越权。"


# ---------------------------------------------------------------- 基础

def die(code: int, msg: str) -> "None":
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def now_utc() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_bj() -> str:
    return (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=8)).strftime("%m-%d %H:%M")


def month_bj() -> str:
    return (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=8)).strftime("%Y-%m")


class _Lock:
    """O_EXCL 锁上下文；超 10 分钟且无存活持有者的残留锁可接管。"""

    def __enter__(self):
        # 数据目录不存在时自建（2026-10-26 修）：BOARD_DIR 默认是脚本所在目录（存在），但 board.sh
        # 会把它设成 $HOME/proj/dual-board —— 新装用户那里没有这个目录，旧代码直接在
        # os.open(LOCK, O_CREAT) 抛 FileNotFoundError，第一个动作就崩。本机因 9 月已手建过，从未触发。
        os.makedirs(BOARD_DIR, exist_ok=True)
        for _ in range(LOCK_TRIES):
            try:
                fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                self._contents = f"pid={os.getpid()} ts={time.time():.0f}\n".encode()
                os.write(fd, self._contents)
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(LOCK)
                except FileNotFoundError:
                    continue
                if age > STALE_SEC:
                    try:
                        with open(LOCK, "rb") as f:
                            if time.time() - os.fstat(f.fileno()).st_mtime <= STALE_SEC:
                                continue
                            contents = f.read()
                        owner = re.fullmatch(rb"pid=([1-9][0-9]*) ts=[0-9]+\n?", contents)
                        if owner:
                            # PID 复用可能将已退出的持有者误判为仍存活。
                            try:
                                os.kill(int(owner[1]), 0)
                            except (ProcessLookupError, ValueError, OverflowError):
                                pass
                            except PermissionError:
                                time.sleep(LOCK_SLEEP)
                                continue
                            else:
                                time.sleep(LOCK_SLEEP)
                                continue
                        os.unlink(LOCK)
                        print(f"warn: 接管废弃锁（age={int(age)}s）", file=sys.stderr)
                        continue
                    except FileNotFoundError:
                        continue
                time.sleep(LOCK_SLEEP)
        die(6, f"锁等待超时（{LOCK_TRIES * LOCK_SLEEP:.0f}s）：{LOCK} 被占用，请检查是否有残留进程")

    def __exit__(self, *exc):
        try:
            with open(LOCK, "rb") as f:
                contents = f.read()
            if contents == self._contents:
                os.unlink(LOCK)
        except FileNotFoundError:
            pass
        return False


def load_board(create: bool = False) -> dict:
    """create=True 时允许「看板不存在⇒返回空板」，由第一个写操作（new）落盘成型。

    2026-10-26 修：此前所有子命令都要求 board.json 已存在、且没有 init 入口 ——
    新装用户照协议跑 `board.sh new ...` 第一条就 die「看板不存在」，而本机那份
    是 2026-09-27 手建的，所以这个缺口从未被触发过。
    """
    if not os.path.exists(BOARD):
        if not create:
            die(1, f"看板不存在：{BOARD}")
        return {"revision": 0, "tasks": []}
    with open(BOARD, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("revision", 0)
    data.setdefault("tasks", [])
    return data


_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
def validate_roles(roles: object) -> None:
    if not isinstance(roles, dict) or not roles:
        raise ValueError("roles 必须是非空对象")
    inboxes = set()
    for role, spec in roles.items():
        if not isinstance(role, str) or not _ROLE_RE.fullmatch(role):
            raise ValueError(f"非法角色名：{role!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"角色 {role} 配置必须是对象")
        inbox, engine = spec.get("inbox"), spec.get("engine")
        if not isinstance(inbox, str) or not inbox or os.path.basename(inbox) != inbox or ".." in inbox:
            raise ValueError(f"角色 {role} inbox 必须是单个文件名")
        if inbox in inboxes:
            raise ValueError(f"inbox 重复：{inbox}")
        inboxes.add(inbox)
        if engine not in ("dsh", "codex", "pi", "claude"):
            raise ValueError(f"角色 {role} engine 非法：{engine!r}")

def load_roles(data: dict) -> dict:
    roles = data.get("roles", DEFAULT_ROLES)
    validate_roles(roles)
    return roles

def role_exists(roles: dict, role: str) -> bool:
    return role in roles

def inbox_path(roles: dict, role: str) -> str:
    if not role_exists(roles, role):
        die(5, f"角色不存在：{role}")
    return os.path.join(BOARD_DIR, roles[role]["inbox"])


def save_board(data: dict) -> None:
    """原子写：临时文件 + os.replace，避免半截 JSON。"""
    fd, tmp = tempfile.mkstemp(dir=BOARD_DIR, prefix=".board.tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, BOARD)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def find_task(data: dict, task_id: str) -> dict:
    for t in data["tasks"]:
        if t.get("id") == task_id:
            return t
    die(1, f"任务不存在：{task_id}")


def check_cas(data: dict, expect: int | None) -> None:
    if expect is not None and data["revision"] != expect:
        die(3, f"CAS 冲突：期望 revision={expect}，实际 {data['revision']}（请重读看板后重试）")


def completed_ids(data: dict) -> set:
    """已完成任务的 id 集合 = 板上 completed + 审计里已出板的 completed。

    为什么必须读审计：`complete` 会把任务从板上删掉（v1.3 §12.1 完成即出板），
    只看 data["tasks"] 的话，依赖一个已正常出板的任务会永远显示"未完成"。
    """
    ids = {t["id"] for t in data["tasks"] if t.get("status") == "completed"}
    try:
        for fn in os.listdir(AUDIT_DIR):
            if not (fn.startswith("completed-") and fn.endswith(".jsonl")):
                continue
            with open(os.path.join(AUDIT_DIR, fn), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue  # 半截行不致命，容错继续
                    tid = rec.get("id")
                    if isinstance(tid, str) and tid:
                        ids.add(tid)
    except FileNotFoundError:
        pass
    return ids


def abandoned_ids(data: dict) -> set:
    """已放弃的 id 集合（只看板）。abandon 是终态但不出板（只有 complete 出板），
    所以不读审计——审计目录只有 completed-*.jsonl。
    """
    return {t["id"] for t in data["tasks"] if t.get("status") == "abandoned"}


def dependency_state(data: dict, task: dict, done_ids: set | None = None,
                     abandoned_task_ids: set | None = None) -> tuple[list, list]:
    """把 blocked_by 的不满足项拆成两类。

    2026-11-10 定（方案 B）：abandon 是「放弃」不是「完成」，但它解锁依赖方。
    否则依赖一个被放弃的任务会永久卡在 blocked。
    返回 (missing, abandoned)：
      - missing   仍然阻塞（退出码 4）
      - abandoned 放行，但调用方必须显式提示——这一环是断的，下游开工可能缺前置产出
    """
    deps = task.get("blocked_by") or []
    if not deps:
        return [], []
    done = completed_ids(data) if done_ids is None else done_ids
    gone = abandoned_ids(data) if abandoned_task_ids is None else abandoned_task_ids
    missing = [b for b in deps if b not in done and b not in gone]
    abandoned = [b for b in deps if b in gone and b not in done]
    return missing, abandoned


def check_deps(data: dict, task: dict) -> None:
    missing, abandoned = dependency_state(data, task)
    if missing:
        die(4, f"依赖未完成：{', '.join(missing)}")
    if abandoned:
        print(f"warn: 依赖已放弃，按约定解锁：{', '.join(abandoned)}", file=sys.stderr)


def commit(data: dict, entry: str) -> None:
    data["revision"] = int(data.get("revision", 0)) + 1
    print(f"ok: {entry} → revision={data['revision']}")


def fill_template(task: dict) -> dict:
    """补全 §2 模板字段，避免 schema 与实例脱节（v1.1 实证问题）。"""
    task.setdefault("frame", FRAME)
    task.setdefault("session", None)
    task.setdefault("write_scopes", [])
    task.setdefault("blocked_by", [])
    task.setdefault("acceptance", "")
    task.setdefault("result", "")
    task.setdefault("steps", [])
    return task


def parse_steps(value: str) -> list[dict]:
    """Parse comma-separated task steps without changing task lifecycle state."""
    if not value:
        die(2, "steps 不能为空，至少需要 1 项")
    if len(value) > 4000:
        die(2, f"steps 总长度超限：{len(value)} 字符（上限 4000）")
    raw_items = value.split(",")
    if len(raw_items) > 20:
        die(2, f"steps 项数超限：{len(raw_items)} 项（上限 20）")
    if any(not item.strip() for item in raw_items):
        die(2, "steps 含空条目（请检查首尾逗号、连续逗号或空白项）")
    parsed = []
    for index, item in enumerate(raw_items, 1):
        if item.count("::") > 1:
            die(2, f"steps 第 {index} 项格式错误：最多只能包含一个 ::")
        if "::" in item:
            description, status = item.rsplit("::", 1)
            description = description.strip()
            status = status.strip()
            if status not in ("pending", "done"):
                die(2, f"steps 第 {index} 项状态非法：{status!r}（只接受 pending 或 done）")
        else:
            description = item.strip()
            status = "pending"
        if not description:
            die(2, f"steps 第 {index} 项描述不能为空")
        if len(description) > 200:
            die(2, f"steps 第 {index} 项描述超限：{len(description)} 字符（上限 200）")
        parsed.append({"text": description, "status": status})
    return parsed


# ---------------------------------------------------------------- 子命令

def cmd_new(a) -> None:
    with _Lock():
        data = load_board(create=True)
        check_cas(data, a.expect)
        if any(t.get("id") == a.id for t in data["tasks"]):
            die(1, f"任务 id 已存在：{a.id}")
        task = fill_template({
            "id": a.id,
            "subject": a.subject,
            "task": a.task,
            "context": a.context or "",
            "status": "pending",
            "owner": None,
            "write_scopes": [s for s in (a.scope or "").split(",") if s],
            "blocked_by": [s for s in (a.blocked or "").split(",") if s],
            "acceptance": a.acceptance or "",
            "session": a.session,
            "engine": a.engine,
            "result": "",
            "attempts": 0,
            "createdAt": now_utc(),
            "updated_at": now_utc(),
        })
        # 写域按声明字符串精确求交；终态任务不再占用。
        if a.allow_overlap:
            print("warn: --allow-overlap 已跳过写域重叠检查", file=sys.stderr)
        elif task["write_scopes"]:
            scopes = set(task["write_scopes"])
            for existing in data["tasks"]:
                if existing.get("status") in TERMINAL:
                    continue
                overlap = sorted(scopes & set(existing.get("write_scopes", [])))
                if overlap:
                    die(7, f"写域重叠：{', '.join(overlap)} 已被 {existing['id']} 占用"
                           "（并行会互相覆盖；确需并行请加 --allow-overlap）")

        # 审计中的完成任务允许作为依赖；自依赖优先报环而非不存在。
        tasks = {t["id"]: t for t in data["tasks"]}
        if a.id in task["blocked_by"]:
            die(4, f"依赖成环：{a.id} → {a.id}")
        if task["blocked_by"]:
            done = completed_ids(data)
            for bid in task["blocked_by"]:
                if bid not in tasks and bid not in done:
                    die(4, f"依赖不存在：{bid}")
            # 迭代 DFS 避免长依赖链触及递归上限；visited 防止旧环无限遍历。
            visited = set()
            stack = [(bid, [a.id, bid]) for bid in task["blocked_by"]]
            while stack:
                bid, path = stack.pop()
                if bid == a.id:
                    die(4, f"依赖成环：{' → '.join(path)}")
                if bid in visited:
                    continue
                visited.add(bid)
                for dep in tasks.get(bid, {}).get("blocked_by", []):
                    stack.append((dep, path + [dep]))
        data["tasks"].append(task)
        commit(data, f"新建 {a.id}")
        save_board(data)


def renew_lease(t, seconds=None, new=False):
    seconds = seconds if seconds is not None else t.get("lease_seconds", 300)
    if not isinstance(seconds, int) or seconds <= 0:
        die(2, "lease_seconds 必须是正整数")
    stamp = _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")
    if new:
        t["claimed_at"] = stamp
        # Claim timestamp is also a generation token: old waiters cannot renew a takeover.
        t["child_pid"] = None
        t["child_start"] = None
    t["heartbeat_at"] = stamp
    t["lease_seconds"] = seconds


def cmd_touch(a):
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if t.get("status") != "in_progress" or t.get("owner") != a.owner or t.get("claimed_at") != a.claimed_at:
            die(5, "租约 owner/generation 不匹配或任务非运行中")
        renew_lease(t)
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 活动续租")
        save_board(data)


def cmd_reclaim(a):
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if not role_exists(load_roles(data), a.owner):
            die(5, f"角色不存在：{a.owner}")
        try:
            stamp = _dt.datetime.fromisoformat(t["heartbeat_at"].replace("Z", "+00:00"))
            expired = (_dt.datetime.now(_dt.timezone.utc) - stamp).total_seconds() >= t["lease_seconds"]
        except (KeyError, ValueError, TypeError):
            die(5, "无有效租约，不能自动回收")
        if t.get("status") != "in_progress" or not t.get("owner") or not expired:
            die(5, "只可回收持 owner 且已过期的运行中租约")
        if not a.reason.strip():
            die(2, "回收原因不能为空")
        t.setdefault("lease_history", []).append({"at": now_utc(), "owner": t["owner"],
            "claimed_at": t.get("claimed_at"), "heartbeat_at": t["heartbeat_at"],
            "reason": a.reason, "new_owner": a.owner})
        renew_lease(t, a.lease_seconds, new=True)
        t["owner"] = a.owner
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 租约回收 by {a.owner}: {a.reason}")
        save_board(data)


def cmd_claim(a) -> None:
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        roles = load_roles(data)
        if not role_exists(roles, a.owner):
            die(5, f"角色不存在：{a.owner}")
        t = find_task(data, a.id)
        check_deps(data, t)
        if t.get("status") not in ("pending", "blocked"):
            die(5, f"{a.id} 状态为 {t.get('status')}，不可认领")
        if t.get("status") == "blocked" or t.get("owner") is not None:
            t["attempts"] = int(t.get("attempts", 0)) + 1
        else:
            t.setdefault("attempts", 0)
        if not t.get("base"):
            workdir = t.get("workdir") or "."
            r = subprocess.run(["git", "-C", workdir, "rev-parse", "--short", "HEAD"],
                               capture_output=True, text=True)
            if r.returncode == 0:
                t["base"] = r.stdout.strip()
            else:
                scopes = t.get("write_scopes") or []
                if scopes:
                    digest = hashlib.sha256()
                    count = 0
                    snapshot = {}
                    for scope in scopes:
                        p = os.path.join(workdir, scope)
                        paths = [p] if os.path.isfile(p) else []
                        if os.path.isdir(p):
                            paths = [os.path.join(root, fn) for root, _, files in os.walk(p) for fn in files]
                        for path in sorted(paths):
                            rel = os.path.relpath(path, workdir).replace(os.sep, "/")
                            with open(path, "rb") as fh: content_hash = hashlib.sha256(fh.read()).hexdigest()
                            digest.update(rel.encode()); digest.update(b"\0"); digest.update(content_hash.encode())
                            snapshot[rel] = content_hash
                            count += 1
                    t["base"] = f"md5:{count}:{digest.hexdigest()[:12]}"
                    t["_base_snapshot"] = snapshot
                else:
                    print("warn: 非 git workdir 且无 write_scopes，未记录基线", file=sys.stderr)
        renew_lease(t, a.lease_seconds, new=True)
        t["owner"] = a.owner
        t["status"] = "in_progress"
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 认领 by {a.owner}")
        save_board(data)


def _review_quote(result):
    """返回 --result 里剥掉证据行（`$ <命令>` / `exit=N`）与空行后剩下的「授权原话」。

    只用于 human：空串说明结果里只有命令证据，没有用户说过的话。
    """
    lines = [ln.strip() for ln in str(result or "").splitlines()]
    return "\n".join(ln for ln in lines if ln and not EVIDENCE_LINE_RE.match(ln)).strip()


def cmd_complete(a) -> None:
    reviewed = getattr(a, "reviewed_by", None)
    keep = getattr(a, "keep", False)
    if reviewed is not None and reviewed not in REVIEWED_BY_VALUES:
        die(5, "--reviewed-by 只接受 human|auto（Agent 自报不算）")
    if not keep and reviewed is None:
        die(5, "未经人确认的完成不算完成：出板需要 --reviewed-by human|auto（Agent 自报不算）；"
               "自动化交付请用 --keep 留在板等人审")
    if reviewed == "human" and (
        not re.search(r"(?m)^\$[^\S\n]+\S[^\n]*$", a.result)
        or not re.search(r"(?m)^exit=[0-9]+[ \t]*$", a.result)
    ):
        die(2, "人审 complete 的 --result 必须含 $ <命令> 行与 exit=<非负整数> 行；自动化请用 --keep")
    if reviewed == "human" and not _review_quote(a.result):
        die(2, "人审 complete 的 --result 必须含用户授权原话（不能只剩 $ <命令> / exit=N 证据行）；"
               "低风险自动签请用 --reviewed-by auto")
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if int(t.get("attempts", 0)) >= MAX_REWORK_ROUNDS:
            die(3, f"返工已达 {MAX_REWORK_ROUNDS} 轮，请拆小任务或改由主 AI 处理")
        pending_review = bool((t.get("review") or {}).get("pending"))
        review_finalization = (t.get("status") == "completed" and pending_review
                               and reviewed == "human" and not keep)  # auto 不得替人签字
        if t.get("status") in TERMINAL and not review_finalization:
            die(5, f"{a.id} 已终结（{t['status']}），completed 不可复改——有问题请开新任务并引用 {a.id}")
        if not a.result.strip():
            die(2, "complete 必须给 --result（产出位置 + 摘要）")
        if t.get("owner") and a.owner and t["owner"] != a.owner and not a.force:
            die(5, f"{a.id} owner 是 {t['owner']}，{a.owner} 无权完成（--force 可覆盖）")
        reviewed_at = now_utc()
        t["status"] = "completed"
        t["owner"] = t.get("owner") or a.owner
        t["result"] = a.result
        t["updated_at"] = reviewed_at
        if reviewed in REVIEWED_BY_VALUES:
            t["reviewed_by"] = reviewed        # 照实写 human/auto，便于统计自动签比例
            t["reviewed_at"] = reviewed_at
            if "review" in t:
                t["review"]["pending"] = bool(keep and reviewed == "auto")
        if keep:
            t.setdefault("review", {"pending": True, "at": reviewed_at})
        summary = a.result.strip().splitlines()[0][:120]
        if getattr(a, "keep", False):
            commit(data, f"{a.id} 完成（--keep 保留在板）")
            save_board(data)
            print(f"ok: {a.id} 完成（按要求保留在板）")
            return
        month = month_bj()
        _append_jsonl(os.path.join(AUDIT_DIR, f"completed-{month}.jsonl"),
                      [dict(t, recorded_at=now_utc())])
        # v1.3 §12.1：完成即出板，板上只留在办/挂起；§12.4：channel 只留窗口
        data["tasks"] = [x for x in data["tasks"] if x.get("id") != a.id]
        # 有意对齐 board.sh ready：终态出板须移除依赖引用，否则依赖方永久卡住。
        for dependent_task in data["tasks"]:
            if a.id in (dependent_task.get("blocked_by") or []):
                dependent_task["blocked_by"] = [b for b in dependent_task["blocked_by"] if b != a.id]
        commit(data, f"{a.id} 完成（目的达成）· 出板")
        save_board(data)
        _channel_note(f"{a.id} ✔ 目的达成：{summary}")
        removed = _channel_trim(keep=CHANNEL_KEEP, drop_task=a.id)
    print(f"ok: {a.id} 已完成并出板（channel 清理 {removed} 条过程行）；"
          f"结论/教训写 RESTORE（§12.1）")


def cmd_block(a) -> None:
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if t.get("status") in TERMINAL:
            die(5, f"{a.id} 已终结，不可置 blocked")
        t["status"] = "blocked"
        t["result"] = (t.get("result") or "") + f"\n[blocked {now_utc()}] {a.reason}"
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 置 blocked")
        save_board(data)


def cmd_abandon(a) -> None:
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if t.get("status") in TERMINAL:
            die(5, f"{a.id} 已终结（{t['status']}），终态不可再改——要重做请开新任务并引用它")
        t["status"] = "abandoned"
        t["result"] = (t.get("result") or "") + f"\n[abandoned {now_utc()}] {a.reason}"
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 置 abandoned")
        save_board(data)


def cmd_roles(a) -> None:
    """角色管理（N 角色泛化的配置入口 · 2026-11-03 补）。

    S3/S4 当时只做了 roles 模型 + validate_roles + --to ROLE，没留配置入口，
    实际跑起来只有 DEFAULT_ROLES 里的 codex 一个执行方角色 ⇒ Pi 被唤醒后
    读到的仍是 inbox-codex.md。这里补 show / set 两个动作。
    """
    if a.action == "show":
        with _Lock():
            data = load_board()
        print(json.dumps(load_roles(data), ensure_ascii=False, indent=2, sort_keys=True))
        return
    if a.action != "set":
        die(2, "roles 需要 show 或 set")
    role = a.role
    if not role:
        die(2, "roles set 需要角色名：roles set <role> --engine <dsh|codex|pi|claude> [--inbox <file>]")
    if a.engine not in ("dsh", "codex", "pi", "claude"):
        die(5, f"engine 非法：{a.engine}（只允许 dsh / codex / pi / claude）")
    with _Lock():
        data = load_board()
        roles = dict(load_roles(data))
        spec = dict(roles.get(role) or {})
        spec["engine"] = a.engine
        spec["inbox"] = a.inbox or spec.get("inbox") or f"inbox-{role}.md"
        roles[role] = spec
        validate_roles(roles)
        data["roles"] = roles
        commit(data, f"角色 {role} → engine={spec['engine']} inbox={spec['inbox']}")
        save_board(data)


def cmd_set(a) -> None:
    allow = {"owner", "session", "engine", "result", "acceptance", "subject", "context", "status",
             "write_scopes", "blocked_by", "steps", "child_pid", "child_start"}
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        roles = load_roles(data)
        t = find_task(data, a.id)
        for pair in a.pairs:
            if "=" not in pair:
                die(2, f"--field 需 key=value 形式：{pair}")
            k, v = pair.split("=", 1)
            if k in ("base", "attempts", "createdAt", "_base_snapshot") or k not in allow:
                die(2, f"字段不可改：{k}（允许：{', '.join(sorted(allow))}）")
            if k == "status":
                if v not in VALID_STATUS:
                    die(5, f"非法状态：{v}")
                if v in TERMINAL:
                    die(5, f"不可通过 set 直接写入终态：{v}——请使用 complete / abandon")
                if t.get("status") in TERMINAL:
                    die(5, f"{a.id} 已终结（{t['status']}），终态不可再改（含改回 pending）"
                           f"——要重做请开新任务并引用它")
            if k == "owner" and v and not role_exists(roles, v):
                die(5, f"角色不存在：{v}")
            if k == "engine" and v not in ("dsh", "codex", "pi", "claude"):
                die(5, f"engine 非法：{v}")
            if k in ("child_pid", "child_start"):
                t[k] = None if v in ("", "null") else v
            elif k == "steps":
                t[k] = parse_steps(v)
            else:
                t[k] = [x for x in v.split(",") if x] if k in ("write_scopes", "blocked_by") else v
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 字段更新")
        save_board(data)


def cmd_failure(a) -> None:
    """派单诊断元数据；不改变任务状态或创建时间。"""
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        t = find_task(data, a.id)
        if a.clear:
            t.pop("failure", None)
        else:
            t["failure"] = {"reason": a.reason, "at": now_utc()}
        t["updated_at"] = now_utc()
        commit(data, f"{a.id} 派单诊断更新")
        save_board(data)


def cmd_ready(a) -> None:
    """列出现在可以开工的任务：status ∈ {pending, blocked} 且 blocked_by 全部已了结（completed ∪ abandoned）。

    abandon 是放弃不是完成，但解锁依赖方，并显式标出缺失前置产出的风险。

    与 cmd_claim 的状态门对齐（claim 接受 pending|blocked）：blocked 是「挂起待续」（协议 §12.1），
    前置齐了就该能被派，不能从 ready 里无声消失。
    只读：不加锁、不写盘、不改 revision、无任何副作用。
    依赖判定复用 dependency_state（与 check_deps 一致）。
    """
    data = load_board()
    ready, blocked = [], []
    candidates = [t for t in data["tasks"]
                  if t.get("status") in ("pending", "blocked")]
    has_dependencies = any(t.get("blocked_by") for t in candidates)
    done_ids = completed_ids(data) if has_dependencies else set()
    abandoned_task_ids = abandoned_ids(data) if has_dependencies else set()
    for t in candidates:
        missing, abandoned = dependency_state(data, t, done_ids, abandoned_task_ids)
        (blocked if missing else ready).append((t, missing, abandoned))

    if getattr(a, "json", False):
        print(json.dumps({
            "revision": data.get("revision"),
            "ready": [{"id": t.get("id"), "subject": t.get("subject", ""),
                       "blocked_by": t.get("blocked_by") or [], "owner": t.get("owner") or "",
                       "abandoned_deps": abandoned}
                      for t, _, abandoned in ready],
            "blocked": [{"id": t.get("id"), "subject": t.get("subject", ""), "missing": miss}
                        for t, miss, _ in blocked],
        }, ensure_ascii=False, indent=2))
        return

    for t, _, abandoned in ready:
        suffix = f" [dep-abandoned:{','.join(abandoned)}]" if abandoned else ""
        print("%-10s %-40s blocked_by=%-20s owner=%s%s" % (
            t.get("id", "-"), (t.get("subject") or "")[:40],
            ",".join(t.get("blocked_by") or []) or "-", t.get("owner") or "-", suffix))
    print("ready: %d / blocked: %d / tasks: %d / revision: %s" % (
        len(ready), len(blocked), len(data["tasks"]), data.get("revision")))


def cmd_show(a) -> None:
    data = load_board()
    tasks = data["tasks"] if not a.id else [find_task(data, a.id)]
    if a.json:
        print(json.dumps({"revision": data["revision"], "tasks": tasks}, ensure_ascii=False, indent=2))
        return
    print(f"revision={data['revision']}  tasks={len(data['tasks'])}")
    for t in tasks:
        print(f"  {t['id']:<6} {t.get('status',''):<12} owner={str(t.get('owner')):<6} "
              f"blocked_by={t.get('blocked_by')}  {t.get('subject','')} "
              f"child_pid={t.get('child_pid')} child_start={t.get('child_start')} "
              f"review.pending={t.get('review', {}).get('pending', False)} "
              f"failure={json.dumps(t.get('failure'), ensure_ascii=False)}")
        if a.id:
            print(f"    task: {t.get('task','')}")
            print(f"    scopes: {t.get('write_scopes')}  session: {t.get('session')}")
            for index, step in enumerate(t.get("steps") or [], 1):
                print(f"    {index}. [{step.get('status', '')}] {step.get('text', '')}")
            print(f"    acceptance: {t.get('acceptance','')}")
            print(f"    result: {(t.get('result') or '').strip()[:400]}")


def _roles_for_command() -> dict:
    return load_roles(load_board())


def cmd_inbox_append(a) -> None:
    roles = _roles_for_command(); path = inbox_path(roles, a.who)
    if not role_exists(roles, a.sender):
        die(2, f"sender 不是已知角色：{a.sender}")
    head = f"\n## [{now_bj()}] 来自 {a.sender}\n"
    body = a.text if a.text is not None else sys.stdin.read()
    with _inbox_lock(path):
        current = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        _atomic_text(path, current + head + body.rstrip("\n") + "\n")
    print(f"ok: 追加到 {roles[a.who]['inbox']}（{a.sender}）")


_SECTION_RE = re.compile(r"^## \[", re.M)


def read_sections(who: str):
    """返回 [(段文本, 是否已读)]，按标题行是否含 [已读] 判定。"""
    path = inbox_path(_roles_for_command(), who)
    if not os.path.exists(path):
        return []
    with _inbox_lock(path):
        text = open(path, encoding="utf-8").read()
    starts = [m.start() for m in _SECTION_RE.finditer(text)]
    out = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(text)
        seg = text[s:e].strip()
        out.append((seg, "[已读]" in seg.splitlines()[0]))
    return out


def cmd_inbox_unread(a) -> None:
    roles = _roles_for_command()
    segs = [s for s, read in read_sections(a.who) if not read]
    if not segs:
        print(f"（{roles[a.who]['inbox']} 无未读）", file=sys.stderr)
        return
    print("\n\n".join(segs))


def cmd_inbox_read(a) -> None:
    """给未读段标题行追加 [已读] 标注（本工具代劳，避免手改整行出错）。"""
    roles = _roles_for_command(); path = inbox_path(roles, a.who)
    if not os.path.exists(path):
        die(1, f"收件箱不存在：{path}")
    with _inbox_lock(path):
        lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
        marked = 0
        for i, ln in enumerate(lines):
            if ln.startswith("## [") and "[已读]" not in ln:
                if a.match and a.match not in ln: continue
                lines[i] = ln.rstrip("\n") + " [已读]\n"
                marked += 1
                if a.match: break
        if not marked:
            print("（无未读需标注）", file=sys.stderr)
            return
        _atomic_text(path, "".join(lines))
    print(f"ok: 标注 {marked} 条已读 → {roles[a.who]['inbox']}")


def _append_jsonl(path: str, records: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


# 2026-10-28 修：原先用 dirname(__file__)，脚本收编进插件后 CHANNEL 落到插件目录
# → complete 的"清场"清的是插件里那个空文件，真正在看的 channel.md 从未被写过。
# 与 BOARD_DIR 统一：运行数据一律跟着 DUAL_BOARD_DIR 走。
CHANNEL = os.path.join(BOARD_DIR, "channel.md")
CHANNEL_KEEP = 10


def _bj_stamp() -> str:
    """channel 行首时间戳（§12.4：北京时 + 必须带日期）。"""
    # 注意：本模块导入是 `import datetime as _dt`（别名），写 datetime.xxx 会 NameError —— v1.3 实测踩过
    tz = _dt.timezone(_dt.timedelta(hours=8))
    return _dt.datetime.now(tz).strftime("%m-%d %H:%M")


def _channel_note(text: str, who: str = "lead") -> None:
    with open(CHANNEL, "a", encoding="utf-8") as f:
        f.write(f"[{_bj_stamp()}] {who} ▸ {text}\n")


def _channel_trim(keep: int = CHANNEL_KEEP, drop_task: str | None = None) -> int:
    """channel 窗口化（§12.4）：保留头部说明 + 最近 keep 条事件行（以 `[` 开头）。
    drop_task 指定时先清掉该任务的过程行（完成即清场）。返回移除的事件行数。"""
    if not os.path.exists(CHANNEL):
        return 0
    lines = open(CHANNEL, encoding="utf-8").read().splitlines()
    header = [l for l in lines if not l.startswith("[")]
    events = [l for l in lines if l.startswith("[")]
    before = len(events)
    if drop_task:
        events = [l for l in events if drop_task not in l]
    kept = events[-keep:] if keep > 0 else []
    while header and not header[-1].strip():
        header.pop()
    text = "\n".join(header) + ("\n" if header else "")
    if kept:
        text += "\n".join(kept) + "\n"
    open(CHANNEL, "w", encoding="utf-8").write(text)
    return before - len(kept)


def cmd_reset(a) -> None:
    """回到自然最初（§12.5）：清空 tasks；revision 保持单调递增，绝不归零。"""
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        live = [t for t in data["tasks"] if t.get("status") not in TERMINAL]
        if live and not a.force:
            die(5, "板上还有未终结任务：" + ", ".join(t["id"] for t in live) + "（先完成/挂起/放弃，或 --force）")
        n = len(data["tasks"])
        data["tasks"] = []
        data["epoch"] = int(data.get("epoch", 1)) + 1
        commit(data, f"reset：清空 {n} 条任务，epoch={data['epoch']}（revision 单调保留）")
        save_board(data)
        epoch = data["epoch"]
    print(f"ok: 看板回到最初（tasks=0，epoch={epoch}，revision 单调保留）")


def cmd_channel_trim(a) -> None:
    """手动把 channel 归到窗口大小（§12.4）。"""
    removed = _channel_trim(keep=a.keep, drop_task=a.drop_task)
    print(f"ok: channel 移除 {removed} 条，保留最近 {a.keep} 条")


def cmd_archive(a) -> None:
    """把 before 之前终结的任务转档为 archive/tasks-YYYY-MM.jsonl。"""
    if not a.before:
        die(2, "archive 必须给 --before <ISO时间>（只归档该时间之前终结的任务）")
    try:
        before = _dt.datetime.fromisoformat(a.before.replace("Z", "+00:00"))
        if before.tzinfo is None:
            before = before.replace(tzinfo=_dt.timezone.utc)
        before = before.astimezone(_dt.timezone.utc)
    except (ValueError, AttributeError):
        die(2, "archive --before 必须是有效 ISO-8601 时间")
    month = a.month or month_bj()
    base = os.path.basename(BOARD)
    with _Lock():
        data = load_board()
        check_cas(data, a.expect)
        keep, moved = [], []
        for t in data["tasks"]:
            updated_at = t.get("updated_at")
            try:
                updated = _dt.datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=_dt.timezone.utc)
                updated = updated.astimezone(_dt.timezone.utc)
            except (ValueError, AttributeError):
                updated = None
            if t.get("status") in TERMINAL and updated is not None and updated < before:
                moved.append(t)
            else:
                keep.append(t)
        if not moved:
            print("（无符合条件的终结任务，看板未改动）", file=sys.stderr)
            return
        # 先落档案（append-only JSONL），成功后再从活跃看板移除
        _append_jsonl(os.path.join(ARCHIVE_DIR, f"tasks-{month}.jsonl"),
                      [dict(t, archived_at=now_utc()) for t in moved])
        data["tasks"] = keep
        commit(data, f"归档 {len(moved)} 条（{base}）→ archive/tasks-{month}.jsonl")
        save_board(data)
    print(f"ok: {len(moved)} 条已转档 archive/tasks-{month}.jsonl：{', '.join(t['id'] for t in moved)}")


def cmd_inbox_archive(a) -> None:
    """把已读段及指定日期前的未读段转档。"""
    month = a.month or month_bj()
    path = inbox_path(_roles_for_command(), a.who)
    if not os.path.exists(path):
        die(1, f"收件箱不存在：{path}")
    with _inbox_lock(path):
        text = open(path, encoding="utf-8").read()
        starts = [m.start() for m in _SECTION_RE.finditer(text)]
        if not starts:
            print("（收件箱无消息段）", file=sys.stderr); return
        head = text[:starts[0]]
        keep_segs, moved_segs = [], []
        for i, s in enumerate(starts):
            e = starts[i + 1] if i + 1 < len(starts) else len(text)
            seg = text[s:e]
            first = seg.splitlines()[0]
            expired_unread = False
            if a.expire_unread_before and "[已读]" not in first:
                match = re.search(r"\[(\d{2})-(\d{2}) (\d{2}):(\d{2})\]", first)
                if match:
                    month_num, day_num, hour, minute = map(int, match.groups())
                    now = _dt.datetime.now(_dt.timezone.utc)
                    local = _dt.datetime(now.year, month_num, day_num, hour, minute, tzinfo=_dt.timezone(_dt.timedelta(hours=8)))
                    if local < _dt.datetime.fromisoformat(a.expire_unread_before): expired_unread = True
            if "[已读]" in first or expired_unread:
                if expired_unread: seg = seg.replace(first, first + " [expired-unread]", 1)
                moved_segs.append(seg)
            else: keep_segs.append(seg)
        if not moved_segs:
            print("（无已读段可归档）", file=sys.stderr); return
        _append_jsonl(os.path.join(ARCHIVE_DIR, f"inbox-{a.who}-{month}.jsonl"),
                      [{"archived_at": now_utc(), "content": seg.strip()} for seg in moved_segs])
        _atomic_text(path, head.rstrip("\n") + ("\n\n" if head.strip() else "") + "\n".join(
            s.strip() for s in keep_segs) + ("\n" if keep_segs else ""))
    print(f"ok: {len(moved_segs)} 段已读转档 archive/inbox-{a.who}-{month}.jsonl")


def _scope_hashes_now(workdir: str, scopes) -> dict:
    """交付后重算 write_scopes 覆盖文件的 sha256（与 dispatch 侧快照同构）。

    #4：脏工作区下 git 分不清「派单前就脏」与「派单后又被改」，哈希可以。
    """
    out = {}
    wd = os.path.abspath(workdir)
    for s in scopes or []:
        base = s if os.path.isabs(s) else os.path.join(wd, s)
        files = []
        if os.path.isfile(base):
            files = [base]
        elif os.path.isdir(base):
            for root, dirs, names in os.walk(base):
                dirs[:] = [d for d in dirs if d != ".git"]
                files.extend(os.path.join(root, n) for n in names)
        for f in files:
            try:
                rel = os.path.relpath(f, wd).replace(os.sep, "/")
                with open(f, "rb") as fh:
                    out[rel] = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                continue
    return out


def _load_base_record(task_id: str):
    """读 .dispatch/<id>.base；v1.2 为 JSON，v1.1 为纯 commit 行（兼容）。"""
    path = os.path.join(DISPATCH_DIR, f"{task_id}.base")
    if not os.path.exists(path):
        return None
    raw = open(path, encoding="utf-8").read().strip()
    try:
        rec = json.loads(raw)
        return {"commit": rec.get("commit"), "write_scopes": rec.get("write_scopes") or [],
                "workdir": rec.get("workdir"), "dirty_before": rec.get("dirty_before") or []}
    except json.JSONDecodeError:
        return {"commit": raw.splitlines()[0] if raw else None, "write_scopes": [],
                "workdir": None, "dirty_before": []}


def cmd_scope_check(a) -> None:
    """用 dispatch 基线 commit + write_scopes 机械校验越界（提案 ⑥）。

    变更集 = 已跟踪文件改动（git diff）∪ 未跟踪新增（git ls-files --others）
             减去派单前就存在的脏文件（.base 的 dirty_before）。
    只查 git diff 会漏掉新建文件——这是本工具首版实测的假通过。
    """
    rec = _load_base_record(a.id)
    if rec is None:
        die(1, f"无派单基线记录：{DISPATCH_DIR}/{a.id}.base（未经 dispatch.sh 派单或记录缺失）")
    data = load_board()
    task = next((t for t in data["tasks"] if t.get("id") == a.id), None)
    workdir = a.workdir or rec.get("workdir") or "."
    scopes = rec.get("write_scopes") or (task or {}).get("write_scopes") or []
    commit = rec.get("commit")
    scope_hashes = rec.get("scope_hashes") or {}
    no_git = (not commit) or commit == "no-git"
    if no_git and not scope_hashes:
        print("warn: workdir 无 git 基线且派单时无哈希快照，scope 校验降级为『未验证』", file=sys.stderr)
        sys.exit(8)
    if no_git:
        print("warn: workdir 无 git 基线，本次改用派单时的 sha256 快照校验", file=sys.stderr)

    def git(*args) -> str:
        r = subprocess.run(["git", "-C", workdir, "-c", "core.quotepath=false", *args],
                           capture_output=True, text=True)
        if r.returncode != 0:
            die(1, f"git {' '.join(args)} 失败（workdir={workdir}）：{r.stderr.strip()}")
        return r.stdout

    def unquote(p: str) -> str:
        """git 对含特殊字符的路径会加引号；quotepath=false 时中文已是原文。"""
        p = p.strip()
        if not (p.startswith('"') and p.endswith('"') and len(p) >= 2):
            return p
        raw, out, i = p[1:-1], bytearray(), 0
        simple = {"n": 10, "t": 9, "\\": 92, '"': 34, "a": 7, "b": 8, "f": 12, "r": 13, "v": 11}
        while i < len(raw):
            c = raw[i]
            if c == "\\" and raw[i + 1:i + 4].isdigit() and len(raw[i + 1:i + 4]) == 3:
                out.append(int(raw[i + 1:i + 4], 8)); i += 4
            elif c == "\\" and i + 1 < len(raw):
                out.append(simple.get(raw[i + 1], ord(raw[i + 1]))); i += 2
            else:
                out.extend(c.encode()); i += 1
        return out.decode("utf-8", "replace")

    def paths(out: str) -> set:
        return {unquote(x) for x in out.splitlines() if x.strip()}

    tracked, untracked = set(), set()
    if not no_git:
        tracked = paths(git("diff", "--name-only", commit, "--"))
        untracked = paths(git("ls-files", "--others", "--exclude-standard"))
    dirty_before = set(rec.get("dirty_before") or [])
    # .dispatch 基线文件与锁是派单/写板工具自身产物，不算任务产出
    # 协议授权的管理/通讯文件不算任务产出（工具自身产物 + 双方共写通讯件）。
    # 注意：git 给的路径是相对 workdir 的，可能是 "dual-board/xxx" —— 必须按看板目录
    # 相对 workdir 的真实前缀匹配，否则白名单形同虚设（v1.3 实测踩过）。
    # PROTOCOL.md 与 proposals/ 故意不放行——改协议须双方确认，越界就该报。
    board_rel = os.path.relpath(os.path.dirname(os.path.abspath(__file__)),
                                os.path.abspath(workdir)).replace(os.sep, "/")
    managed_prefixes = (f"{board_rel}/.dispatch/", f"{board_rel}/archive/")
    managed_files = {f"{board_rel}/{name}" for name in
                     ("board.json", "board.json.lock", "channel.md",
                      *(role["inbox"] for role in load_roles(data).values()))}
    # #4：派单时的 sha256 快照 —— 捞回「派单前就脏、派单后又被改」的真实改动。
    # 这类文件会被 dirty_before 整批排除，正是协议 §十一 记录的漏报来源。
    hash_changed = set()
    if scope_hashes:
        now_hashes = _scope_hashes_now(workdir, scopes)
        hash_changed = {p for p in set(scope_hashes) | set(now_hashes)
                        if scope_hashes.get(p) != now_hashes.get(p)}
    changed_set = (tracked | untracked) - dirty_before
    changed_set |= hash_changed
    changed = sorted(p for p in changed_set
                     if not p.startswith(managed_prefixes) and p not in managed_files)

    scopes_abs = [os.path.abspath(s if os.path.isabs(s) else os.path.join(workdir, s)) for s in scopes]
    violations, inside = [], []
    for c in changed:
        p = os.path.abspath(os.path.join(workdir, c))
        ok = any(p == s or p.startswith(s.rstrip("/") + "/") for s in scopes_abs)
        (inside if ok else violations).append(c)
    skipped = sorted(((tracked | untracked) & dirty_before) - hash_changed)
    print(f"task={a.id} workdir={workdir} baseline={commit[:12]} scopes={scopes}")
    for c in inside:
        print(f"  ✓ {c}")
    for c in violations:
        print(f"  ✗ 越界 {c}")
    for c in skipped:
        print(f"  · 派单前已脏，不计：{c}")
    if not scopes:
        print("warn: 该任务未列 write_scopes —— 按协议「没有列出 = 只读」，任何变更都算越界", file=sys.stderr)
    print(f"本次变更 {len(changed)} 个，越界 {len(violations)} 个")
    sys.exit(7 if violations else 0)


def cmd_doctor(a) -> None:
    """体检：锁残留 / schema 缺字段 / 状态与 owner 不一致 / revision 类型。"""
    problems = []
    if os.path.exists(LOCK):
        age = int(time.time() - os.path.getmtime(LOCK))
        problems.append(f"残留锁 board.json.lock（age={age}s，>600s 可自动接管）")
    data = load_board()
    try:
        roles = load_roles(data)
    except ValueError as error:
        roles = {}
        problems.append(f"roles schema：{error}")
    if roles:
        owners = set(roles)
        for t in data["tasks"]:
            if t.get("owner") and t.get("owner") not in owners:
                problems.append(f"{t.get('id')} owner 不在 roles：{t.get('owner')}")
            session = t.get("session")
            engine = t.get("engine")
            if session and engine is not None and engine not in ("dsh", "codex", "pi", "claude"):
                problems.append(f"{t.get('id')} engine 非法：{engine!r}")
            if session and engine is None:
                problems.append(f"{t.get('id')} session 非空但缺 engine（兼容旧板，视同 codex）")
    if not isinstance(data.get("revision"), int):
        problems.append(f"revision 非整数：{data.get('revision')!r}")
    seen = set()
    for t in data["tasks"]:
        tid = t.get("id")
        if tid in seen:
            problems.append(f"重复 id：{tid}")
        seen.add(tid)
        for k in TASK_TEMPLATE_KEYS:
            if k not in t:
                problems.append(f"{tid} 缺字段 `{k}`（v1.1 实证的 schema 脱节，v1.2 起 new 自动补全）")
        st = t.get("status")
        if st not in VALID_STATUS:
            problems.append(f"{tid} 非法状态：{st!r}")
        if st == "in_progress" and not t.get("owner"):
            problems.append(f"{tid} in_progress 但无 owner")
        if st == "completed" and not (t.get("result") or "").strip():
            problems.append(f"{tid} completed 但 result 为空")
        steps = t.get("steps")
        if not isinstance(steps, list):
            problems.append(f"{tid} steps 不是数组")
        else:
            if len(steps) > 20:
                problems.append(f"{tid} steps 项数超限：{len(steps)}（上限 20）")
            total_length = 0
            for index, step in enumerate(steps, 1):
                if not isinstance(step, dict):
                    problems.append(f"{tid} steps 第 {index} 项不是对象")
                    continue
                text = step.get("text")
                status = step.get("status")
                if not isinstance(text, str) or not text.strip():
                    problems.append(f"{tid} steps 第 {index} 项 text 为空或非字符串")
                else:
                    total_length += len(text)
                    if len(text) > 200:
                        problems.append(f"{tid} steps 第 {index} 项 text 超限：{len(text)}（上限 200）")
                if status not in ("pending", "done"):
                    problems.append(f"{tid} steps 第 {index} 项 status 非法：{status!r}")
            if total_length > 4000:
                problems.append(f"{tid} steps 总文本长度超限：{total_length}（上限 4000）")
    print(f"board: revision={data['revision']} tasks={len(data['tasks'])}")
    if problems:
        print(f"发现 {len(problems)} 个问题：")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print("体检通过：无问题")


# ---------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="board.sh", description="dual-board 看板操作工具（唯一合法写板通道）· v1.2")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_cas(sp):
        sp.add_argument("--expect", type=int, default=None, help="CAS 期望 revision（不匹配则退出码 3）")

    sp = sub.add_parser("new", help="新建任务")
    sp.add_argument("id"); sp.add_argument("--subject", required=True)
    sp.add_argument("--task", required=True); sp.add_argument("--context", default="")
    sp.add_argument("--scope", default=""); sp.add_argument("--blocked", default="")
    sp.add_argument("--allow-overlap", action="store_true", help="跳过写域重叠检查（告警）")
    sp.add_argument("--acceptance", default=""); sp.add_argument("--session", default=None)
    sp.add_argument("--engine", choices=["dsh", "codex", "pi", "claude"], default=None)
    add_cas(sp); sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("claim", help="认领（设 owner + in_progress）")
    sp.add_argument("id"); sp.add_argument("--owner", required=True)
    sp.add_argument("--lease-seconds", type=int, default=300)
    add_cas(sp); sp.set_defaults(func=cmd_claim)

    sp = sub.add_parser("touch", help="凭活动证据续租")
    sp.add_argument("id"); sp.add_argument("--owner", required=True)
    sp.add_argument("--claimed-at", required=True)
    add_cas(sp); sp.set_defaults(func=cmd_touch)

    sp = sub.add_parser("reclaim", help="独立回收过期租约，不增加 attempts")
    sp.add_argument("id"); sp.add_argument("--owner", required=True)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--lease-seconds", type=int, default=None)
    add_cas(sp); sp.set_defaults(func=cmd_reclaim)

    sp = sub.add_parser("complete", help="完成（目的达成 → 出板；v1.3）")
    sp.add_argument("id"); sp.add_argument("--owner")
    sp.add_argument("--result", required=True); sp.add_argument("--force", action="store_true")
    sp.add_argument("--reviewed-by", default=None,
                    help="确认方：human|auto（human=用户确认，须在 --result 带授权原话；auto=低风险自签）")
    sp.add_argument("--keep", action="store_true", help="保留在板（默认完成即出板）")
    add_cas(sp); sp.set_defaults(func=cmd_complete)

    sp = sub.add_parser("reset", help="回到自然最初：清空 tasks（revision 单调不归零）")
    sp.add_argument("--force", action="store_true", help="有未终结任务时也强制清")
    add_cas(sp); sp.set_defaults(func=cmd_reset)

    sp = sub.add_parser("channel-trim", help="channel 窗口化（只留最近 N 条）")
    sp.add_argument("--keep", type=int, default=10)
    sp.add_argument("--drop-task", default=None, help="同时清掉含该任务 id 的过程行")
    sp.set_defaults(func=cmd_channel_trim)

    sp = sub.add_parser("block", help="置 blocked（卡点）")
    sp.add_argument("id"); sp.add_argument("--reason", required=True); add_cas(sp)
    sp.set_defaults(func=cmd_block)

    sp = sub.add_parser("abandon", help="置 abandoned（放弃，终态）")
    sp.add_argument("id"); sp.add_argument("--reason", required=True); add_cas(sp)
    sp.set_defaults(func=cmd_abandon)

    sp = sub.add_parser("set", help="更新字段 key=value")
    sp.add_argument("id"); sp.add_argument("pairs", nargs="+"); add_cas(sp)
    sp.set_defaults(func=cmd_set)
    sp = sub.add_parser("roles", help="角色管理：show / set <role> --engine <dsh|codex|pi|claude> [--inbox <file>]")
    sp.add_argument("action", choices=["show", "set"])
    sp.add_argument("role", nargs="?", default=None)
    sp.add_argument("--engine", default=None)
    sp.add_argument("--inbox", default=None)
    sp.set_defaults(func=cmd_roles)

    sp = sub.add_parser("failure", help="记录或清除派单失败原因")
    sp.add_argument("id")
    group = sp.add_mutually_exclusive_group(required=True)
    group.add_argument("--reason")
    group.add_argument("--clear", action="store_true")
    add_cas(sp); sp.set_defaults(func=cmd_failure)

    sp = sub.add_parser("show", aliases=["ls"], help="查看看板/单任务")
    sp.add_argument("id", nargs="?"); sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_show)

    sp = sub.add_parser("inbox-append", help="向收件箱追加消息")
    sp.add_argument("who")
    sp.add_argument("--sender", required=True)   # 角色合法性在 cmd_inbox_append 内动态校验
    sp.add_argument("--text", default=None, help="缺省读 stdin")
    sp.set_defaults(func=cmd_inbox_append)

    sp = sub.add_parser("inbox-unread", help="打印未读段（供 dispatch.sh 注入）")
    sp.add_argument("who"); sp.set_defaults(func=cmd_inbox_unread)

    sp = sub.add_parser("inbox-read", help="给未读段标注 [已读]")
    sp.add_argument("who"); sp.add_argument("--match", default=None)
    sp.set_defaults(func=cmd_inbox_read)

    sp = sub.add_parser("inbox-archive", help="已读段及过期未读段转档 archive/inbox-<who>-YYYY-MM.jsonl")
    sp.add_argument("who"); sp.add_argument("--month", default=None)
    sp.add_argument("--expire-unread-before", default=None, help="ISO 时间；早于该时间的未读段标 expired-unread 后归档")
    sp.set_defaults(func=cmd_inbox_archive)

    sp = sub.add_parser("archive", help="终结任务转档 archive/tasks-YYYY-MM.jsonl")
    sp.add_argument("--before", required=False, help="ISO 时间；只归档该时间之前终结的")
    sp.add_argument("--month", default=None)
    add_cas(sp); sp.set_defaults(func=cmd_archive)

    sp = sub.add_parser("scope-check", help="按派单基线校验 write_scopes 越界（越界退出码 7）")
    sp.add_argument("id"); sp.add_argument("--workdir", default=None)
    sp.set_defaults(func=cmd_scope_check)

    sp = sub.add_parser("ready", help="只读：列出前置已完成、现在可开工的 pending 任务")
    sp.add_argument("--json", action="store_true", help="以 JSON 打印")
    sp.set_defaults(func=cmd_ready)

    sp = sub.add_parser("doctor", help="看板体检")
    sp.set_defaults(func=cmd_doctor)
    return p


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
