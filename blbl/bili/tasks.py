# -*- coding: utf-8 -*-
"""tasks.py - 下载任务状态层与取消机制。

从 blbl/bilibili.py 搬出的「任务状态访问层 + 取消机制」：

  状态：download_tasks(dict) / tasks_lock / _cancel_tasks(set)
  常量：TASK_PUBLIC_FIELDS / TASK_ACTIVE_STATUS
  函数：update_task / get_task / snapshot_tasks / snapshot_tasks_incremental /
        cleanup_finished_tasks / cancel_task / is_cancelled / clear_cancel
  异常：DownloadCancelled

为什么整块搬（包括状态对象本身）：
  download_tasks 和 tasks_lock 是「按对象同一性共享」的模块级可变对象
  （server.py、web/download.py 都直接持有它们）。只要它们仍定义在本模块，
  bilibili.py / server.py / mixin 的 re-import 拿到的都是同一个 dict 与锁，
  不会出现「两份状态」。这一点在收拢模块级全局状态时验证过。

依赖自足：本模块只用 threading / time，不依赖 bilibili.py 的其它部分。
bilibili.py 保留 re-import，外部所有引用路径不变。
"""

from __future__ import annotations

import threading
import time


# 所有下载任务的状态存在这里，前端可以轮询查询进度
download_tasks = {}
# 保护 download_tasks 的读写锁：下载线程池/Web 线程/自动下载线程/重试定时器
# 都会访问该字典，复合操作（遍历+pop、判阈值+清理、快照）必须持锁，避免
# "dictionary changed size during iteration" 与并发写覆盖。
tasks_lock = threading.RLock()  # 可重入：条件更新在同锁内调用 update_task

# 任务版本号：进程内全局单调递增。以前每个任务从自身 _v+1 开始，
# 进程重启后 _v 又从 1 重新计数，而客户端保留着重启前的高版本号，
# 增量轮询只回「版本号更大」的任务 → 恢复出来的同 task_id 任务更新会被跳过。
# 用时间戳做基数，新进程的版本号一开始就大于旧进程里的任何版本号。
_VERSION_SEQ = int(time.time() * 1000)


def update_task(task_id, status, progress, message, quality=None,
                title=None, upname=None, task_type=None, params=None,
                error_code=None, error_detail=None, file_path=None,
                task_label=None, target=None):
    """更新下载任务状态，前端通过轮询 /api/status 来获取这些信息。
    所有扩展字段（quality/title/upname/task_type/params/error_code/error_detail/file_path）为
    None 时保留原有值（保留式更新），让下载全过程不丢失元信息。"""
    if task_id:
        global _VERSION_SEQ
        with tasks_lock:
            t = download_tasks.get(task_id, {})
            t["status"] = status
            t["progress"] = progress
            t["message"] = message
            _now = time.time()
            t["time"] = _now
            # created_at 只在首次创建时写入，之后一律不覆盖。
            # 前端排序必须用它（而不是 time）：time 每次进度更新都会变，
            # 拿它排序会让同组任务的位置每轮轮询都跳动，视觉上就是「列表闪烁」。
            if "created_at" not in t:
                t["created_at"] = _now
            # _v：单调递增的版本号，供 /api/status 增量下发使用。
            # 客户端记住上次拿到的 _v，下次只要 _v 更大的任务 —— 150 个任务里
            # 通常只有 1~2 个在变，能省掉 98% 的 JSON 序列化与传输。
            _VERSION_SEQ += 1
            t["_v"] = _VERSION_SEQ
            if quality is not None:
                t["quality"] = quality
            if error_code is not None:
                t["error_code"] = error_code
            if error_detail is not None:
                t["error_detail"] = error_detail
            if title is not None:
                t["title"] = title
            if upname is not None:
                t["upname"] = upname
            if task_type is not None:
                t["type"] = task_type
            if task_label is not None:
                t["task_label"] = task_label
            if target is not None:
                t["target"] = target
            if params is not None:
                t["params"] = params
            if file_path is not None:
                t["file_path"] = file_path
            download_tasks[task_id] = t



# 允许下发给前端的任务字段（params 故意不在列：里面有 SESSDATA 和整包动态数据）
TASK_PUBLIC_FIELDS = (
    "status", "progress", "message", "time", "title", "upname", "type", "task_label",
    "quality", "error_code", "error_detail", "file_path", "retry", "created_at", "_v", "target",
)

# 未结束的任务状态（用于并发去重 / 面板判定）
TASK_ACTIVE_STATUS = ("queued", "downloading", "merging", "cancelling", "retrying")


def update_task_if(task_id, allowed_statuses, status, progress, message, **kwargs):
    """仅当任务当前状态在 allowed_statuses 内时才更新；返回是否更新成功。

    取消、自动重试定时器等状态迁移必须在同一把 tasks_lock 内做“检查 + 更新”，
    否则可能把 done 覆盖回 cancelling，或复活用户已取消的任务。
    """
    if not task_id:
        return False
    with tasks_lock:
        t = download_tasks.get(task_id)
        if not t or t.get("status") not in allowed_statuses:
            return False
        update_task(task_id, status, progress, message, **kwargs)
        return True


def get_task(task_id):
    """取一条任务的浅拷贝。"""
    with tasks_lock:
        t = download_tasks.get(task_id)
        if not t:
            return None
        return dict(t)



def snapshot_tasks(public=True):
    """返回全部任务快照。

    public=True（默认）：只保留 TASK_PUBLIC_FIELDS，剔除 params（含 cookie）等敏感数据，
    供 /api/status 直接下发；public=False：内部使用，返回完整深拷贝。
    """
    with tasks_lock:
        items = [(tid, dict(t)) for tid, t in download_tasks.items()]
    if not public:
        return {tid: t for tid, t in items}
    out = {}
    for tid, t in items:
        view = {k: t[k] for k in TASK_PUBLIC_FIELDS if k in t}
        view.setdefault("status", "")
        view.setdefault("progress", 0)
        out[tid] = view
    return out



def snapshot_tasks_incremental(since_versions):
    """增量任务快照：只返回版本号比客户端已知值更大的任务。

    since_versions: {task_id: 客户端已知的 _v}
    返回 (changed, removed, next_versions)：
      changed       仅包含有变化的公开字段
      removed       客户端有、服务端已没有的 task_id 列表
      next_versions 全量 {task_id: _v}，客户端直接整体替换本地版本表

    目的：150 个任务、3 秒一轮时，全量下发是 61KB/轮 ≈ 73MB/小时。
    实际通常只有 1~2 个任务在变，增量后每轮只有几百字节。
    """
    try:
        since_versions = since_versions or {}
    except Exception:
        since_versions = {}
    with tasks_lock:
        now_ids = {}
        changed = {}
        for tid, t in download_tasks.items():
            v = int(t.get("_v") or 0)
            now_ids[tid] = v
            prev = since_versions.get(tid)
            try:
                prev_v = int(prev) if prev is not None else -1
            except (TypeError, ValueError):
                prev_v = -1
            if prev_v < 0 or v > prev_v:
                view = {k: t[k] for k in TASK_PUBLIC_FIELDS if k in t}
                view.setdefault("status", "")
                view.setdefault("progress", 0)
                view["_v"] = v
                changed[tid] = view
    removed = [tid for tid in since_versions.keys() if tid not in now_ids]
    return changed, removed, now_ids



def cleanup_finished_tasks(max_total=150, keep=50):
    """任务数超过 max_total 时，删掉最旧的已结束任务，只保留最近 keep 条。

    只清理 done/error/cancelled，绝不动未结束的任务（原实现同样如此）。
    顺手清掉这些任务在 _cancel_tasks 里的残留标记：任务都被删了，
    取消标记再留着就是纯泄漏（该集合只增不减，长期运行会缓慢堆积）。
    """
    with tasks_lock:
        if len(download_tasks) <= max_total:
            return 0
        finished = [(tid, t) for tid, t in download_tasks.items()
                    if t.get("status") in ("done", "error", "cancelled")]
        finished.sort(key=lambda kv: kv[1].get("time") or 0)
        removed = 0
        for tid, _ in finished[:max(0, len(finished) - keep)]:
            download_tasks.pop(tid, None)
            _cancel_tasks.discard(tid)   # 同步清理取消标记，防集合泄漏
            removed += 1
        return removed



# ========================================================
# 下载取消机制
#   服务端 /api/download/cancel 往 _cancel_tasks 标记；
#   下载循环定期检查，一旦命中即抛 DownloadCancelled 中断。
# ========================================================
_cancel_tasks = set()


class DownloadCancelled(Exception):
    """下载被用户取消时抛出，由 server.run 捕获后标记为 cancelled。"""
    pass



def cancel_task(task_id):
    if task_id:
        with tasks_lock:
            _cancel_tasks.add(task_id)


def is_cancelled(task_id):
    if not task_id:
        return False
    with tasks_lock:
        return task_id in _cancel_tasks


def clear_cancel(task_id):
    if task_id:
        with tasks_lock:
            _cancel_tasks.discard(task_id)


__all__ = ["download_tasks", "tasks_lock", "_cancel_tasks",
           "TASK_PUBLIC_FIELDS", "TASK_ACTIVE_STATUS", "DownloadCancelled",
           "update_task", "update_task_if", "get_task", "snapshot_tasks",
           "snapshot_tasks_incremental", "cleanup_finished_tasks",
           "cancel_task", "is_cancelled", "clear_cancel"]
