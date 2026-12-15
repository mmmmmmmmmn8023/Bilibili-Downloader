# -*- coding: utf-8 -*-
"""labels.py - 画质/类型标签与 UP 主名判断（B.1）。

从 blbl/bilibili.py 搬出的纯函数与常量：

  QN_TABLE / QN_LABEL / DASH_QNS   画质代码 → 标签的唯一数据源
  _resolve_quality_label(...)      清晰度 id → 可读标签
  _qn_label_from_play(play_data)   从播放地址数据提取画质标签
  _looks_like_real_name(name)      判断抓来的 UP 主名是否像真实人名
  dyn_folder_type(...)             视频动态 → 命名模板 dynType
  dyn_folder_type_from_dynamic(...) 动态下载时的 dynType

全部不依赖网络/可变全局。bilibili.py 保留 re-import，外部名字不变。
"""

from __future__ import annotations

QN_TABLE = (
    (127, "最高画质"),
    (120, "4K"),
    (116, "1080P60"),
    (112, "1080P+"),
    (80, "1080P"),
    (64, "720P"),
    (32, "480P"),
    (16, "360P"),
)


QN_LABEL = dict(QN_TABLE)


DASH_QNS = [qn for qn, _ in QN_TABLE]


def _looks_like_real_name(name):
    """判断抓来的 UP 主名是否像个人名，滤掉 B 站空模板页的页面文案。

    UID 不存在时 space.bilibili.com 返回的是 200 + 一张空模板页，<title> 内层是
        "的个人空间-个人主页-哔哩哔哩视频"
    名字为空，正则 `^(.*?)的个人空间` 的捕获组就是空串——这是要拦的主要情形。
    但只靠「非空」还不够：不同页面骨架下捕获组可能吃到标签或固定文案，
    所以再挡一次 HTML 结构字符与模板后缀。黑名单刻意只管结构性垃圾，
    不含 bilibili/哔哩哔哩 这类词——真有 UP 主就叫这种名字。
    """
    if not name:
        return False
    name = name.strip()
    if not name:
        return False
    # 真名字不会含 HTML 结构字符；含了说明已经把标签吃进来了
    if any(ch in name for ch in "<>\"'\n\r\t"):
        return False
    # 空模板页的固定后缀整段漏出来
    for kw in ("的个人空间", "个人主页", "meta ", "content="):
        if kw in name:
            return False
    return True


def _resolve_quality_label(play_data, chosen_id):
    """把清晰度 id 解析成可读标签：优先用 B站官方描述(accept_description)，
    其次 QN_LABEL，最后 {id}P 兜底。保证绝不返回空字符串，避免前端画质标签缺失。"""
    if chosen_id:
        _pd = play_data or {}
        aq = _pd.get("accept_quality") or []
        ad = _pd.get("accept_description") or []
        try:
            idx = aq.index(chosen_id)
            if 0 <= idx < len(ad) and ad[idx]:
                return str(ad[idx])
        except Exception:
            pass
        if chosen_id in QN_LABEL:
            return QN_LABEL[chosen_id]
        return f"{chosen_id}P"
    return ""


def _qn_label_from_play(play_data):
    """从播放地址数据里提取清晰度标签（用于任务面板显示）。"""
    if "dash" in play_data:
        _videos = play_data["dash"].get("video", [])
        if _videos:
            _vid = max(_videos, key=lambda x: x.get("id", 0))
            return _resolve_quality_label(play_data, _vid.get("id", 0))
    elif "durl" in play_data:
        # FLV/durl 分支：优先按官方描述解析实际画质，其次按 qn 查表，兜底 FLV
        _q = play_data.get("qn")
        if _q is None:
            _durls = play_data.get("durl") or []
            if _durls:
                _q = _durls[0].get("qn")
        label = _resolve_quality_label(play_data, _q) if _q is not None else ""
        return label or QN_LABEL.get(_q, "FLV")
    return ""


def dyn_folder_type(dyn_video_type):
    """视频动态 -> 命名模板 dynType 取值。

    - '投稿视频'（投稿了视频的动态）归为 '普通视频'，与【投稿视频】Tab 下载保持一致；
    - '动态视频' / 其它（含无法判定）归为 '动态视频'。
    这样「普通视频」动态就不会被误放进「动态视频」文件夹。
    """
    return "普通视频" if dyn_video_type == "投稿视频" else "动态视频"


def dyn_folder_type_from_dynamic(dyn):
    """动态视频下载时 folder 模板 dynType 取值。
    - 充电专属 → 充电专属
    - 转发视频（type_label=='转发'）→ 转发
    - 投稿视频 → 普通视频
    - 动态视频 / 其它 → 动态视频"""
    dyn = dyn or {}
    if dyn.get("charge_only"):
        return "充电专属"
    if dyn.get("type_label") == "转发":
        return "转发"
    return dyn_folder_type(dyn.get("dyn_video_type", ""))


__all__ = ["QN_TABLE", "QN_LABEL", "DASH_QNS", "_resolve_quality_label",
           "_qn_label_from_play", "_looks_like_real_name",
           "dyn_folder_type", "dyn_folder_type_from_dynamic"]
