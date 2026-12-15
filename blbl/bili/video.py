# -*- coding: utf-8 -*-
"""video.py - BilibiliAPI 的「视频元信息 / 分P / 批量查询（带分P缓存）」mixin（B.3）。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import re
import time


# 分P信息缓存：{bvid: (timestamp, data)}，减少重复请求与被风控风险
_PAGES_CACHE = {}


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

        与 get_video_pages_batch 同样的容错策略：单个失败不影响其余，
        失败项不进入结果（前端据 missing 列表提示哪几个没取到）。
        返回 (infos, missing)：
          infos   = [{bvid,title,cover,duration,created,owner_name,owner_mid,charge_only,pages_count}]
          missing = [失败的 bvid ...]  保持输入顺序，便于前端逐条提示
        """
        infos, missing = [], []
        seen = set()
        for bvid in (bvids or []):
            bvid = str(bvid or "").strip()
            if not bvid or bvid in seen:
                continue
            seen.add(bvid)
            if len(infos) >= max_items:
                break
            try:
                d = self.get_video_info(bvid)
            except Exception:
                missing.append(bvid)
                continue
            owner = d.get("owner") or {}
            pages = d.get("pages") or []
            # duration：view 接口给总时长（秒）；多P视频这里仍是整条视频的总时长
            infos.append({
                "bvid": bvid,
                "title": d.get("title", bvid),
                "cover": d.get("pic", ""),
                "duration": d.get("duration", 0),
                "created": d.get("pubdate", 0),
                "owner_name": owner.get("name", ""),
                "owner_mid": str(owner.get("mid", "") or ""),
                "pages_count": len(pages) or 1,
                # view 接口不带充电专属标记，这里只做基础展示；下载时后端会再判
                "charge_only": False,
            })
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
        前端据此决定是否显示「分P」按钮——只有 count>1 才显示。
        带 60s 内存缓存（_PAGES_CACHE），减少重复请求与被风控的风险。
        """
        result = {}
        now = time.time()
        # 容量上限 + 淘汰：超限时按写入时间丢弃最旧的项，避免缓存无限增长
        if len(_PAGES_CACHE) > 256:
            for _k in sorted(_PAGES_CACHE, key=lambda k: _PAGES_CACHE[k][0])[:len(_PAGES_CACHE) - 256]:
                _PAGES_CACHE.pop(_k, None)
        to_fetch = []
        for bvid in (bvids or []):
            bvid = (bvid or "").strip()
            if not bvid:
                continue
            cached = _PAGES_CACHE.get(bvid)
            if cached and (now - cached[0]) < 60:
                result[bvid] = cached[1]
            else:
                to_fetch.append(bvid)
        for bvid in to_fetch:
            try:
                data = self.get_video_pages(bvid)
                result[bvid] = data
                _PAGES_CACHE[bvid] = (now, data)
            except Exception:
                # 单个失败不影响整体；前端查不到该 bvid 信息时按"单P"处理（不显示按钮）
                continue
        return result

__all__ = ['VideoMixin']
