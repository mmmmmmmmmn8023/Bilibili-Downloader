# -*- coding: utf-8 -*-
"""dynbuf.py - 动态分页缓冲。

按 UID 缓存已拉取的动态，避免翻页重复请求 & 一次性狂拉触发风控。

从 server.py 搬出的 10 个函数（253 行）与 5 个模块状态/常量：

  _DYN_STATE / _dyn_lock / _DYN_TTL / _DYN_MAX_UIDS
  JOINT_SUBMISSION_KEYWORDS

这些状态只在本文档的函数内使用（已核实无外部引用），所以完全自包含：
不依赖 server.py，也不依赖 bind 注入。server.py 用 re-import 把公开名字
（_ensure_dyn_buffer 等）重新导出，供 web/bili_api.py、web/auto.py 的
bind(globals()) 继续取到同一对象。

依赖：time、threading。
"""

from __future__ import annotations

import threading
import time

# ThreadingHTTPServer 每个请求新建 Handler 实例，分页状态必须放在模块级全局，
# 不能放在实例属性里。
_DYN_STATE = {}     # uid -> {"items":[parsed...], "offset":"", "has_more":bool, "cached_at":float}
_dyn_lock = threading.Lock()
_DYN_FETCH_LOCKS = {}  # uid -> Lock：同一 UID 的补缓冲请求串行（防并发重复拉同一 offset）
_DYN_TTL = 300      # 缓冲 TTL（秒）：5 分钟，超时自动失效重新拉取
_DYN_MAX_UIDS = 64  # 缓冲最多保留多少个 UID 的动态；超出按最久未用淘汰（防内存无限增长）

# 联合投稿分类的抓取关键词（标题/正文含其一即归为联合投稿）
JOINT_SUBMISSION_KEYWORDS = ("合作视频", "联合投稿")


def _evict_dyn_state_locked():
    """淘汰最久未用的 UID 缓冲（调用方必须已持 _dyn_lock）。

    以前只有「再次访问该 uid」时才会 pop 过期项 —— 多用户部署下
    每个被访问过的 uid 都留一份缓冲，内存随历史访问量线性增长且永不释放。
    """
    if len(_DYN_STATE) <= _DYN_MAX_UIDS:
        return
    # 先按 TTL 清过期项，仍超限再按 cached_at 从旧到新踢掉多余的
    now = time.time()
    for k in [k for k, v in _DYN_STATE.items() if v.get("cached_at") and now - v["cached_at"] > _DYN_TTL]:
        _DYN_STATE.pop(k, None)
    if len(_DYN_STATE) > _DYN_MAX_UIDS:
        overflow = len(_DYN_STATE) - _DYN_MAX_UIDS
        for k, _ in sorted(_DYN_STATE.items(), key=lambda kv: kv[1].get("cached_at", 0))[:overflow]:
            _DYN_STATE.pop(k, None)
    if len(_DYN_FETCH_LOCKS) > _DYN_MAX_UIDS:
        for k in [k for k in _DYN_FETCH_LOCKS if k not in _DYN_STATE]:
            _DYN_FETCH_LOCKS.pop(k, None)
def _reset_dyn_state(uid):
    """新搜索时清空该 UID 的动态缓冲，拿到最新数据"""
    with _dyn_lock:
        _DYN_STATE.pop(uid, None)
def _drop_expired_dyn_state(uid):
    """TTL 过期就丢弃该 UID 的缓冲（必须在补缓冲之前调用）。

    以前只在 _dyn_buffer_snapshot 里做过期判定，而 _api_dynamics 是
    「先 _ensure_dyn_buffer、再 snapshot」：
      ensure 看到旧缓冲还够（cached_at 里没到期判据）就直接 return，
      snapshot 随即发现过期、pop 掉并返回空 →
      结果页返回 0 条 + has_more=False，前端显示「没有更多动态了」，
      而这次翻页真正发的那个 B 站请求结果被整个丢弃。
    把过期判定前移，让 ensure 从空缓冲重新开始拉。
    """
    with _dyn_lock:
        st = _DYN_STATE.get(uid)
        if not st:
            return
        cached_at = st.get("cached_at", 0)
        if cached_at and time.time() - cached_at > _DYN_TTL:
            _DYN_STATE.pop(uid, None)
def _ensure_dyn_buffer(uid, api, target_count, max_batches=1):
    """确保缓冲里至少有 target_count 条动态（同一 UID 串行执行）。

    以前网络 IO 在锁外，同一 UID 的两个并发请求可能拿同一 offset 各拉一批（页面去重后
    数据正确，但多打了 B 站接口，增加 -412 风险）；现在按 UID 加锁串行，后到的请求
    进入后重新检查缓冲，若目标条数已满足直接返回。不同 UID 仍互不阻塞。
    """
    with _dyn_lock:
        fk = _DYN_FETCH_LOCKS.get(uid)
        if fk is None:
            fk = threading.Lock()
            _DYN_FETCH_LOCKS[uid] = fk
    with fk:
        return _ensure_dyn_buffer_locked(uid, api, target_count, max_batches)


def _ensure_dyn_buffer_locked(uid, api, target_count, max_batches=1):
    """确保缓冲里至少有 target_count 条动态；不够就按游标继续翻页拉取。
    网络 IO 在锁外进行，每批之间 sleep 0.3s 限流，避免连续请求触发 B站 -412/-799。
    按 id 去重，防止游标分页批间重叠导致重复。

    max_batches: 本次调用最多补几批（防止单个 HTTP 请求内连环打 B 站）。
    批量补拉后必须续期 cached_at，否则 TTL 从「首次创建」起算，
    活跃用户翻到第 N 页时缓冲照样整体过期，又撞上前面那种空页。
    返回本次实际补了几批，供调用方判断是否还要继续。
    """
    fetched = 0
    while fetched < max_batches:
        with _dyn_lock:
            st = _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})
            if len(st["items"]) >= target_count or not st["has_more"]:
                return fetched
            offset = st["offset"]
        # —— 在锁外做网络请求，避免持锁阻塞其他请求 ——
        try:
            batch, next_offset, has_more = api.fetch_dynamics_batch(uid, offset)
        except Exception:
            # 网络异常不置 has_more=False（下次调用仍可重试），仅回退本次翻页。
            # 但如果这是本轮的第一批、缓冲还是空的，就把异常抛出去：否则前端拿到
            # 0 条 + has_more=True 的空页，看起来像「这个 UP 没动态」，比报错更难排查。
            if fetched == 0:
                with _dyn_lock:
                    empty = not _DYN_STATE.get(uid, {}).get("items")
                if empty:
                    raise
            return fetched
        with _dyn_lock:
            st = _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})
            # 去重键：动态 id 唯一；同 bvid 仅对同类标签去重（投稿视频/动态视频），
            # 不互相过滤转发（type_label="转发"）与投稿视频（type_label="视频"）。
            existing = {d.get("id") for d in st["items"]}
            existing_bvid_labels = {}
            for d in st["items"]:
                if d.get("type") == "video" and d.get("bvid"):
                    lbl = d.get("type_label", "")
                    existing_bvid_labels.setdefault(d["bvid"], set()).add(lbl)
            for p in batch:
                pid = p.get("id")
                if not pid:
                    continue
                if pid in existing:
                    continue
                pbv = p.get("bvid") if (p.get("type") == "video" and p.get("bvid")) else None
                if pbv and pbv in existing_bvid_labels:
                    plbl = p.get("type_label", "")
                    if plbl in existing_bvid_labels[pbv]:
                        continue
                st["items"].append(p)
                existing.add(pid)
                if pbv:
                    existing_bvid_labels.setdefault(pbv, set()).add(p.get("type_label", ""))
            if not has_more or not next_offset:
                st["has_more"] = False
            else:
                st["offset"] = next_offset
            st["cached_at"] = time.time()  # 每次补批次续期，避免活跃用户被 TTL 误伤
            _evict_dyn_state_locked()
        fetched += 1
        if not batch:
            # 空批次（B 站返回空列表或全被去重）→ 视为到底，停止继续翻
            with _dyn_lock:
                _DYN_STATE.setdefault(uid, {"items": [], "offset": "", "has_more": True, "cached_at": time.time()})["has_more"] = False
            return fetched
        # 限流：只有「确实还要继续拉下一批」时才 sleep。
        # 原先无条件 sleep(0.3)：max_batches=1 的常规翻页会在返回前白等 300ms，
        # 而这段时间是**卡在 HTTP 请求线程里**的 —— 混合负载时（下载/上传在跑）
        # 用户点「下一页」体感明显变慢。现在是最后一批就直接返回。
        if fetched < max_batches:
            time.sleep(0.3)
    return fetched
def _dyn_buffer_snapshot(uid):
    """读取缓冲快照：已解析列表、是否还有更多、累计条数、图文(type==image)条数。
    如果缓冲已超过 TTL，视为失效并清空，让调用方重新拉取。

    返回的 items 是浅拷贝：调用方会往元素上写 downloaded 等按用户不同的字段，
    直接返回 st["items"] 会让这些字段留在共享缓冲里，导致 A 用户的已下载标记被 B 用户看到。
    """
    with _dyn_lock:
        st = _DYN_STATE.get(uid, {"items": [], "offset": "", "has_more": False})
        cached_at = st.get("cached_at", 0)
        if cached_at and time.time() - cached_at > _DYN_TTL:
            _DYN_STATE.pop(uid, None)
            st = {"items": [], "offset": "", "has_more": False}
        # 元素也要拷贝：只复制列表的话，元素仍是共享引用，
        # 调用方写 d["downloaded"] 依然会留在缓冲里被别的用户看到。
        items = [dict(d) for d in st["items"]]
        return (
            items,
            st["has_more"],
            len(items),
            sum(1 for d in items if d.get("type") == "image"),
        )
def _dyn_type_label(d):
    """计算动态的类型标签（与前端 dy-type 徽章、筛选标签一致）：
    充电专属 > 联合投稿 > 动态视频/投稿视频 > 图文/文字/转发等默认标签。
    联合投稿是基于内容关键词的「互斥」分类，优先级与前端 getDynTypeLabel 对齐，
    保证计数互斥、徽章与筛选分类一致（不再既计入真实类型又计入联合投稿）。"""
    if d.get("charge_only"):
        return "充电专属"
    if _is_joint_submission(d):
        return "联合投稿"
    if d.get("type_label") == "视频" and d.get("dyn_video_type"):
        return d["dyn_video_type"]
    return d.get("type_label") or "其他"
def _is_joint_submission(d):
    """联合投稿分类：动态标题或正文含关键词「合作视频」或「联合投稿」。
    与类型标签（投稿视频/动态视频/图文…）正交——联合投稿可以是其中任意一种类型。"""
    blob = f"{d.get('title') or ''}\n{d.get('text') or ''}"
    return any(kw in blob for kw in JOINT_SUBMISSION_KEYWORDS)
def _auto_content_label(d):
    """自动化下载「类型过滤」用的内容标签（与前端 DYN_CATEGORIES 对齐）。

    它是唯一权威的映射：手动检查 / 定时检查（_auto_download_up）与监控胶囊的
    「未下载数量」（_api_auto_status）必须用同一份，否则会出现「日志说无新内容、
    胶囊却还显示 N」的错位。

    优先级：充电专属 > 联合投稿 > （视频类细分投稿/动态/转发）> 专栏 > 图文 > 文字 > 转发 > 未知。
    """
    dtype = d.get("type", "")
    if d.get("charge_only"):
        return "充电专属"
    if _is_joint_submission(d):
        return "联合投稿"
    if dtype == "video":
        # 视频动态 d["type"] 一律是 "video"，真实分类在 dyn_video_type 里。
        # 转发视频会被 _parse_forward_body 改写成 type="video" + type_label="转发"，
        # 必须还原，否则转发视频被误判成投稿/动态视频。
        if d.get("type_label") == "转发":
            return "转发"
        return d.get("dyn_video_type") or "动态视频"
    if dtype == "article":
        return "专栏"
    if dtype == "image":
        return "图文"
    if dtype == "text":
        return "文字"
    if dtype == "forward":
        return "转发"
    return "未知"
def _dyn_type_counts(items):
    """统计整个缓冲里各类型标签的数量（TAB 级筛选栏的计数来源）"""
    counts = {}
    for d in items:
        label = _dyn_type_label(d)
        counts[label] = counts.get(label, 0) + 1
    # 说明：_dyn_type_label 已按「充电专属 > 联合投稿 > 视频细分 > 默认标签」做互斥归类，
    # 联合投稿条目只会落在「联合投稿」桶里，不会同时计入投稿视频/动态视频。
    return counts
def _fallback_videos_from_dynamics(uid, api, page, per_page=12):
    """视频列表接口(arc/search)受限时的降级数据源：从动态缓冲提取视频类动态。
    动态缓冲按需翻页拉取（_ensure_dyn_buffer 自带限流），过滤 type=="video"
    且 type_label=="视频" 的条目（投稿视频/动态视频，不含转发），转成视频卡
    结构返回。返回 (videos, total, has_more)。
    """
    _ensure_dyn_buffer(uid, api, max(page * per_page, 12), max_batches=3)
    items, has_more, loaded, _ = _dyn_buffer_snapshot(uid)
    dyn_videos = [
        d for d in items
        if d.get("type") == "video" and d.get("type_label") == "视频"
    ]
    total = len(dyn_videos)
    start = (page - 1) * per_page
    page_items = dyn_videos[start:start + per_page]
    videos = []
    for d in page_items:
        videos.append({
            "bvid": d.get("bvid", ""),
            "title": d.get("title", ""),
            "cover": d.get("cover", ""),
            "duration": d.get("duration", ""),
            "created": d.get("timestamp", 0),
            "description": "",
            "charge_only": d.get("charge_only", False),
            "dyid": d.get("id", ""),  # 动态id，供已下载判断（动态历史按 data-dyid）
            "fallback": True,
        })
    return videos, total, has_more
