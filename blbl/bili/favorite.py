# -*- coding: utf-8 -*-
"""favorite.py - BilibiliAPI 的「稍后再看 / 收藏夹 / 收藏列表」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

class FavoriteMixin:
    """稍后再看 / 收藏夹 / 收藏列表。"""

    def get_watch_later(self, page_size=100):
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

    @staticmethod
    def _map_fav_media(m):
        upper = m.get("upper") or {}
        return {
            "aid": m.get("id"),
            "bvid": m.get("bvid", ""),
            "title": m.get("title", ""),
            "cover": m.get("cover", ""),
            "duration": m.get("duration", 0),
            "owner_name": upper.get("name", ""),
            "owner_mid": upper.get("mid", ""),
            "pubtime": m.get("pubtime", 0),
            "collect": (m.get("cnt_info") or {}).get("collect", 0),
        }

    def get_favorites(self):
        """获取登录用户创建的收藏夹列表（只列文件夹，不含条目）。

        条目改由 get_favorite_items() 按收藏夹 + 页码懒加载：原先一次把每个夹
        最多 50 页全串行拉完，收藏夹多时既慢又容易触发 B 站风控。
        返回 [{id,title,media_count,cover}]。
        """
        self_info = self.get_self_info()
        up_mid = self_info.get("uid")
        if not up_mid:
            raise Exception("未获取到登录用户UID，请确认 SESSDATA 有效")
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
        return [{
            "id": f.get("id"),
            "title": f.get("title", ""),
            "media_count": f.get("media_count", 0),
            "cover": f.get("cover", ""),
        } for f in folders if isinstance(f, dict)]

    def get_favorite_items(self, media_id, page=1, page_size=20):
        """按收藏夹分页拉取条目（B站 ps 上限 20）。
        返回 {items, has_more, media_count}；翻页失败/非0码直接抛异常，前端可提示。
        """
        try:
            pn = max(1, int(page or 1))
            ps = max(1, min(20, int(page_size or 20)))
        except (TypeError, ValueError):
            pn, ps = 1, 20
        rparams = self._sign_wbi({
            "media_id": media_id,
            "pn": pn,
            "ps": ps,
            "platform": "web",
        })
        try:
            rdata = self._api_get(
                "https://api.bilibili.com/x/v3/fav/resource/list",
                params=rparams,
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"获取收藏夹内容失败: {e}")
        if rdata.get("code") != 0:
            raise Exception(self._friendly_error(rdata, "获取收藏夹内容"))
        data = rdata.get("data") or {}
        medias = data.get("medias") or []
        items = [self._map_fav_media(m) for m in medias if isinstance(m, dict)]
        if "has_more" in data:
            has_more = bool(data.get("has_more"))
        else:
            has_more = len(medias) >= ps
        info = data.get("info") or {}
        media_count = info.get("media_count")
        return {"items": items, "has_more": has_more,
                "media_count": media_count if media_count is not None else None,
                "page": pn, "page_size": ps}

    def remove_watch_later(self, aid):
        """从『稍后再看』移除一个视频（写操作，需要 bili_jct）。"""
        aid = str(aid or "").strip()
        if not aid.isdigit():
            raise Exception("无效的视频 aid")
        csrf = self._require_csrf()
        try:
            data = self._api_post(
                "https://api.bilibili.com/x/v2/history/toview/del",
                # B站该接口的删除参数名是 aid（不是 resources；传 resources 会返回 -400 请求错误）
                data={"csrf": csrf, "aid": aid},
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"移除稍后再看失败: {e}")
        if data.get("code") != 0:
            raise Exception(self._friendly_error(data, "移除稍后再看"))
        return True

    def remove_favorite(self, media_id, aid):
        """从收藏夹取消收藏一个视频（写操作，需要 bili_jct）。"""
        media_id = str(media_id or "").strip()
        aid = str(aid or "").strip()
        if not media_id.isdigit() or not aid.isdigit():
            raise Exception("无效的收藏夹或视频 aid")
        csrf = self._require_csrf()
        try:
            data = self._api_post(
                # 收藏夹移除走批量删除接口（旧的 fav/resource/del 已 404）
                "https://api.bilibili.com/x/v3/fav/resource/batch-del",
                data={"csrf": csrf, "media_id": media_id, "resources": aid},
                extra_headers={"Referer": "https://www.bilibili.com/"},
            )
        except Exception as e:
            raise Exception(f"取消收藏失败: {e}")
        if data.get("code") != 0:
            raise Exception(self._friendly_error(data, "取消收藏"))
        return True

__all__ = ['FavoriteMixin']
