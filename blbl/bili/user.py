# -*- coding: utf-8 -*-
"""user.py - BilibiliAPI 的「UP 主/用户信息/搜索/视频列表 查询」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import logging
import re
import time
import urllib.parse

from .errors import _is_conn_error
from .labels import _looks_like_real_name
from .runtime import RUNTIME

_logger = logging.getLogger("bili-dl")


class UserMixin:
    """UP 主/用户信息/搜索/视频列表 查询。"""

    def get_live_status(self, uid):
        """查询某 UP 主当前是否在直播（以 mid 为准，而非房间号）。

        B站 的 UP 主与直播间是「一对多按需开房」关系：没开过播的人可能压根没房间。
        用 room/v1/Room/getRoomInfoOld?mid=xxx 这个按 UID 查的接口，它会顺带返回
        roomid，省掉「先查房间号再查状态」的两次往返。

        返回三态：
          {"live": True,  "roomid":..., "title":..., "cover":..., "online":..., "url":...}  正在直播
          {"live": False, "roomid":...}                                                    有房间但未开播
          None                                                                             无房间 / 查询失败
        区分 None 与 live=False 很重要：前者应「不显示直播卡」，后者可以显示
        「未开播」——否则没直播间的 UP 会一直挂一张灰色卡片。
        """
        mid = str(uid or "").strip()
        if not mid.isdigit():
            return None
        try:
            d = self._api_get(
                "https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld",
                params={"mid": mid},
                extra_headers={"Referer": "https://live.bilibili.com/"},
            )
        except Exception:
            return None
        if not isinstance(d, dict) or d.get("code") != 0:
            return None
        data = d.get("data") or {}
        roomid = data.get("roomid") or 0
        # roomid 为 0 表示该 UID 没有直播间
        if not roomid:
            return None
        live = (data.get("liveStatus") == 1)
        cover = str(data.get("cover") or "")
        # 直播封面同样可能是协议相对 URL
        if cover.startswith("//"):
            cover = "https:" + cover
        elif cover.startswith("http://"):
            cover = "https://" + cover[len("http://"):]
        return {
            "live": live,
            "roomid": roomid,
            "title": str(data.get("title") or "").strip(),
            "cover": cover,
            "online": data.get("online") or 0,
            "url": str(data.get("url") or f"https://live.bilibili.com/{roomid}"),
        }

    def get_up_card(self, uid):
        """按 UID 取 UP 主卡片（头像/昵称），走 B站 web-interface/card 接口。

        这个接口**不需要 SESSDATA**，实测稳定可用；专门用作收藏列表头像兜底：
        get_user_info() 在 SESSDATA 失效时会降级到方案3/4（只有昵称、face 为空），
        前端可拿 card 把头像补回来。偶发 -352 风控时返回 None，由前端冷却重试。
        """
        try:
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/card",
                params={"mid": uid, "photo": "true"},
            )
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("code") != 0:
            return None
        card = (data.get("data") or {}).get("card") or {}
        if not card:
            return None
        face = str(card.get("face") or "")
        if face.startswith("http://"):
            face = "https://" + face[len("http://"):]
        if not face.startswith("https://"):
            face = ""
        return {
            "uid": str(card.get("mid") or uid),
            "name": str(card.get("name") or ""),
            "face": face,
        }

    @staticmethod
    def parse_uid(query):
        """从用户输入中提取 UID。支持纯数字和主页链接两种格式。"""
        query = str(query).strip()
        if query.isdigit():
            return query
        # 从各种格式中提取 UID。必须 re.I：
        # 用户常写成「UID:50329118」「UID=123」，而原来这条正则区分大小写，
        # 大写 UID 匹配不上 → parse_uid 返回 None → 上层把它当成昵称去搜索，
        # 表现为「明明填了 UID，却跳到了名字搜索」。
        for pattern in [
            r"space\.bilibili\.com/(\d+)",
            r"bilibili\.com/space/(\d+)",
            r"uid\s*[=:：#]\s*(\d+)",   # 兼容 uid:123 / UID=123 / uid：123 / uid#123
        ]:
            m = re.search(pattern, query, re.I)
            if m:
                return m.group(1)
        return None

    def search_users(self, keyword, limit=10):
        """按 UP 主昵称搜索用户，返回候选列表（用于「按名称搜索」）。

        B站 的 web-interface/search/type 搜索接口（search_type=bili_user）：
          需要 search_key 参数，结果在 data.result 里（旧版字段名），
          新版部分响应放在 data.result 或 data.items，两种都兼容。
        返回 [{uid, name, face, sign, fans, videos}]，失败返回空列表
        （让上层决定是提示"没搜到"还是"接口受限"，不在这里抛异常）。
        """
        kw = str(keyword or "").strip()
        if not kw:
            return []
        try:
            params = self._sign_wbi({
                "search_type": "bili_user",
                "keyword": kw,
                "page": 1,
                "page_size": max(1, min(50, int(limit or 10))),
            })
            data = self._api_get(
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                params=params,
                extra_headers={"Referer": f"https://search.bilibili.com/all?keyword={urllib.parse.quote(kw)}"},
            )
        except Exception as e:
            _logger.warning("search_users 失败 keyword=%s: %s", kw, e)
            return []
        if not isinstance(data, dict) or data.get("code") != 0:
            return []
        d = data.get("data") or {}
        # 结果字段在两个版本里位置不同，全部兼容
        items = d.get("result") or d.get("items") or []
        if not isinstance(items, list):
            return []
        out = []
        for it in items:
            if not isinstance(it, dict):
                continue
            # 用户搜索结果里 mid 是 UID；过滤掉视频/专栏等非用户条目
            uid = it.get("mid") or it.get("uid")
            if not uid:
                continue
            uname = str(it.get("uname") or it.get("name") or "").strip()
            face = str(it.get("upic") or it.get("face") or "").strip()
            # B站 搜索接口的 upic 是协议相对 URL（`//i0.hdslb.com/...`），
            # 只替换 "http://" 不会处理它，前端若严格校验协议会拿不到图。
            if face.startswith("//"):
                face = "https:" + face
            elif face.startswith("http://"):
                face = "https://" + face[len("http://"):]
            out.append({
                "uid": str(uid),
                "name": uname,
                "face": face,
                "sign": str(it.get("usign") or it.get("sign") or "").strip(),
                "fans": it.get("fans") or 0,
                "videos": it.get("videos") or 0,
            })
            if len(out) >= limit:
                break
        return out

    def get_user_info(self, uid):
        """获取UP主信息：名字、头像、签名、等级、投稿数量等
        B站近期对 /x/space/wbi/acc/info 加了登录限制(-403)，
        该接口一旦受限就取不到 archive_count（投稿数变 0）。
        因此投稿数改为用 /x/space/navnum 的 data.video 作为权威来源
        （navnum 不受 acc/info 那种 -403 封锁，且 code 正常返回）。
        依次尝试：wbi接口 -> 旧接口 -> 主页HTML抓取 -> 最小化返回，
        最后统一用 navnum 补全/校正 archive_count。
        """
        user = None

        # 方案1: wbi 接口（需要 SESSDATA 才能用）
        try:
            params = self._sign_wbi({"mid": uid})
            data = self._api_get(
                "https://api.bilibili.com/x/space/wbi/acc/info",
                params=params,
                extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
            )
            if data["code"] == 0:
                d = data["data"]
                user = {
                    "uid": d["mid"],
                    "name": d["name"],
                    "face": d["face"].replace("http://", "https://"),
                    "sign": d.get("sign", "这个人很懒什么都没写"),
                    "level": d.get("level", 0),
                    "archive_count": d.get("archive_count", 0),
                    "album_count": 0,
                }
        except Exception:
            pass  # 失败就试下一个方案

        # 方案2: 旧接口（不带 wbi，有些时候还能用）
        if user is None:
            try:
                data = self._api_get(
                    "https://api.bilibili.com/x/space/acc/info",
                    params={"mid": uid, "jsonp": "jsonp"},
                    extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
                )
                if data["code"] == 0:
                    d = data["data"]
                    user = {
                        "uid": d["mid"],
                        "name": d["name"],
                        "face": d["face"].replace("http://", "https://"),
                        "sign": d.get("sign", "这个人很懒什么都没写"),
                        "level": d.get("level", 0),
                        "archive_count": d.get("archive_count", 0),
                        "album_count": 0,
                    }
            except Exception:
                pass

        # 方案3: 从用户主页 HTML 抓取基本信息
        if user is None:
            try:
                name = self._scrape_space_name(uid)
                if name:
                    user = {
                        "uid": int(uid),
                        "name": name,
                        "face": "",
                        "sign": "",
                        "level": 0,
                        "archive_count": 0,
                        "album_count": 0,
                    }
            except Exception:
                pass

        # 方案4: 全部失败，返回最小化信息
        if user is None:
            user = {
                "uid": int(uid) if str(uid).isdigit() else 0,
                "name": f"UID:{uid}",
                "face": "",
                "sign": "",
                "level": 0,
                "archive_count": 0,
                "album_count": 0,
            }

        # 投稿数量：用 navnum 校正（最权威，且不受 acc/info 的 -403 影响）
        # data.video=视频投稿数，data.album=图文/图集投稿数
        # 取 max(acc_info 的 archive_count, navnum 的 video)，保证任意单源受限都有兜底
        try:
            nav = self._api_get(
                "https://api.bilibili.com/x/space/navnum",
                params={"mid": uid, "jsonp": "jsonp"},
                extra_headers={"Referer": f"https://space.bilibili.com/{uid}"},
            )
            if nav.get("code") == 0:
                nav_data = nav.get("data", {}) or {}
                nav_video = nav_data.get("video", 0) or 0
                if nav_video and nav_video > user.get("archive_count", 0):
                    user["archive_count"] = nav_video
                nav_album = nav_data.get("album", 0) or 0
                if nav_album and nav_album > user.get("album_count", 0):
                    user["album_count"] = nav_album
        except Exception:
            pass

        return user

    def _scrape_space_name(self, uid):
        """从B站用户主页 HTML 中提取用户名"""
        resp = self.session.get(
            f"https://space.bilibili.com/{uid}",
            timeout=10, verify=RUNTIME.verify_ssl,
        )
        if resp.status_code != 200:
            return None
        # 主页 <title> 格式: "XXX的个人空间-XXX个人主页-哔哩哔哩视频"
        # 或旧格式: "XXX的个人空间_哔哩哔哩_bilibili"
        # 先把 <title>…</title> 抠出来再匹配名字：直接在整页上跑
        # `(.+?)的个人空间`，遇到「名字为空」的空模板页会越过 </title>
        # 一路吞到后面的 <meta>，得到一段页面源码当名字。
        m = re.search(r"<title>(.*?)</title>", resp.text, re.S)
        if m:
            inner = m.group(1)
            nm = re.search(r"^(.*?)的个人空间", inner)
            if nm and _looks_like_real_name(nm.group(1)):
                return nm.group(1).strip()
        # 备用: 从 __INITIAL_STATE__ 中提取
        m = re.search(r'"name"\s*:\s*"(.+?)"', resp.text[:5000])
        if m and _looks_like_real_name(m.group(1)):
            return m.group(1).strip()
        return None

    def _is_charge_only(self, item):
        """判断视频是否为「充电专属」。

        B站 字段说明（来源 bilibili-API-collect）：
        - 空间/投稿列表(arc/search)的 vlist 里带 `is_charging_arc` 字段（True=充电专属）；
        - 播放器接口(/x/player/wbi/v2)用 `is_upower_exclusive`（True=充电专属）兜底；
        - 动态 feed(web-dynamic/v1/feed/space)的 archive 通常【不带】上面两个字段，
          而是用角标 `archive.badge.text`，精确等于「充电专属」来标识；
          部分情况下 archive 也可能直接带 `is_charging_arc`，所以一并检测。
        老的 `attribute & 16` 是「搜索禁止」而非充电专属，勿用此位判断。
        """
        if not isinstance(item, dict):
            return False
        # 1) 已知布尔字段（投稿列表 / 播放器接口）
        for key in ("is_charging_arc", "is_upower_exclusive"):
            val = item.get(key)
            if val in (True, 1, "1", "true", "True"):
                return True
        # 2) 动态 feed 的角标文案（最常见标记方式）：精确匹配「充电专属」
        badge = item.get("badge")
        if isinstance(badge, dict):
            txt = badge.get("text") or ""
            if txt == "充电专属":
                return True
        return False

    def _has_charge_badge(self, obj, _depth=0):
        if _depth > 12:  # 防止深层嵌套/循环引用导致栈溢出
            return False
        if isinstance(obj, dict):
            for k, v in obj.items():
                # 字符串值精确匹配「充电专属」（收紧，避免标题/正文含"充电宝""专属福利"等误判）
                if isinstance(v, str) and v == "充电专属":
                    return True
                if self._has_charge_badge(v, _depth + 1):
                    return True
            for k in obj:
                # 字段名(key)精确匹配「专属动态」
                if k == "专属动态":
                    return True
        elif isinstance(obj, list):
            for v in obj:
                if self._has_charge_badge(v, _depth + 1):
                    return True
        return False

    def get_user_videos(self, uid, page=1, page_size=10):
        """获取UP主的视频列表（仅用官方视频列表接口，不与动态混用）
        B站近期对 /x/space/wbi/arc/search 加了严格限制(-403)，
        接口受限时直接返回空列表并标记 limited=True，由前端提示用户
        去【动态】标签下载（视频动态同样可下载），保持"视频是视频、
        动态是动态"互不干扰。

        错误分类（避免旧版 except: pass 把瞬时网络抖动永久当成受限）：
        - 风控码(-403/-352/-412 等) / 非0业务码 → 直接 limited（不可重试）；
        - 连接/超时类异常 → 有 SESSDATA 时轻量重试 1 次（等 1 秒），仍失败再 limited；
        - 游客(无 SESSDATA) → 不重试，直接 limited。
        """
        # 游客直接返回 limited，避免无谓重试空等
        if not self.sessdata:
            return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True}

        # 参考 BilibiliDown(INEedBiliAV) 的已知可用请求格式补充参数:
        # tid(分区,0=全部) / keyword(搜索词,空) / platform=web
        # 这几个参数对齐后, 签名与B站服务端预期一致, 可提高请求通过率
        params = self._sign_wbi({
            "mid": uid,
            "tid": 0,
            "pn": page,
            "ps": page_size,
            "keyword": "",
            "order": "pubdate",
            "platform": "web",
        })
        url = "https://api.bilibili.com/x/space/wbi/arc/search"
        referer = f"https://space.bilibili.com/{uid}/video"

        last_reason = ""
        for attempt in range(2):
            try:
                resp_data = self._api_get(url, params=params, extra_headers={"Referer": referer})
                code = resp_data.get("code", -1)
                if code == 0:
                    vlist = resp_data["data"]["list"]["vlist"]
                    videos = []
                    for v in vlist:
                        videos.append({
                            "bvid": v["bvid"],
                            "title": v["title"],
                            "cover": v["pic"],
                            "duration": v.get("length", "??:??"),
                            "created": v.get("created", 0),
                            "description": v.get("description", ""),
                            "charge_only": self._is_charge_only(v),
                        })
                    total = resp_data["data"]["page"]["count"]
                    return {"videos": videos, "total": total, "page": page, "source": "api", "limited": False}
                # 非0业务码：风控类直接放弃；其它也视为受限（不重试，重试也不会变）
                last_reason = f"BILI {code}: {resp_data.get('message', '')}"
                _logger.warning("get_user_videos uid=%s page=%s 接口返回非0: %s", uid, page, last_reason)
                return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True,
                        "reason": last_reason}
            except Exception as e:
                last_reason = str(e)
                # 连接/超时类错误才重试；其余（签名失败等）不重试
                if _is_conn_error(e) and attempt < 1:
                    _logger.info("get_user_videos uid=%s page=%s 第%d次失败(可重试): %s", uid, page, attempt + 1, last_reason)
                    time.sleep(1)
                    continue
                _logger.warning("get_user_videos uid=%s page=%s 失败: %s", uid, page, last_reason)
                break
        # 重试耗尽或不可重试异常 → limited（带原因，便于前端/日志区分）
        return {"videos": [], "total": 0, "page": page, "source": "limited", "limited": True,
                "reason": last_reason}

__all__ = ['UserMixin']
