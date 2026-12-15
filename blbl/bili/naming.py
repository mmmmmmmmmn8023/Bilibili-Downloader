# -*- coding: utf-8 -*-
"""naming.py - 文件名清洗与下载命名模板渲染（B.1）。

从 blbl/bilibili.py 搬出的纯函数（不依赖网络、不碰可变全局）：

  sanitize_filename(name)         清理文件名/目录名，去掉 Windows 非法字符
  render_template(template, vars) 渲染下载命名模板（变量 / 条件替换 / 子目录）

相关常量：_RESERVED_NAMES（Windows 保留设备名，用于 sanitize_filename）。

bilibili.py 保留 re-import（from .bili.naming import ...），
外部 import 路径（blbl.bilibili.sanitize_filename 等）不变。
"""

from __future__ import annotations

import re

_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


def sanitize_filename(name):
    """清理文件名/目录名，去掉 Windows 不允许的字符，避免 [WinError 123]。

    处理范围：
    - 控制字符 0x00-0x1F：含换行 \\n、回车 \\r、制表符 \\t、空字符等。
      这些是不可见字符，但 Windows 路径一律拒绝（图文/动态标题常带 \\n）。
    - 文件名非法字符（半角）：\\ / : * ? " < > |
    - 全角标点（网盘常拒、Windows 允许）：： ？ ＊ ＂ ＇ ＜ ＞ ｜ ＼ ／
    - 额外符号（OneDrive 等会拒）：# % &
    - 全角空格（　）与不间断空格（\\xa0）：部分同步盘按空白处理会异常
    - 每个路径段尾部的 '.' 和空格（Windows 不允许名称以 . 或空格结尾）
    - 保留设备名（CON/PRN/AUX/NUL/COM1..9/LPT1..9）加后缀避免冲突
    """
    name = str(name)
    # 1) 控制字符 + 全角空格/不间断空格 -> 下划线
    name = re.sub(r"[\x00-\x1f\u3000\xa0]", "_", name)
    # 2) 文件名非法字符（半角 + 全角标点 + #%&）-> 下划线
    name = re.sub(r'[\\/:*?"<>|#%&：？＊＂＇＜＞｜＼／]', "_", name)
    # 3) 逐路径段清理尾部 '.'/空格，并防护保留设备名
    out_parts = []
    for p in name.split("/"):
        p = p.rstrip(". ").strip()
        if not p:
            p = "_"
        base = p.split(".")[0].upper()
        if base in _RESERVED_NAMES:
            p = p + "_"
        out_parts.append(p)
    name = "/".join(out_parts)
    return name.strip("/")[:100]  # 限制长度，避免路径太长


def render_template(template, variables):
    """渲染下载命名模板。支持：
    - 裸变量名：avTitle, UpName, bvid, qn, pubdate, pubtime, dynamicId, dynType
    - 条件替换：(:变量名 默认值) —— 变量为空时用默认值（默认值可含/，如 视频/:avTitle）
    - / 或 \\ 作为子文件夹分隔符
    示例：UpName/avTitle → {UpName}/{avTitle}.mp4
    空模板 → 默认「视频/avTitle」
    """
    import re as _re
    if not template or not template.strip():
        template = "视频/avTitle"
    # 变量值（来自B站标题/bvid/UP名等）里可能含 Windows 文件名非法字符：
    # 例如标题「【(G)I-DLE】[M/V] - 'TOMBOY'」里的 "/" 会被误导成子文件夹
    # 分隔符造成多建目录；标题里的 ":" "*" "?" 等虽不造目录，但进入最终文件名
    # 会让 Windows 拒绝创建文件(WinError 123)。故替换进模板前先把值里的这些
    # 字符都换成 "_" —— 与 BilibiliDown 思路一致：变量值层清理完整非法集。
    # 清理范围对齐 sanitize_filename：控制字符 + 全角空格/不间断空格 + 半角非法集
    # + 全角标点（：？＊＂＇＜＞｜＼／）+ # % &（网盘安全命名，避免上传失败）。
    # 模板字面量里的 / \（用户设计的子文件夹结构）不受影响，仍作分隔符。
    def _safe_val(v):
        s = str(v) if v is not None else ""
        s = _re.sub(r"[\x00-\x1f\u3000\xa0]", "_", s)
        s = _re.sub(r'[\\/:*?"<>|#%&：？＊＂＇＜＞｜＼／]', "_", s)
        # 方案二：命名模板变量层把 emoji 替换为字面符号 [emoji]
        # （仅影响进入文件名/目录名的变量值；用户名/收藏夹名目录前缀走 sanitize_filename，不受影响）
        # 注意：心形符号由 U+2764 + U+FE0F 两个码点组成，必须「基础字符 + 跟随修饰符(VS16/ZWJ/肤色)」
        # 整体匹配一次替换为一个 [emoji]，否则变体选择符会被当成第二个 emoji
        s = _re.sub(
            r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2190-\u21FF\u2B00-\u2BFF][\uFE0F\u200D\U0001F3FB-\U0001F3FF]*",
            "[emoji]", s)
        # 清理孤立的变体选择符 / 零宽连接符（前面没有基础 emoji、单独出现的情况）
        s = _re.sub(r"[\uFE0F\u200D]", "", s)
        return s
    # 单遍 re.sub + 单词边界，避免旧循环 replace 导致标题中的变量子串被二次替换
    _token_re = _re.compile(
        r'\(:(\w+)\s+(.+?)\)'                                       # 条件替换 (:var 默认)
        r'|(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])'  # 裸变量名(单词边界)
    )
    def _repl(m):
        if m.group(1):  # 条件替换分支
            var = m.group(1).strip()
            default = m.group(2).strip()
            val = variables.get(var, "")
            # 默认值里的 / 保留（作者设计的子文件夹结构），仅变量实际值做清理
            return _safe_val(val) if val else str(default)
        name = m.group(3)  # 裸变量名分支
        if name in variables:
            return _safe_val(variables[name])
        return name  # 未识别的标识符原样保留
    template = _token_re.sub(_repl, template)
    # 标准化路径分隔符
    template = template.replace("\\", "/").strip("/")
    # 清理每段路径中的非法文件名字符
    parts = template.split("/")
    safe = [sanitize_filename(p) for p in parts if p.strip()]
    return "/".join(safe) if safe else sanitize_filename(variables.get("avTitle", "video"))


__all__ = ["sanitize_filename", "render_template", "_RESERVED_NAMES"]
