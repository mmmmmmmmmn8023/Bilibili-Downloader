# -*- coding: utf-8 -*-
"""dynamic.py - BilibiliAPI 的「动态拉取与解析（图文/视频/转发/置顶等）」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import json
import time


class DynamicMixin:
    """动态拉取与解析（图文/视频/转发/置顶等）。"""

    def fetch_dynamics_batch(self, uid, offset=""):
        """按游标(offset)拉取【一批】动态（不一次拉完，避免触发 B站 风控）。
        返回 (parsed_list, next_offset, has_more)。
        parsed_list 中每条已解析；图文动态 type=="image"（用于统计"图文数量"）。

        失败（风控 -412/-799、接口返回非 0）一律 raise，不能返回 has_more=False：
        上层 _ensure_dyn_buffer 见到 has_more=False 就会把该 UID 钉死成「没有更多」，
        直到缓冲 TTL 到期都不再重试 —— 一次临时风控会变成 5 分钟假死。
        """
        data = self._api_get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
            # features=itemOpusStyle: 图文动态以新版 opus 结构返回（含标题）
            params={"host_mid": uid, "offset": offset, "features": "itemOpusStyle"},
            extra_headers={"Referer": f"https://space.bilibili.com/{uid}/dynamic"},
        )
        if data.get("code") != 0:
            code = data.get("code")
            msg = data.get("message") or data.get("msg") or ""
            # 交给上层按「可重试」处理；避免被当成「到底了」
            raise RuntimeError(f"获取动态失败(code={code}): {msg or '接口返回异常'}")
        items = data.get("data", {}).get("items", [])
        next_offset = data.get("data", {}).get("offset", "")
        has_more = data.get("data", {}).get("has_more", False)

        # 预先收集转发 orig 中的 bvid —— 用于去重：
        # B站 feed API 在 UP 转发视频时，除了转发卡片，还会返回一条不带 orig 的
        # DYNAMIC_TYPE_AV 独立卡片（同一 BV 号）。若不跳过，同视频会出现两张卡片
        # （一张来自 orig 合成、一张来自 feed），且 feed 那张无法识别为转发。
        synth_bvids = set()
        for item in items:
            orig = item.get("orig")
            if orig and isinstance(orig, dict):
                try:
                    # 提取 orig 的 bvid（两种路径都兼容）
                    om = (orig.get("modules") or {}).get("module_dynamic") or {}
                    oarch = (om.get("major") or {}).get("archive") or {}
                    obvid = oarch.get("bvid")
                    if not obvid:
                        # 兜底：递归搜整棵 orig 树
                        obvid = (self._find_archive_in_tree(orig) or {}).get("bvid")
                    if obvid:
                        synth_bvids.add(obvid)
                except Exception:
                    pass

        parsed = []
        for item in items:
            p = self._parse_dynamic(item, host_mid=str(uid))
            if not p:
                continue

            # 跳过 feed 中已由 orig 合成覆盖的 DYNAMIC_TYPE_AV（防重复）
            if synth_bvids and p.get("type") == "video" and not (item.get("orig") and isinstance(item.get("orig"), dict)):
                if p.get("bvid") and p["bvid"] in synth_bvids:
                    continue

            # 直播开播提醒不进入动态列表：
            # 用户卡下方已经有 .live-card 专门展示「是否在直播」，
            # 动态流里再出现一条「直播中」属于同一信息重复两次，
            # 而且每开一次播就多一条动态，会把真正的投稿/图文挤下去。
            # 在解析层直接丢弃，类型计数、分页、筛选都会自动保持一致，
            # 不会出现「筛选栏里有个直播分类但永远点不出内容」。
            if p.get("type") == "live":
                continue

            parsed.append(p)
            # 转发动态的 orig 里包含原视频（投稿视频/动态视频），但 feed API 不一定单独返回它，
            # 额外解析出一条独立条目，让前端同时显示转发卡片和原视频卡片。
            # 仅对视频 origin 做此处理：图文/文字的 orig 已经作为独立动态存在 feed 里，不需要合成。
            # 条件放宽为"凡带 orig 子动态"：兼容 B站 偶发把转发视频的 type 标成 DYNAMIC_TYPE_AV。
            if item.get("orig") and isinstance(item.get("orig"), dict):
                try:
                    # 传 host_mid：orig 可能是 DYNAMIC_TYPE_AV 视频卡，作者若非宿主（被转发），
                    # 必须标"转发"而非"投稿视频"（与 feed 独立卡走同一判定，避免合成卡漏判）。
                    orig_parsed = self._parse_dynamic(item["orig"], host_mid=str(uid))
                    if orig_parsed and orig_parsed.get("id") and orig_parsed.get("bvid") \
                       and orig_parsed["id"] != p.get("id"):
                        # 关键去重：转发卡片自身可能已被解析成 type=video 并带上了 orig 的
                        # bvid（_parse_forward_body 会改写 type）。此时再合成一条 orig 卡，
                        # 同一 BV 就会出现两张卡 —— 实测 14 条里两个 BV 各重复一次。
                        # 判据用 bvid 而非 id：id 本来就不同（转发动态 id ≠ 原动态 id），
                        # 只有 bvid 相同才说明「两张卡指的是同一个视频」。
                        if orig_parsed.get("bvid") and orig_parsed["bvid"] == p.get("bvid"):
                            continue
                        parsed.append(orig_parsed)
                except Exception:
                    pass  # orig 解析失败不影响转发本身
        return parsed, next_offset, has_more

    def get_dynamic_detail(self, did):
        """按动态 ID 获取单条动态详情并解析（供动态链接直达下载）。

        返回与动态流一致的解析结构，并附带 owner_uid / owner_name / owner_face 供归属。
        失败（不存在/已删除/风控/解析失败）抛 RuntimeError，文案脱敏可直接展示。
        """
        did = str(did or "").strip()
        if not did or not did.isdigit():
            raise RuntimeError("无效的动态 ID")
        data = self._api_get(
            "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail",
            params={"id": did, "features": "itemOpusStyle"},
            extra_headers={"Referer": f"https://t.bilibili.com/{did}"},
        )
        if data.get("code") != 0:
            code = data.get("code")
            msg = data.get("message") or data.get("msg") or "接口返回异常"
            raise RuntimeError(f"获取动态失败(code={code}): {msg}")
        item = (data.get("data") or {}).get("item")
        if not isinstance(item, dict):
            raise RuntimeError("动态不存在、已删除或不可见")
        author = (item.get("modules") or {}).get("module_author") or {}
        host_mid = str(author.get("mid") or "")
        parsed = self._parse_dynamic(item, host_mid=host_mid)
        if not parsed:
            raise RuntimeError("动态解析失败")
        parsed["owner_uid"] = host_mid
        parsed["owner_name"] = str(author.get("name") or "")
        parsed["owner_face"] = str(author.get("face") or "")
        return parsed

    def _classify_dyn_video(self, pub_action):
        """根据 module_author.pub_action 区分动态视频/投稿视频。
        对应B站动态时间模块文本：'发布了动态视频' / '投稿了视频'。
        返回 '动态视频' / '投稿视频'（无法判定时默认归为投稿视频，避免退化为裸'视频'标签）。
        """
        pa = pub_action or ""
        if "动态视频" in pa:
            return "动态视频"
        if "投稿" in pa:  # 含 "投稿了视频"
            return "投稿视频"
        return "投稿视频"

    def _extract_text_from_desc(self, desc):
        """从 module_dynamic.desc 提取文字。

        兼容两种结构：
        - 常规：desc.text 直接是纯文字；
        - 纯表情/特殊动态：desc.text 可能为空，真正的"文字+表情"在
          desc.rich_text_nodes 里（text 节点给文字，emoji 节点给 [表情名]）。
        这样即使动态只有表情、没有普通文字，也能拼出可见内容。
        """
        if not isinstance(desc, dict):
            return ""
        # 1) 直接文字
        t = desc.get("text")
        if isinstance(t, str) and t.strip():
            return t.strip()
        # 2) 富文本节点拼装（表情动态常只有 rich_text_nodes 而缺 text）
        nodes = desc.get("rich_text_nodes") or []
        if isinstance(nodes, list) and nodes:
            parts = []
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                if n.get("type") == "RICH_TEXT_NODE_TYPE_EMOJI":
                    emoji = n.get("emoji") or {}
                    nm = emoji.get("name") or n.get("text") or ""
                    if nm:
                        parts.append("[%s]" % nm)
                else:
                    nt = n.get("text") or ""
                    if nt:
                        parts.append(nt)
            joined = "".join(parts).strip()
            if joined:
                return joined
        return ""

    def _extract_emoji_map(self, desc_like):
        """从 desc / opus.summary 的 rich_text_nodes 里提取表情映射。

        返回 {"[表情名]": icon_url}，供前端把文字里的 [表情名] 占位符
        替换成真正的表情图片 <img>。desc.text 本身就用 [表情名] 占位，
        所以无论 text 来自哪一路，都能用这个映射还原表情。
        """
        emap = {}
        if not isinstance(desc_like, dict):
            return emap
        nodes = desc_like.get("rich_text_nodes") or []
        if not isinstance(nodes, list):
            return emap
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if n.get("type") != "RICH_TEXT_NODE_TYPE_EMOJI":
                continue
            emoji = n.get("emoji") or {}
            nm = emoji.get("name") or n.get("text") or ""
            url = emoji.get("icon_url") or ""
            if nm and url:
                # name 本身通常已带方括号（如 "[妙]"）；统一补齐成 [名] 形式
                key = nm if nm.startswith("[") else "[%s]" % nm
                emap[key] = url
        return emap

    def _extract_duration(self, archive):
        """从动态/视频 archive 提取时长。B站 不同接口字段名不一致：
        - 动态 feed 的 major.archive 常用 `duration`（秒，数字或字符串）
        - 视频列表接口（arc/search）常用 `length`
        - 个别接口直接给格式化好的 `duration_text`（如 "3:21"）
        统一返回原始值（交给前端 formatDuration 处理）。"""
        if not isinstance(archive, dict):
            return 0
        for key in ("duration", "length", "duration_text"):
            val = archive.get(key)
            if val not in (None, "", 0, "0"):
                return val
        return 0

    def _find_archive_in_tree(self, node):
        """在动态 JSON 树里递归查找第一个含有效 bvid 的 archive 字典。"""
        if isinstance(node, dict):
            if node.get("bvid"):
                return node
            for v in node.values():
                r = self._find_archive_in_tree(v)
                if r:
                    return r
        elif isinstance(node, list):
            for v in node:
                r = self._find_archive_in_tree(v)
                if r:
                    return r
        return None

    @staticmethod
    def _is_pinned(modules):
        """判断动态是否为置顶。

        B站 space 动态列表把置顶项放在首条，并在 modules.module_tag 里写置顶标记；
        module_tag 可能是字符串或对象，这里统一判断；取不到一律按非置顶处理
        （不能因为字段缺失把普通动态标成置顶）。
        """
        tag = (modules or {}).get("module_tag")
        if not tag:
            return False
        if isinstance(tag, str):
            return "置顶" in tag
        if isinstance(tag, dict):
            for key in ("text", "type", "name"):
                val = tag.get(key)
                if isinstance(val, str) and "置顶" in val:
                    return True
        return False

    def _parse_dynamic(self, item, host_mid=None):
        """解析单条动态，提取类型、文字、图片、BV号等。

        host_mid: 可选，宿主UP的UID。非空时触发转发检测：若 DYNAMIC_TYPE_AV 的
                  module_author.mid ≠ host_mid，说明该视频由其他UP投稿、被宿主转发，
                  应标记为"转发"而非"投稿视频"。
        """
        try:
            dtype = item.get("type") or ""
            did = item.get("id_str") or ""
            modules = item.get("modules") or {}
            # 转发判定已移到下方 if/elif 链首位（is_forward）：凡带 orig 子动态一律按转发解析，
            # 兼容 B站 偶发把"转发视频"的 type 标成 DYNAMIC_TYPE_AV 的异常（仍带 orig）。
            mod_author = modules.get("module_author") or {}
            mod_dynamic = modules.get("module_dynamic") or {}

            # 提取文字（兼容纯表情动态：text 为空时从 rich_text_nodes 拼装）
            desc = mod_dynamic.get("desc")
            desc_text = self._extract_text_from_desc(desc)
            text_parts = [desc_text] if desc_text else []

            major = mod_dynamic.get("major") or {}
            major_type = major.get("type", "")

            result = {
                "id": did,
                "type": "",
                "type_label": "未知",
                "text": "\n".join(text_parts).strip(),
                "images": [],
                "bvid": "",
                "title": "",
                "cover": "",
                "timestamp": mod_author.get("pub_ts", 0),
                "time_str": "",
                "dyn_video_type": "",
                "charge_only": False,
                # 置顶标记：B站 在 modules.module_tag.text 里给置顶动态写「置顶」，
                # 非置顶动态没有这个 key（或为空）。前端据此画置顶角标。
                "pinned": self._is_pinned(modules),
                # [表情名] -> icon_url 映射，前端据此把占位符渲染成表情图片
                "emoji_map": self._extract_emoji_map(desc),
            }

            # ---- 转发动态（优先判定：B站 偶发把"转发视频"的 type 标成 DYNAMIC_TYPE_AV，但仍带 orig）----
            is_forward = dtype == "DYNAMIC_TYPE_FORWARD" or (
                bool(item.get("orig")) and isinstance(item.get("orig"), dict)
            )
            if is_forward:
                self._parse_forward_body(item, result)
            # ---- 视频动态 ----
            elif dtype == "DYNAMIC_TYPE_AV":
                self._fill_video_dynamic(item, result, mod_author, major, text_parts, host_mid)
            elif dtype == "DYNAMIC_TYPE_LIVE_RCMD" or major_type == "MAJOR_TYPE_LIVE_RCMD":
                self._fill_live_rcmd(major, result)
            elif dtype in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_ARTICLE"):
                self._fill_opus_dynamic(item, result, dtype, major, major_type, desc_text)

            # 转发动态的处理已抽到 _parse_forward_body（见上方 if is_forward 分支调用）

            # 格式化时间（B站API返回的pub_ts可能是字符串，需转int）
            ts = result.get("timestamp", 0)
            if ts:
                try:
                    result["time_str"] = time.strftime(
                        "%Y-%m-%d %H:%M", time.localtime(int(ts))
                    )
                except (ValueError, TypeError, OSError):
                    result["time_str"] = ""
            return result
        except Exception:
            # 动态解析失败不阻塞其他动态的处理，静默跳过
            return None

    def _fill_video_dynamic(self, item, result, mod_author, major, text_parts, host_mid):
        """解析视频动态（DYNAMIC_TYPE_AV）并填充 result。"""
        # 作者UID ≠ 宿主UP的UID → 这是一条被转发的视频
        # （B站 feed API 在 UP 转发时会额外生成一条不带 orig 的 DYNAMIC_TYPE_AV
        #   卡片，module_author.mid 仍是原视频作者而非宿主UP，据此识别转发）
        # 作者UID ≠ 宿主UP的UID → 这是一条被转发的视频
        # （B站 feed API 在 UP 转发时会额外生成一条不带 orig 的 DYNAMIC_TYPE_AV
        #   卡片，module_author.mid 仍是原视频作者而非宿主UP，据此识别转发）
        author_mid = str(mod_author.get("mid", ""))
        if host_mid and author_mid and author_mid != str(host_mid):
            result["type_label"] = "转发"
        else:
            result["type_label"] = "视频"
        result["type"] = "video"
        archive = major.get("archive", {})
        result["bvid"] = archive.get("bvid", "")
        result["title"] = archive.get("title", "")
        result["cover"] = archive.get("cover", "")
        result["duration"] = self._extract_duration(archive)
        result["charge_only"] = self._has_charge_badge(archive) or self._has_charge_badge(item)
        # 区分 动态视频 / 投稿视频（封面右上角角标用）
        result["dyn_video_type"] = self._classify_dyn_video(mod_author.get("pub_action"))
        if archive.get("desc"):
            ad = archive["desc"].strip()
            # 避免视频简介与动态配文/标题重复拼入 dy-text
            if ad and ad not in text_parts:
                text_parts.append(ad)
                result["text"] = "\n".join(text_parts).strip()

    def _fill_live_rcmd(self, major, result):
        """解析直播开播提醒（DYNAMIC_TYPE_LIVE_RCMD）并填充 result。"""
        result["type"] = "live"
        result["type_label"] = "直播"
        info = {}
        try:
            raw = (major.get("live_rcmd") or {}).get("content") or ""
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                info = parsed.get("live_play_info") or {}
            elif isinstance(raw, dict):
                # 少数情况下接口直接给对象而非字符串
                info = (raw.get("live_play_info") or raw)
        except Exception:
            info = {}
        if info:
            result["title"] = str(info.get("title") or "").strip()
            cover = str(info.get("cover") or "")
            if cover.startswith("//"):
                cover = "https:" + cover
            elif cover.startswith("http://"):
                cover = "https://" + cover[len("http://"):]
            result["cover"] = cover
            result["live_room_id"] = info.get("room_id") or 0
            result["live_online"] = info.get("online") or 0
            result["live_area"] = str(info.get("area_name") or "")
            result["live_status"] = info.get("live_status")
        # 直播动态没有 bvid，去重键依赖 dynamic id（已由通用逻辑填好）

    def _fill_opus_dynamic(self, item, result, dtype, major, major_type, desc_text):
        """解析图文/文字/专栏动态（DYNAMIC_TYPE_DRAW/WORD/ARTICLE）并填充 result。"""
        if dtype == "DYNAMIC_TYPE_ARTICLE":
            result["type"] = "article"
            result["type_label"] = "专栏"
        elif dtype == "DYNAMIC_TYPE_DRAW":
            result["type"] = "image"
            result["type_label"] = "图文"
        else:
            result["type"] = "text"
            result["type_label"] = "文字"
        # 充电专属检测：递归搜索 badge.text，同时兼容 feed/space 里只有 basic.is_only_fans
        # 的屏蔽动态（这类没有 badge，旧实现会漏判并当普通内容下载）。
        charge = self._has_charge_badge(item)
        if (item.get("basic") or {}).get("is_only_fans"):
            charge = True
        result["charge_only"] = bool(charge)
        if major_type == "MAJOR_TYPE_OPUS":
            opus = major.get("opus", {})
            for pic in opus.get("pics", []):
                url = pic.get("url") or pic.get("src", "")
                if url:
                    result["images"].append(url)
            # 新版 opus 图文自带独立标题（前端 opus-module-title__text 元素），
            # 有的动态文字/emoji 只写在标题里而 summary/desc 全空，必须单独提取。
            # title 可能是字符串，也可能是 {"text": "..."} 结构，两种都兼容。
            opus_title = opus.get("title")
            if isinstance(opus_title, dict):
                opus_title = opus_title.get("text", "")
            if opus_title and str(opus_title).strip():
                result["title"] = str(opus_title).strip()
            summary = opus.get("summary") or {}
            # opus 的表情节点在 summary.rich_text_nodes，合并进映射
            result["emoji_map"].update(self._extract_emoji_map(summary))
            opus_text = summary.get("text", "") if isinstance(summary, dict) else ""
            if opus_text and opus_text.strip():
                # opus 以 summary 为准；但若与 desc 重复/更短则保留较长的，避免丢字
                if not desc_text or len(opus_text.strip()) > len(desc_text):
                    result["text"] = opus_text.strip()
        elif major_type == "MAJOR_TYPE_DRAW":
            draw = major.get("draw", {})
            for pic in draw.get("items", []):
                url = pic.get("src") or pic.get("url", "")
                if url:
                    result["images"].append(url)
        elif major_type == "MAJOR_TYPE_ARTICLE":
            # 专栏动态：标题/摘要/封面在 major.article 里，旧实现直接落入 else 分支，
            # 下载后只剩提示或空文本。
            art = major.get("article") or {}
            art_title = art.get("title") or ""
            if isinstance(art_title, dict):
                art_title = art_title.get("text", "")
            if str(art_title).strip():
                result["title"] = str(art_title).strip()
            art_desc = art.get("desc") or ""
            if isinstance(art_desc, dict):
                art_desc = art_desc.get("text", "")
            if str(art_desc).strip() and (not desc_text or len(str(art_desc).strip()) > len(desc_text)):
                result["text"] = str(art_desc).strip()
            covers = art.get("covers") or []
            if isinstance(covers, list):
                for c in covers:
                    if isinstance(c, str) and c.strip():
                        result["images"].append(c.strip())
                if result["images"] and not result.get("cover"):
                    result["cover"] = result["images"][0]
        elif major_type == "MAJOR_TYPE_BLOCKED":
            result["charge_only"] = True
            # 充电专属图文/文字动态：未充电用户看不到实际内容，
            # B站 返回屏蔽占位结构（blocked.hint_message 提示文案）。
            # 提取提示文案作为 text，避免前端渲染出空白卡片。
            blocked = major.get("blocked", {})
            hint = blocked.get("hint_message") or ""
            if isinstance(hint, str) and hint.strip():
                if not desc_text or len(hint.strip()) > len(desc_text):
                    result["text"] = hint.strip()
        else:
            # feed/space 对未充电的专属动态：module_dynamic 全空（desc/major 皆 null），
            # 唯一标记是 basic.is_only_fans=true。此时给通用提示文案，避免空白卡片。
            if (item.get("basic") or {}).get("is_only_fans"):
                result["charge_only"] = True
                hint = "专属动态：加入当前UP主的包月充电即可解锁观看"
                if not desc_text or len(hint) > len(desc_text):
                    result["text"] = hint

    def _parse_forward_body(self, item, result):
        """填充转发动态内容（被转发的内容在 item.orig 里）。

        兼容 orig 位于 mod_dynamic.orig 或 item.orig 顶层两种结构；
        orig 解析异常时不影响转发外壳（至少保留转发者评论/标题）。
        """
        result["type"] = "forward"
        result["type_label"] = "转发"
        modules = item.get("modules") or {}
        mod_dynamic = modules.get("module_dynamic") or {}
        # B站 转发的 orig 位置不固定：标准在 mod_dynamic.orig，部分动态(如该 UP 的
        # 转发视频)会把完整 orig 放到 item.orig 顶层。两者兼容，否则取到 None 整段
        # 视频提取/原文拼接全部落空，转发视频只剩转发者评论、无封面。
        orig = mod_dynamic.get("orig") or item.get("orig") or {}
        if not orig:
            return
        try:
            orig_modules = orig.get("modules") or {}
            orig_mod_dynamic = orig_modules.get("module_dynamic") or {}
            orig_desc = orig_mod_dynamic.get("desc") or {}
            # 转发的原动态里的表情也合并进映射
            result["emoji_map"].update(self._extract_emoji_map(orig_desc))
            orig_text = orig_desc.get("text", "")
            if orig_text:
                result["text"] += f"\n\n[转发内容]\n{orig_text}"
            # 提取转发的视频：标准路径取 orig.modules.module_dynamic.major.archive
            orig_major = orig_mod_dynamic.get("major") or {}
            orig_archive = orig_major.get("archive") or {}
            if not orig_archive.get("bvid"):
                # 兜底：整棵 orig 树递归找第一个含 bvid 的 archive
                # （兼容结构异常 / 嵌套转发 / major.type 非标准）
                orig_archive = self._find_archive_in_tree(orig) or {}
            if orig_archive.get("bvid"):
                result["bvid"] = orig_archive["bvid"]
                result["title"] = orig_archive.get("title", "")
                result["cover"] = orig_archive.get("cover", "")
                result["duration"] = self._extract_duration(orig_archive)
                result["type"] = "video"
                # 转发视频保留 type_label="转发"，与转发(文字/图文)统一归类，
                # 避免 TAB 栏出现多余的「视频(转发)」胶囊、且「转发」计数恒为 0。
                result["type_label"] = "转发"
                # 转发的是视频时，也从原动态判定 动态视频/投稿视频（用于命名模板 dynType 分类）
                orig_author = orig_modules.get("module_author") or {}
                result["dyn_video_type"] = self._classify_dyn_video(
                    orig_author.get("pub_action")
                )
            else:
                # 转发的是 OPUS（图文/文字）：提取标题、正文、图片
                orig_major = orig_mod_dynamic.get("major") or {}
                if orig_major.get("type") == "MAJOR_TYPE_OPUS":
                    opus = orig_major.get("opus", {})
                    for pic in opus.get("pics", []):
                        url = pic.get("url") or pic.get("src", "")
                        if url:
                            result.setdefault("images", []).append(url)
                    opus_title = opus.get("title")
                    if isinstance(opus_title, dict):
                        opus_title = opus_title.get("text", "")
                    if opus_title and str(opus_title).strip():
                        result["title"] = str(opus_title).strip()
                    summary = opus.get("summary") or {}
                    result["emoji_map"].update(self._extract_emoji_map(summary))
                    opus_text = summary.get("text", "") if isinstance(summary, dict) else ""
                    if opus_text and opus_text.strip():
                        result["text"] += f"\n\n[转发内容]\n{opus_text.strip()}"
            # 被转发的原动态若属于充电专属/屏蔽动态，转发卡也应按专属处理。
            if ((orig.get("basic") or {}).get("is_only_fans")
                    or orig_major.get("type") == "MAJOR_TYPE_BLOCKED"):
                result["charge_only"] = True
        except Exception:
            # orig 解析异常不影响转发外壳（至少保留转发者评论/标题）
            pass

__all__ = ['DynamicMixin']
