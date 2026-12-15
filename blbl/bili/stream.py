# -*- coding: utf-8 -*-
"""stream.py - BilibiliAPI 的「取视频播放地址（DASH/FLV 多级降级）」mixin（B.3）。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

from .errors import _redact_error_text
from .labels import DASH_QNS, QN_LABEL


class StreamMixin:
    """取视频播放地址（DASH/FLV 多级降级）。"""

    def get_play_url(self, bvid, cid, qn=80):
        """获取视频播放地址。带多级降级，尽量保证能拿到可用流：
           DASH 1080P → DASH 720P → DASH 480P → FLV 480P(单文件兜底)。
           每次请求都检测返回的数据是否真的含可用视频流，全部失败才报错。
        """
        # (fnval, qn, 说明) —— DASH(fnval=16)画质最好但需合并；
        # 最后的 FLV(fnval=1) 单文件无需合并，且风控相对宽松，作为兜底。
        # qn 为用户选择的"期望最高画质"，实际返回受账号等级（大会员等）限制；
        # 按从高到低逐级降级请求，保证拿到账号可达的最高画质且不超过所选上限。
        # fnval=4048 = DASH(16)|4K(64)|HDR(128)|Dolby(256)|DolbyAudio(512)|臻彩(1024)|8K(2048)
        # DASH_QNS 已提升为模块级常量（与 QN_LABEL 同一数据源，见文件开头 QN_TABLE）
        chosen = qn if qn in QN_LABEL else 80
        dash_qns = [q for q in DASH_QNS if q <= chosen] or [16]
        attempts = [(4048, q, f"DASH {QN_LABEL.get(q, q)}") for q in dash_qns]
        # FLV 单文件兜底（无需合并、风控宽松）；画质不超过所选上限（最低 480P）
        flv_qn = min(chosen, 32)
        flv_label = "FLV 480P" if flv_qn >= 32 else f"FLV {QN_LABEL.get(flv_qn, flv_qn)}"
        attempts.append((1, flv_qn, flv_label))
        last_err = None
        for fnval, q, label in attempts:
            try:
                data = self._api_get(
                    "https://api.bilibili.com/x/player/playurl",
                    params={"bvid": bvid, "cid": cid, "qn": q,
                            "fnval": fnval, "fourk": 1},
                    extra_headers={"Referer": "https://www.bilibili.com/"},
                )
                if data.get("code") != 0:
                    last_err = self._friendly_error(data, f"获取播放地址[{label}]")
                    continue
                d = data.get("data") or {}
                # 必须真的含可用流才算成功：空 dash/durl 不能当成功，否则 FLV 兜底永不执行
                dash = d.get("dash")
                durl = d.get("durl")
                has_stream = bool(
                    (dash and (dash.get("video") or dash.get("durl")))
                    or durl
                )
                if has_stream:
                    return d
                last_err = f"接口返回空数据[{label}]（可能是未登录或视频受限）"
            except Exception as e:
                # 原始异常可能含签名 URL（SESSDATA/buvid 等敏感 query），脱敏后再记录
                last_err = _redact_error_text(str(e))
                continue
        raise Exception(
            f"无法获取下载地址：{last_err}。"
            f"请确认：①已设置【有效且未过期】的 SESSDATA；"
            f"②该视频不是大会员/付费专享；③账号未被风控限制。"
        )

__all__ = ['StreamMixin']
