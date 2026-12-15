# -*- coding: utf-8 -*-
"""bindutil.py - mixin 命名空间绑定（缺少名字时立即报错，不再静默跳过）。

web/*.py 与 auto/autodl.py 中的方法体直接引用 server.py 的模块级名字，
由 server.py 在全部顶层对象定义完之后调用 bind(globals()) 注入。

旧写法：
    for name in _NAMES:
        if name in ns:
            g[name] = ns[name]
若某个名字在 server.py 被改名/删除，bind 会静默跳过，直到对应接口
被调用时才抛 NameError（本次修复的 /api/qr/generate 500 就是这种）。

这里改为：除 optional 列表中的名字外，缺失即抛 RuntimeError，
让问题在启动阶段（server 导入时）暴露。
"""

from __future__ import annotations


def bind_namespace(module_globals, names, ns, optional=()):
    """把 ns 里 name 对应的对象挂到 module_globals；缺失且非 optional 就报错。"""
    missing = []
    for name in names:
        if name in ns:
            module_globals[name] = ns[name]
        elif name not in optional:
            missing.append(name)
    if missing:
        raise RuntimeError(
            "mixin 绑定失败：server 命名空间缺少 %s（检查 server.py 顶层定义是否改名/删除）"
            % ", ".join(missing)
        )


__all__ = ["bind_namespace"]
