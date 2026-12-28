# -*- coding: utf-8 -*-
"""video.py - BilibiliAPI 的「视频元信息 / 分P / 批量查询（带分P缓存）」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .client import bili_batch_workers


# 分P信息缓存：{bvid: (timestamp, data)}，减少重复请求与被风控风险
_PAGES_CACHE = {}
_PAGES_CACHE_LOCK = threading.Lock()


class VideoMixin:
    """视频元信息 / 分P / 批量查询（带分P缓存）。"""

    def get_video_info(self, bvid):
        """获取视频信息（cid 是下载必需的参数）"""
        data = self._api_get(
            "https://api.bilibili.com/x/web-interface/view", params={"bvid": bvid}
        )
        if data["code"] != 0:
            raise Exception(self._friendly_error(data, "获取视频信息"))
        return data["data"]

    def get_video_pages(self, bvid):
        """获取视频的分P列表（供前端展示集数、逐集下载）。
        返回 {bvid, title, count, pages:[{page,cid,part,duration}]}"""
        info = self.get_video_info(bvid)
        pages = info.get("pages") or []
        result = []
        for p in pages:
            result.append({
                "page": p.get("page", 0),
                "cid": p.get("cid"),
                "part": p.get("part", "") or "",
                "duration": int(p.get("duration", 0) or 0),
            })
        return {"bvid": bvid, "title": info.get("title", bvid), "count": len(result), "pages": result}

    def get_video_infos_batch(self, bvids, max_items=100):
        """批量按 BV 号取视频基本信息，供「输入 BV 号直接出视频卡」使用。

        单个失败不影响其余，失败项进 missing；最多取 max_items 个。
        用最多 3 个线程并发查询（每个线程独立 BilibiliAPI 实例），避免 100 个 BV 串行等待。
        返回 (infos, missing)。
        """
        seen = set()
        unique = []
        for bvid in (bvids or []):
            bvid = str(bvid or "").strip()
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            unique.append(bvid)
            if len(unique) >= max_items:
                break
        if not unique:
            return [], []

        def _fetch(bvid):
            try:
                api = self.__class__(self.sessdata)
                d = api.get_video_info(bvid)
            except Exception:
                return bvid, None
            owner = d.get("owner") or {}
            pages = d.get("pages") or []
            return bvid, {
                "bvid": bvid,
                "title": d.get("title", bvid),
                "cover": d.get("pic", ""),
                "duration": d.get("duration", 0),
                "created": d.get("pubdate", 0),
                "owner_name": owner.get("name", ""),
                "owner_mid": str(owner.get("mid", "") or ""),
                "pages_count": len(pages) or 1,
                "charge_only": False,
            }

        infos, missing = [], []
        workers = min(bili_batch_workers(3), len(unique))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(_fetch, unique))
        for bvid, info in results:
            if info is None:
                missing.append(bvid)
            else:
                infos.append(info)
        return infos, missing

    @staticmethod
    def extract_bvids(text):
        """从一段文本里提取所有 BV 号（去重保序）。

        支持：纯 BV 号、逗号/空格/换行/分号分隔、混杂着分享链接
        （如 https://www.bilibili.com/video/BV1xx411c7mD/?spm=...）。
        BV 号为 "BV" + 10 位 base58 字符（大小写字母与数字，不含 0/O/I/l）。
        """
        raw = str(text or "")
        out, seen = [], set()
        for m in re.finditer(r"BV[1-9A-HJ-NP-Za-km-z]{10}", raw):
            bv = m.group(0)
            if bv not in seen:
                seen.add(bv)
                out.append(bv)
        return out

    def get_video_pages_batch(self, bvids):
        """批量获取多个视频的分P列表（一次 HTTP 往返判断哪些是多P）。

        返回 {bvid: {bvid,title,count,pages}}，单个视频失败不影响其它（不出现在结果里）。
        带 5 分钟内存缓存（_PAGES_CACHE）；未命中项用最多 3 个线程并发查询。
        """
        result = {}
        now = time.time()
        with _PAGES_CACHE_LOCK:
            if len(_PAGES_CACHE) > 256:
                _drop = sorted(_PAGES_CACHE, key=lambda k: _PAGES_CACHE[k][0])[:len(_PAGES_CACHE) - 256]
                for _k in _drop:
                    _PAGES_CACHE.pop(_k, None)
        to_fetch = []
        _seen_bvids = set()
        for bvid in (bvids or []):
            bvid = (bvid or "").strip()
            if not bvid or bvid in _seen_bvids:
                continue
            _seen_bvids.add(bvid)
            with _PAGES_CACHE_LOCK:
                cached = _PAGES_CACHE.get(bvid)
            if cached and (now - cached[0]) < 300:
                result[bvid] = cached[1]
            else:
                to_fetch.append(bvid)
        if to_fetch:
            def _fetch(bvid):
                try:
                    api = self.__class__(self.sessdata)
                    return bvid, api.get_video_pages(bvid)
                except Exception:
                    return bvid, None
            workers = min(bili_batch_workers(3), len(to_fetch))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for bvid, data in ex.map(_fetch, to_fetch):
                    if data is not None:
                        result[bvid] = data
                        with _PAGES_CACHE_LOCK:
                            _PAGES_CACHE[bvid] = (time.time(), data)
        return result

__all__ = ['VideoMixin']
