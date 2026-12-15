# -*- coding: utf-8 -*-
"""favorite.py - BilibiliAPI 的「稍后再看 / 收藏夹 / 收藏列表」mixin（B.3）。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

class FavoriteMixin:
    """稍后再看 / 收藏夹 / 收藏列表。"""

    def get_watch_later(self, page_size=40):
        """获取登录用户的『稍后再看』列表（需登录）。
        返回标准化视频列表：[{aid,bvid,title,cover,duration,owner_name,owner_mid,pubdate,view,progress}]
        """
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/v2/history/toview",
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"获取稍后再看失败: {e}")
        if data.get("code") != 0:
            raise Exception(self._friendly_error(data, "获取稍后再看"))
        items = (data.get("data") or {}).get("list", []) or []
        result = []
        for it in items[:page_size]:
            if not isinstance(it, dict):
                continue
            owner = it.get("owner") or {}
            result.append({
                "aid": it.get("aid"),
                "bvid": it.get("bvid", ""),
                "title": it.get("title", ""),
                "cover": it.get("pic", ""),
                "duration": it.get("duration", 0),
                "owner_name": owner.get("name", ""),
                "owner_mid": owner.get("mid", ""),
                "pubdate": it.get("pubdate", 0),
                "view": (it.get("stat") or {}).get("view", 0),
                "progress": it.get("progress", 0),
            })
        return result

    def get_favorites(self):
        """获取登录用户创建的收藏夹列表，每个收藏夹附带其全部资源（需登录）。
        逐个收藏夹翻页拉取（B站 fav/resource/list 的 ps 上限为 20），直到拉完全部或达安全上限。
        返回 [{id,title,media_count,cover,items:[...]}]，items 结构与稍后再看一致（含 bvid/title/cover/duration 等）。
        """
        self_info = self.get_self_info()
        up_mid = self_info.get("uid")
        if not up_mid:
            raise Exception("未获取到登录用户UID，请确认 SESSDATA 有效")
        # 1) 列出该用户创建的收藏夹
        try:
            fparams = self._sign_wbi({"up_mid": up_mid, "type": 0})
            fdata = self._api_get(
                "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
                params=fparams,
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"获取收藏夹列表失败: {e}")
        if fdata.get("code") != 0:
            raise Exception(self._friendly_error(fdata, "获取收藏夹列表"))
        folders = (fdata.get("data") or {}).get("list", []) or []
        result = []
        for f in folders:
            fid = f.get("id")
            folder_items = []
            # 2) 逐个收藏夹翻页拉取全部资源
            #    B站 fav/resource/list 的 ps 上限为 20，故以 ps=20 分页，pn 递增直到拉完或达安全上限。
            media_count = f.get("media_count", 0)
            pn = 1
            while True:
                try:
                    rparams = self._sign_wbi({
                        "media_id": fid,
                        "pn": pn,
                        "ps": 20,
                        "platform": "web",
                    })
                    rdata = self._api_get(
                        "https://api.bilibili.com/x/v3/fav/resource/list",
                        params=rparams,
                        extra_headers={"Referer": f"https://space.bilibili.com/{up_mid}/favlist"},
                    )
                    if rdata.get("code") != 0:
                        break
                    medias = (rdata.get("data") or {}).get("medias", []) or []
                    if not medias:
                        break
                    for m in medias:
                        if not isinstance(m, dict):
                            continue
                        upper = m.get("upper") or {}
                        folder_items.append({
                            "aid": m.get("id"),
                            "bvid": m.get("bvid", ""),
                            "title": m.get("title", ""),
                            "cover": m.get("cover", ""),
                            "duration": m.get("duration", 0),
                            "owner_name": upper.get("name", ""),
                            "owner_mid": upper.get("mid", ""),
                            "pubtime": m.get("pubtime", 0),
                            "collect": (m.get("cnt_info") or {}).get("collect", 0),
                        })
                    # 拉完条件：已达声明的 media_count，或本页不足 20 条（说明已到末页）
                    if (media_count and len(folder_items) >= media_count) or len(medias) < 20:
                        break
                    pn += 1
                    if pn > 50:  # 安全上限，避免极端情况下死循环
                        break
                except Exception:
                    break  # 单个收藏夹某页失败不阻断其余
            result.append({
                "id": fid,
                "title": f.get("title", ""),
                "media_count": f.get("media_count", 0),
                "cover": f.get("cover", ""),
                "items": folder_items,
            })
        return result

__all__ = ['FavoriteMixin']
