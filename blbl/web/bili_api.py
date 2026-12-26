# -*- coding: utf-8 -*-
"""bili_api.py - B站数据查询接口的 mixin。

从 server.py 的 Handler 搬出的 11 个方法（534 行，最大的一块）：
  _api_search / _api_videos / _api_dynamics / _api_video_pages /
  _api_video_infos / _api_video_page_counts / _api_check_cookie /
  _api_up_card / _api_self / _api_watchlater / _api_favorites

这些方法只读 B 站数据（另含 _api_check_cookie 的登录态验证），
方法体直接引用 server.py 的模块级名字，由 server.py 末尾 bind(globals()) 注入。
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request

from ..core.bindutil import bind_namespace


# ========================================================
# 链接解析扩展：b23.tv 短链 / av号 / 动态链接
#   只允许解析 B站域名，短链逐跳校验跳转目标，防 SSRF / 任意代理。
# ========================================================
_SHORT_LINK_RE = re.compile(
    r"(?i)(?:https?://)?(?:www\.)?(?:b23\.tv|bili2233\.cn)/[A-Za-z0-9]+")
_BV_RE = re.compile(r"BV[1-9A-HJ-NP-Za-km-z]{10}")
_AV_RE = re.compile(r"(?i)(?:^|[^a-z0-9])av(\d{1,18})(?![a-z0-9])")
_DYN_URL_RE = re.compile(
    r"(?i)(?:t\.bilibili\.com/|bilibili\.com/(?:opus|dynamic)/)(\d{8,25})")
_SHORT_HOSTS = frozenset({"b23.tv", "www.b23.tv", "bili2233.cn", "www.bili2233.cn"})


def _extract_short_links(text):
    out, seen = [], set()
    for m in _SHORT_LINK_RE.finditer(str(text or "")):
        u = m.group(0)
        if not u.lower().startswith(("http://", "https://")):
            u = "https://" + u
        key = u.lower()
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out


def _extract_avids(text):
    out, seen = [], set()
    for m in _AV_RE.finditer(str(text or "")):
        aid = m.group(1)
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
    return out


def _extract_dynamic_ids(text):
    out, seen = [], set()
    for m in _DYN_URL_RE.finditer(str(text or "")):
        did = m.group(1)
        if did not in seen:
            seen.add(did)
            out.append(did)
    return out


def _is_allowed_bili_host(host):
    h = str(host or "").lower().strip(".")
    if h in _SHORT_HOSTS:
        return True
    return h == "bilibili.com" or h.endswith(".bilibili.com")


def _url_has_target(url):
    """URL/短链路径本身是否已含可直接解析的 BV/av/动态目标。"""
    u = str(url or "")
    return bool(_BV_RE.search(u) or _extract_avids(u) or _extract_dynamic_ids(u))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _resolve_short_link(url, proxy=""):
    """解析 b23.tv / bili2233.cn 短链为最终 B站 URL；逐跳校验域名，最多 5 跳。"""
    cur = str(url or "").strip()
    for _ in range(5):
        if not cur or len(cur) > 2000:
            raise ValueError("短链过长或为空")
        pu = urllib.parse.urlparse(cur)
        if pu.scheme not in ("http", "https"):
            raise ValueError("短链协议不支持")
        host = (pu.hostname or "").lower()
        if not _is_allowed_bili_host(host):
            raise ValueError("仅支持 B站链接")
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        handlers.append(_NoRedirect())
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(cur, headers={
            "User-Agent": "Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://www.bilibili.com/",
        })
        status, headers = None, None
        try:
            with opener.open(req, timeout=6) as resp:
                status, headers = resp.status, resp.headers
        except urllib.error.HTTPError as e:
            status, headers = e.code, e.headers
            try:
                e.close()
            except Exception:
                pass
        except Exception as e:
            raise RuntimeError("短链请求失败：%s" % str(e)[:80])
        if status in (301, 302, 303, 307, 308):
            loc = (headers.get("Location") if headers else "") or ""
            if not loc:
                raise ValueError("短链未返回跳转地址")
            nxt = urllib.parse.urljoin(cur, loc)
            np = urllib.parse.urlparse(nxt)
            if np.scheme not in ("http", "https") or not _is_allowed_bili_host(np.hostname or ""):
                raise ValueError("短链跳转到了非 B站地址")
            # 跳转地址已含 BV/av/动态则直接返回，不再请求最终页面（省请求、避免 412）
            if _url_has_target(nxt):
                return nxt
            cur = nxt
            continue
        if status is not None and 200 <= status < 400:
            return cur
        raise RuntimeError("短链返回 HTTP %s" % status)
    raise RuntimeError("短链跳转次数过多")

_NAMES = ('BilibiliAPI', 'DEFAULT_USER', '_UP_CARD_CACHE', '_UP_CARD_LOCK', '_UP_CARD_MAX', '_UP_CARD_TTL', '_classify_error', '_drop_expired_dyn_state', '_dyn_buffer_snapshot', '_dyn_type_counts', '_dyn_type_label', '_ensure_dyn_buffer', '_fallback_videos_from_dynamics', '_is_joint_submission', '_log_internal_error', '_logger', '_mask_secret', '_reset_dyn_state', 'db', 'load_config', 'time')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class BiliQueryMixin:
    """B站数据查询的 HTTP 接口（混入 Handler）。"""

    def _api_resolve_links(self, params):
        """解析粘贴文本里的 BV / av号 / 动态链接 / b23.tv 短链。

        返回 {bvids:[...], dynamics:[...], errors:[...]}，前端复用现有视频卡与动态卡。
        仅支持 B站域名，短链最多 5 跳，不输出原始凭据/中途 URL。
        """
        raw = str((params or {}).get("q", [""])[0] or "").strip()
        if not raw:
            self._json({"ok": False, "error": "请输入 BV 号、av 号、视频/动态链接或短链"}, 400)
            return
        if len(raw) > 4000:
            self._json({"ok": False, "error": "输入内容过长（上限 4000 字符）"}, 400)
            return

        errors = []
        bvids = []
        avids = []
        dynids = []
        short_links = []
        seen_av, seen_dyn, seen_short = set(), set(), set()

        def _add_bv(v):
            v = str(v or "").strip()
            if v and v not in bvids:
                bvids.append(v)

        for v in BilibiliAPI.extract_bvids(raw):
            _add_bv(v)
        for a in _extract_avids(raw):
            if a not in seen_av:
                seen_av.add(a)
                avids.append(a)
        for d in _extract_dynamic_ids(raw):
            if d not in seen_dyn:
                seen_dyn.add(d)
                dynids.append(d)
        for s in _extract_short_links(raw):
            if s.lower() not in seen_short:
                seen_short.add(s.lower())
                short_links.append(s)

        cfg = load_config()
        proxy = (cfg.get("proxy") or "").strip()

        # 先展开短链（最多 6 个），跳转目标再次提取 BV / av / 动态
        for sl in short_links[:6]:
            if _url_has_target(sl):
                continue
            try:
                final = _resolve_short_link(sl, proxy)
            except Exception as e:
                errors.append("短链解析失败：%s" % str(e)[:100])
                continue
            for v in BilibiliAPI.extract_bvids(final):
                _add_bv(v)
            for a in _extract_avids(final):
                if a not in seen_av:
                    seen_av.add(a)
                    avids.append(a)
            for d in _extract_dynamic_ids(final):
                if d not in seen_dyn:
                    seen_dyn.add(d)
                    dynids.append(d)

        cookie = cfg.get("sessdata", "")
        api = BilibiliAPI(cookie, proxy=proxy) if cookie else BilibiliAPI(proxy=proxy)

        # av号 → 通过 B站 view 接口换成 bvid，复用现有视频信息卡
        for aid in avids[:10]:
            try:
                d = api._api_get(
                    "https://api.bilibili.com/x/web-interface/view",
                    params={"aid": aid},
                )
                if d.get("code") != 0 or not (d.get("data") or {}).get("bvid"):
                    msg = d.get("message") or d.get("msg") or ("code=%s" % d.get("code"))
                    errors.append("av%s 解析失败：%s" % (aid, str(msg)[:80]))
                    continue
                _add_bv(d["data"]["bvid"])
            except Exception as e:
                errors.append("av%s 解析失败：%s" % (aid, str(e)[:80]))

        dynamics = []
        for did in dynids[:10]:
            try:
                dynamics.append(api.get_dynamic_detail(did))
            except Exception as e:
                errors.append("动态 %s 解析失败：%s" % (did, str(e)[:80]))

        if not bvids and not dynamics:
            self._json({
                "ok": False, "bvids": [], "dynamics": [],
                "errors": errors,
                "error": errors[0] if errors else "未识别到有效的 BV/av/动态链接",
            }, 400)
            return
        self._json({
            "ok": True,
            "bvids": bvids[:20],
            "dynamics": dynamics[:10],
            "errors": errors,
        })

    def _api_search(self, params):
        """搜索UP主：根据 UID 或链接获取信息 + 视频列表 + 动态列表
        每个API调用独立容错，部分失败不影响其他结果返回。
        """
        query = params.get("query", [""])[0]
        cookie = params.get("cookie", [""])[0]
        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA（与下载逻辑一致）
        if not cookie:
            cookie = load_config().get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        uid = api.parse_uid(query)
        if not uid:
            # 不是 UID / 主页链接 → 当作「UP 主昵称」去搜索，返回候选列表让用户挑一个。
            # 以前这里直接 400 报「无法解析UID」，把按名字找人的需求完全挡在门外。
            # 空关键词不走到这里（前端已拦），这里再兜一层，避免把空串发给 B站。
            kw = str(query or "").strip()
            if not kw:
                self._json({"error": "请输入 UP 主 UID、主页链接或昵称", "code": "bad_query"}, 400)
                return
            try:
                # 只取 5 个候选：够用户辨认了，再多就是把一整屏无关同名号推给人看。
                candidates = api.search_users(kw, limit=5)
            except Exception as e:
                _log_internal_error("GET", "/api/search", e)
                candidates = []
            if not candidates:
                self._json({
                    "error": "没有找到匹配的 UP 主，请换个关键词，或直接填 UID / 主页链接",
                    "code": "no_user_found",
                    "keyword": kw,
                }, 404)
                return
            # 明确标记「这是候选列表，不是某个 UP 主的详情」，前端据此渲染选择列表
            self._json({"mode": "user_candidates", "keyword": kw, "candidates": candidates})
            return

        # 三个 API 独立调用，各自容错
        errors = []

        # 1. 用户信息（现在有多种备用方案，基本不会完全失败）
        try:
            user = api.get_user_info(uid)
        except Exception as e:
            user = {
                "uid": int(uid) if str(uid).isdigit() else 0,
                "name": f"UID:{uid}",
                "face": "",
                "sign": "",
                "level": 0,
                "archive_count": 0,
                "album_count": 0,
            }
            errors.append("用户信息获取失败（详情见服务端日志）")

        # 头像兜底：SESSDATA 失效时 get_user_info() 会降级到方案3/4，只有昵称没有 face，
        # 搜索卡片就只能显示首字母占位（表现为"有名字没头像"）。用免 SESSDATA 的
        # card 接口补回来（与常用UP主 /api/up_card 同源）；失败不影响主流程。
        # 补到 user.face 后，前端 renderUser 直接可用，点「收藏当前」也会带上头像。
        if user and not user.get("face"):
            try:
                card = api.get_up_card(uid)
                if card and card.get("face"):
                    user["face"] = card["face"]
                    if not user.get("name"):
                        user["name"] = card.get("name") or user.get("name")
            except Exception:
                pass

        # 2. 视频列表 + 3. 动态列表（独立容错）
        videos, video_total, video_source, video_limited = self._search_fetch_videos(api, uid, errors)
        video_page = 1
        (dynamics, dyn_has_more, dyn_loaded,
         dyn_image_text, dyn_type_counts) = self._search_fetch_dynamics(api, uid, errors)

        # 最新投稿：记录最近时间 + 标题 + 直达链接（优先视频，否则动态）
        last_post, last_post_title, last_post_url = self._search_last_post(videos, dynamics)
        user["last_post"] = last_post
        user["last_post_title"] = last_post_title[:40]
        user["last_post_url"] = last_post_url

        # 读取下载历史，标记已下载的项目（按当前登录用户隔离）
        self._search_mark_downloaded(videos, dynamics)

        result = {
            "user": user,
            "videos": videos,
            "video_total": video_total,
            "video_source": video_source,
            "video_limited": video_limited,
            "video_fallback": video_source == "dynamic_fallback",
            "video_page": video_page,
            "dynamics": dynamics,
            "dyn_has_more": dyn_has_more,
            "dyn_loaded": dyn_loaded,
            "dyn_image_text": dyn_image_text,
            "dyn_type_counts": dyn_type_counts,
        }
        # 直播状态：作为用户卡下方的补充信息返回。
        # 独立容错 —— 直播接口挂了不该影响主搜索流程，所以放在 try 里，
        # 失败就是 live=None（前端不渲染直播卡）。
        try:
            result["live"] = api.get_live_status(uid)
        except Exception:
            result["live"] = None
        if errors:
            result["warnings"] = errors
            if not videos and not dynamics and user.get("name", "").startswith("UID:"):
                result["error"] = (
                    "所有请求均失败。请在右上角设置Cookie后重试。"
                    "获取方法：浏览器登录B站 → F12 → Application → Cookies → "
                    "复制 SESSDATA 的值。"
                )

        self._json(result)
    def _search_fetch_videos(self, api, uid, errors):
        """取首屏视频列表；失败/受限时降级，错误写入 errors。返回 (videos, total, source, limited)。"""
        videos = []
        video_total = 0
        video_source = "api"
        video_limited = False
        try:
            result = api.get_user_videos(uid, page=1, page_size=12)
            videos = result["videos"]
            video_total = result["total"]
            video_source = result.get("source", "api")
            video_limited = result.get("limited", False)
            # 视频列表接口受限时降级到动态流（首屏同逻辑，保证视频 Tab 有内容）
            if video_limited:
                try:
                    videos, video_total, _ = _fallback_videos_from_dynamics(uid, api, 1, 12)
                    video_source = "dynamic_fallback"
                except Exception as e:
                    errors.append("视频降级到动态流失败（详情见服务端日志）")
        except Exception as e:
            _logger.warning("视频列表获取失败 uid=%s: %s", uid, e)
            errors.append("视频列表获取失败（详情见服务端日志）")
        return videos, video_total, video_source, video_limited

    def _search_fetch_dynamics(self, api, uid, errors):
        """取首屏动态列表（缓冲）；失败时返回空结果并写入 errors。"""
        dynamics = []
        dyn_has_more = False
        dyn_loaded = 0
        dyn_image_text = 0
        dyn_type_counts = {}
        try:
            _reset_dyn_state(uid)
            _ensure_dyn_buffer(uid, api, 12)
            buf_items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
            dynamics = buf_items[:12]
            dyn_has_more = has_more or loaded > 12
            dyn_loaded = loaded
            dyn_image_text = image_text
            dyn_type_counts = _dyn_type_counts(buf_items)
        except Exception as e:
            _logger.warning("动态列表获取失败 uid=%s: %s", uid, e)
            errors.append("动态获取失败（详情见服务端日志）")
        return dynamics, dyn_has_more, dyn_loaded, dyn_image_text, dyn_type_counts

    @staticmethod
    def _search_last_post(videos, dynamics):
        """最近投稿：优先视频，否则动态。返回 (last_post, title, url)。"""
        last_post = 0
        last_post_title = ""
        last_post_url = ""
        for v in videos:
            c = v.get("created") or 0
            if isinstance(c, str):
                try: c = int(c)
                except ValueError: c = 0
            if c > last_post:
                last_post = c
                last_post_title = v.get("title", "")
                bvid = v.get("bvid", "")
                last_post_url = f"https://www.bilibili.com/video/{bvid}" if bvid else ""
        if not last_post:
            for d in dynamics:
                t = d.get("timestamp") or 0
                if isinstance(t, str):
                    try: t = int(t)
                    except ValueError: t = 0
                if t > last_post:
                    last_post = t
                    last_post_title = d.get("title") or d.get("text", "") or ""
                    did = d.get("id", "")
                    last_post_url = f"https://t.bilibili.com/{did}" if did else ""
        return last_post, last_post_title, last_post_url

    @staticmethod
    def _search_mark_downloaded(videos, dynamics):
        """读取下载历史，给视频/动态标上 downloaded 字段。"""
        _user = DEFAULT_USER
        _vids = [v.get("bvid", "") for v in videos if v.get("bvid")]
        _dids = [str(d.get("id", "")) for d in dynamics]
        _dbvids = [str(d.get("bvid", "")) for d in dynamics if d.get("bvid")]
        # is_downloaded_many 返回 (hit_dyids, hit_bvids)，顺序不能反：写反了
        # 拿到的 hit_v 恒为空集合，首屏视频的「已下载」永远标不出来（会重复下载）。
        # 视频列表和动态视频的 bvid 同属一列，合并成一次查询即可，少开一次连接。
        hit_d, hit_b = db.is_downloaded_many(
            dyids=_dids, bvids=_vids + _dbvids, user=_user
        )
        for v in videos:
            v["downloaded"] = v.get("bvid", "") in hit_b
        for d in dynamics:
            d["downloaded"] = (str(d.get("id", "")) in hit_d) or \
                              (str(d.get("bvid", "")) in hit_b if d.get("bvid") else False)

    def _api_videos(self, params):
        """获取UP主指定页码的视频列表（分页）"""
        uid = params.get("uid", [""])[0]
        page = self._page_arg(params)
        cookie = params.get("cookie", [""])[0]
        # 前端最近一次已知的有效总数（深页受限时沿用，避免前端误判"到底"而回退）
        try:
            last_total = int(params.get("last_total", ["0"])[0])
        except ValueError:
            last_total = 0

        if not uid:
            self._json({"error": "缺少UID"})
            return

        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA（与搜索/下载逻辑一致）
        if not cookie:
            cookie = load_config().get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            result = api.get_user_videos(uid, page=page, page_size=12)
            videos = result["videos"]
            limited = result.get("limited", False)
            source = result.get("source", "api")
            total = result["total"]
            # 视频列表接口受限(-403等)时降级到动态流：从动态缓冲提取视频类动态，
            # 保证视频 Tab 仍有内容可看（近期动态里的视频，非完整投稿列表）
            if limited:
                try:
                    videos, total, _ = _fallback_videos_from_dynamics(uid, api, page, 12)
                    source = "dynamic_fallback"
                except Exception as e:
                    _logger.warning("视频列表降级到动态流失败 uid=%s page=%s: %s", uid, page, e)

            # 深页受限/拉空保护：page>1 且接口返回空(无真实 total)时，
            # 沿用前端传来的 last_total，并标记 has_more/partial，让前端保留当前页不回退。
            partial = False
            has_more = True
            if page > 1 and total == 0 and not videos:
                if last_total > 0:
                    total = last_total
                has_more = True       # 还有更多（本页失败不代表到底）
                partial = True        # 本页数据不完整，前端应提示可重试
                _logger.info("视频深页受限但沿用 last_total uid=%s page=%s last_total=%s", uid, page, last_total)

            # 标记已下载（按当前登录用户隔离）
            _user = DEFAULT_USER
            hit_d, hit_b = db.is_downloaded_many(
                dyids=[str(v.get("dyid", "")) for v in videos],
                bvids=[v.get("bvid", "") for v in videos],
                user=_user,
            )
            for v in videos:
                v["downloaded"] = (str(v.get("dyid", "")) in hit_d) or (v.get("bvid", "") in hit_b)
            self._json({
                "videos": videos,
                "total": total,
                "source": source,
                "limited": limited,
                "fallback": source == "dynamic_fallback",
                "page": page,
                "has_more": has_more,
                "partial": partial,
            })
        except Exception as e:
            _log_internal_error("GET", "/api/videos", e)
            self._json({"error": "获取视频列表失败，详情见服务端日志"})
    def _api_dynamics(self, params):
        """分页获取UP主动态：每次只返回一页（默认12条），按需翻页拉取。
        翻页时由 _ensure_dyn_buffer 按游标补足缓冲（每次至多一批请求），
        避免一次性狂拉触发 B站 风控。同时回传累计条数与图文(type==image)条数。
        """
        uid = params.get("uid", [""])[0]
        page = self._page_arg(params)
        cookie = params.get("cookie", [""])[0]

        if not uid:
            self._json({"error": "缺少UID"})
            return
        if page < 1:
            page = 1

        # 前端未传 cookie 时，从服务端配置兜底取 SESSDATA
        if not cookie:
            cookie = load_config().get("sessdata", "")

        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        per_page = 12
        # 单次 HTTP 请求内最多补几批（每批约 10~20 条，按 12 条估算）。
        # - 顺序点「下一页」每页只补 1 批，不受影响；
        # - 直接跳转到第 N 页要一次补约 N 批才够。若仍固定 3 批，跳到第 10 页
        #   只有约 36 条，filtered[108:120] 越界 → 空页（表现为「已加载 36 条」）。
        # - 因此按目标页动态给额度，但设绝对上限，防止 page=100 一次打 61 批触发 -412。
        ABSOLUTE_CAP = 12  # 约 144 条 / 12 页，兼顾深页跳转与风控
        needed_batches = max(1, (page * per_page + 11) // 12)
        MAX_BATCHES_PER_REQUEST = min(needed_batches, ABSOLUTE_CAP)
        # 类型筛选（TAB 级）：在整个已加载缓冲上过滤，而不是只过滤当前页
        dtype = params.get("dtype", [""])[0]
        if dtype == "全部":
            dtype = ""
        # 过期缓冲先丢掉，保证后面的 _ensure 是从空缓冲开始补，
        # 而不是从「旧的、快过期的」缓冲里直接返回（那样 snapshot 会立刻判过期并返回空页）。
        _drop_expired_dyn_state(uid)
        try:
            if not dtype:
                # 首屏预加载 12 条（适度，降低首次请求面降低风控风险）
                _ensure_dyn_buffer(uid, api, max(page * per_page, 12),
                                   max_batches=MAX_BATCHES_PER_REQUEST)
                items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
                filtered = items
            else:
                # 联合投稿与普通类型筛选共用同一套逻辑：筛太少就继续补批次，
                # 但补批次必须受 MAX_BATCHES_PER_REQUEST 约束（以前是 12 批/请求）。
                match = _is_joint_submission if dtype == "联合投稿" else (lambda d, _t=dtype: _dyn_type_label(d) == _t)
                need = page * per_page
                # 缓冲为空时先无条件拉一批：_dyn_buffer_snapshot 对「从未加载过」的 uid
                # 返回 has_more=False，直接进 while 会立刻 break，前端就显示
                # 「没有『转发』类型的动态」——其实一条都没去拉过。
                if _dyn_buffer_snapshot(uid)[2] == 0:
                    _ensure_dyn_buffer(uid, api, per_page, max_batches=1)
                batches = 0
                while True:
                    items, has_more, loaded, image_text = _dyn_buffer_snapshot(uid)
                    filtered = [d for d in items if match(d)]
                    if len(filtered) >= need or not has_more or batches >= MAX_BATCHES_PER_REQUEST:
                        break
                    got = _ensure_dyn_buffer(uid, api, loaded + per_page, max_batches=1)
                    if got <= 0:
                        break  # 这批没补到（网络失败/已到底），别空转
                    batches += got
        except Exception as e:
            _log_internal_error("GET", "/api/dynamics", e)
            self._json({"error": "动态加载失败，详情见服务端日志"})
            return

        start = (page - 1) * per_page
        # 极端深页：即使补到绝对上限仍不够目标页（如 page=100），退回缓冲
        # 能提供的最后一页并把实际页码回传，避免返回空页。只在「全部」视图做，
        # 筛选视图可能暂时筛不到（稀少类型埋在深处），此时应保留"继续查找"提示。
        if not dtype and filtered and start >= len(filtered):
            max_page = max(1, (len(filtered) + per_page - 1) // per_page)
            page = min(page, max_page)
            start = (page - 1) * per_page
        page_items = filtered[start:start + per_page]
        # 筛选视图的 has_more：原始缓冲还有更多，或筛选结果还有后续页
        view_has_more = has_more or len(filtered) > start + per_page

        # 标记已下载（与服务端历史比对；前端还会用本地集合再合并）。
        # 用批量查询取代逐条 is_downloaded：一页 12 条 = 1 条 SQL 而非 12 次连接。
        _user = DEFAULT_USER
        _dids = [str(d.get("id", "")) for d in page_items]
        _bvids = [str(d.get("bvid", "")) for d in page_items if d.get("bvid")]
        hit_dids, hit_bvids = db.is_downloaded_many(_dids, _bvids, user=_user)
        for d in page_items:
            d["downloaded"] = (str(d.get("id", "")) in hit_dids) or \
                              (str(d.get("bvid", "")) in hit_bvids if d.get("bvid") else False)

        self._json({
            "dynamics": page_items,
            "page": page,
            "per_page": per_page,
            "has_more": view_has_more,
            "loaded": loaded,
            "image_text": image_text,
            "filtered_loaded": len(filtered),          # 当前筛选类型在缓冲里的总条数
            "type_counts": _dyn_type_counts(items),    # 整个缓冲的各类型计数（筛选栏用）
        })
    def _api_video_pages(self, params):
        """返回某视频的分P列表（前端展示集数 / 逐集下载用）。GET /api/video_pages?bvid=xxx"""
        bvid = (params.get("bvid") or [""])[0]
        if not bvid:
            self._json({"error": "缺少BV号"}, 400)
            return
        cookie = load_config().get("sessdata", "")
        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            data = api.get_video_pages(bvid)
            self._json(data)
        except Exception as e:
            code, reason = _classify_error(e)
            self._json({"error": f"{reason}（{code}）"})
    def _api_video_infos(self, params):
        """批量按 BV 号取视频信息（供「输入 BV 号直接出视频卡」使用）。
        GET /api/video_infos?bvids=BV1xx,BV2yy

        返回 {infos: [...], missing: [...], total: n}。
        逐条容错：无效/已删除的 BV 只进 missing，不影响其它条目。
        """
        raw = (params.get("bvids") or [""])[0]
        # 复用后端的提取逻辑：前端传什么形式都行（逗号、空格、链接）
        bvids = BilibiliAPI.extract_bvids(raw)
        if not bvids:
            self._json({"infos": [], "missing": [], "total": 0,
                        "error": "没有识别到有效的 BV 号"}, 400)
            return
        cfg = load_config()
        cookie = cfg.get("sessdata", "")
        api = BilibiliAPI(cookie, proxy=cfg.get("proxy", "")) if cookie \
            else BilibiliAPI(proxy=cfg.get("proxy", ""))
        try:
            infos, missing = api.get_video_infos_batch(bvids)
        except Exception as e:
            _log_internal_error("GET", "/api/video_infos", e)
            self._json({"infos": [], "missing": bvids, "total": 0,
                        "error": "获取视频信息失败，详情见服务端日志"})
            return
        # 补上是否已下载，前端卡片直接显示「已下载」状态
        _user = DEFAULT_USER
        try:
            hit_d, hit_b = db.is_downloaded_many(
                dyids=[], bvids=[i["bvid"] for i in infos], user=_user)
        except Exception:
            hit_b = set()
        for i in infos:
            i["downloaded"] = i["bvid"] in hit_b
        self._json({"infos": infos, "missing": missing, "total": len(infos)})
    def _api_video_page_counts(self, params):
        """批量返回多个视频的分P信息（判断哪些是多P，决定是否显示「分P」按钮）。
        GET /api/video_page_counts?bvids=BV1,BV2,BV3
        返回 {"bvids": {bvid: {bvid,title,count,pages}}}，请求里没有/全部失败时 bvids 为空。"""
        raw = (params.get("bvids") or [""])[0]
        bvids = [b.strip() for b in raw.split(",") if b.strip()]
        if not bvids:
            self._json({"bvids": {}})
            return
        cookie = load_config().get("sessdata", "")
        api = BilibiliAPI(cookie) if cookie else BilibiliAPI()
        try:
            data = api.get_video_pages_batch(bvids)
            self._json({"bvids": data})
        except Exception as e:
            code, reason = _classify_error(e)
            self._json({"error": f"{reason}（{code}）", "bvids": {}})
    def _api_check_cookie(self, src):
        """验证 SESSDATA 是否有效，返回登录状态（供前端显示 + 下载前预检）"""
        # 兼容 GET(parse_qs, 值为列表) 和 POST(dict)
        if isinstance(src, dict):
            cookie = src.get("cookie", "") or src.get("sessdata", "")
        else:
            cookie = src.get("cookie", [""])[0] if src.get("cookie") else ""
        # 若未显式传入，尝试从当前登录用户的配置读取
        if not cookie:
            cookie = load_config().get("sessdata", "")
        if not cookie:
            self._json({"login": False, "code": -101, "msg": "未设置 SESSDATA"})
            return
        try:
            api = BilibiliAPI(cookie)
            result = api.check_login()
        except Exception as e:
            _log_internal_error("GET", "/api/check_cookie", e)
            result = {"login": False, "code": -1, "msg": "检查失败，详情见服务端日志"}
        # 只回传状态与掩码，不回传明文（前端已改为依赖服务端配置，不再需要同步 cookie）
        result["has_sessdata"] = bool(cookie)
        result["sessdata_masked"] = _mask_secret(cookie)
        self._json(result)
    def _api_up_card(self, params):
        """按 UID 获取 UP 主头像/昵称（B站 card 接口，免 SESSDATA）。

        用于收藏列表头像兜底：SESSDATA 失效时 get_user_info() 的方案3/4 拿不到 face，
        前端可以拿这个接口补回来。失败一律返回 ok=False，不抛异常给客户端。

        带 24 小时内存缓存：该接口每次都要打 B站外部 API（200~500ms），
        而头像/昵称几乎不变。前端为每个缺头像的 UP 各拉一次、串行最多 6 次，
        命中缓存后重复打开弹窗不再产生任何外部请求。
        """
        if isinstance(params, dict):
            raw = params.get("mid", "") or params.get("uid", "")
        else:
            _v = params.get("mid") or params.get("uid")
            raw = _v[0] if _v else ""
        mid = "".join(ch for ch in str(raw) if ch.isdigit())
        if not mid:
            self._json({"ok": False, "error": "缺少有效UID"})
            return

        now = time.time()
        hit_valid = False
        cached = None
        try:
            with _UP_CARD_LOCK:
                hit = _UP_CARD_CACHE.get(mid)
            # 命中且未过期：即便缓存的是 None（上次取失败）也算有效，
            # 避免「查不到」的 UP 每次打开弹窗都重新打一遍 B站接口。
            if hit is not None and now - hit[0] < _UP_CARD_TTL:
                hit_valid, cached = True, hit[1]
        except Exception:
            hit_valid = False

        if not hit_valid:
            try:
                cached = BilibiliAPI().get_up_card(mid)
            except Exception:
                cached = None
            try:
                with _UP_CARD_LOCK:
                    if len(_UP_CARD_CACHE) >= _UP_CARD_MAX:
                        _UP_CARD_CACHE.clear()
                    _UP_CARD_CACHE[mid] = (now, cached)
            except Exception:
                pass

        if cached:
            self._json({"ok": True, **cached})
        else:
            self._json({"ok": False, "error": "暂时无法获取该UP主信息"})
    def _api_self(self, params):
        """返回当前登录用户的信息（头像/昵称/UID/等级），供前端『我的』栏展示。"""
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"login": False})
            return
        try:
            info = BilibiliAPI(cookie).get_self_info()
        except Exception as e:
            _log_internal_error("GET", "/api/self", e)
            self._json({"login": False, "error": "获取用户信息失败，详情见服务端日志"})
            return
        self._json(info)
    def _api_watchlater(self, params):
        """返回登录用户的『稍后再看』列表。"""
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取稍后再看", "code": -101})
            return
        try:
            items = BilibiliAPI(cookie).get_watch_later()
        except Exception as e:
            _log_internal_error("GET", "/api/watchlater", e)
            self._json({"error": "获取稍后再看失败，详情见服务端日志"})
            return
        self._json({"items": items, "count": len(items)})
    def _api_favorites(self, params):
        """收藏夹接口。

        - 不带 folder_id：只返回收藏夹列表（不再把所有收藏夹的全部分页一次拉完）；
        - 带 folder_id：按 page/page_size 分页返回该收藏夹的条目。
        """
        cookie = params.get("cookie", [""])[0] or load_config().get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法获取收藏夹", "code": -101})
            return
        folder_id = (params.get("folder_id") or params.get("media_id") or [""])[0]
        try:
            api = BilibiliAPI(cookie)
            if folder_id:
                page = self._page_arg(params)
                try:
                    size = int((params.get("page_size") or ["12"])[0])
                except (TypeError, ValueError):
                    size = 12
                size = max(1, min(20, size))
                data = api.get_favorite_items(folder_id, page=page, page_size=size)
                data["folder_id"] = str(folder_id)
                self._json(data)
                return
            folders = api.get_favorites()
        except Exception as e:
            _log_internal_error("GET", "/api/favorites", e)
            self._json({"error": "获取收藏夹失败，详情见服务端日志"})
            return
        self._json({"folders": folders})

    def _api_watchlater_remove(self, data):
        """从稍后再看移除一个视频（写操作，需要 SESSDATA + bili_jct）。"""
        data = data or {}
        aid = str(data.get("aid") or "").strip()
        if not aid.isdigit():
            self._json({"error": "缺少或无效的视频 aid"}, 400)
            return
        cfg = load_config()
        cookie = cfg.get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法移除稍后再看", "code": -101})
            return
        jct = str(cfg.get("bili_jct") or "").strip()
        if not jct:
            self._json({"error": "缺少 CSRF 令牌（bili_jct），请重新扫码登录或粘贴完整 Cookie 后再移除",
                        "code": "need_csrf"}, 400)
            return
        try:
            api = BilibiliAPI(cookie, bili_jct=jct)
            api.remove_watch_later(aid)
        except Exception as e:
            _log_internal_error("POST", "/api/watchlater/remove", e)
            self._json({"error": str(e)[:200]})
            return
        self._json({"ok": True, "aid": aid})

    def _api_favorites_remove(self, data):
        """从收藏夹取消收藏一个视频（写操作，需要 SESSDATA + bili_jct）。"""
        data = data or {}
        folder_id = str(data.get("folder_id") or data.get("media_id") or "").strip()
        aid = str(data.get("aid") or "").strip()
        if not folder_id.isdigit() or not aid.isdigit():
            self._json({"error": "缺少或无效的 folder_id / aid"}, 400)
            return
        cfg = load_config()
        cookie = cfg.get("sessdata", "")
        if not cookie:
            self._json({"error": "未设置 SESSDATA，无法取消收藏", "code": -101})
            return
        jct = str(cfg.get("bili_jct") or "").strip()
        if not jct:
            self._json({"error": "缺少 CSRF 令牌（bili_jct），请重新扫码登录或粘贴完整 Cookie 后再移除",
                        "code": "need_csrf"}, 400)
            return
        try:
            api = BilibiliAPI(cookie, bili_jct=jct)
            api.remove_favorite(folder_id, aid)
        except Exception as e:
            _log_internal_error("POST", "/api/favorites/remove", e)
            self._json({"error": str(e)[:200]})
            return
        self._json({"ok": True, "folder_id": folder_id, "aid": aid})
