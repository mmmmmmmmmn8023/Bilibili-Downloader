# -*- coding: utf-8 -*-
"""py-gate 的导入检查：确认核心模块可用，可选模块存在才检查。

单独成文件的理由见 py-gate/action.yml 中「导入检查」步骤的注释——嵌在 YAML 的
run 块里做 heredoc，缩进很容易把脚本写坏，而且坏了要等 CI 跑起来才发现。
"""
import importlib.util
import os
import sys

# 本地单机版与服务器版都有的核心模块
CORE = ("server", "bilibili", "db")
# 只有服务器版才有的可选模块，存在才检查
OPTIONAL = ("cloudsync",)


def main():
    # 关键：本脚本放在 .github/actions/py-gate/ 下，直接 `python 该路径` 时
    # sys.path[0] 是脚本所在目录，而不是仓库根目录，find_spec("server") 会失败。
    # （改造前用 `python - <<'PY'` 从 stdin 读，sys.path[0] 为 ""，即当前目录。）
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    present = [m for m in CORE + OPTIONAL if importlib.util.find_spec(m) is not None]
    missing = [m for m in CORE if m not in present]
    if missing:
        print("::error::缺少核心模块: %s（当前目录 %s）" % (", ".join(missing), cwd))
        return 1
    for mod in present:
        __import__(mod)
    print("导入检查通过：%s" % ", ".join(present))
    return 0


if __name__ == "__main__":
    sys.exit(main())
