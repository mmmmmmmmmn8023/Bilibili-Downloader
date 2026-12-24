# -*- coding: utf-8 -*-
"""sync.py - 云端同步（百度网盘）的 HTTP 接口 mixin。

从 server.py 的 Handler 搬出的 11 个方法（90 行）：
  _require_sync_admin / _api_sync_status / _api_sync_log / _api_sync_log_export /
  _api_sync_config / _api_sync_scan / _api_sync_auth_url / _log_sync_auth_reason /
  _api_sync_auth_code / _api_sync_reset_failed / _api_sync_reset_auth

依赖注入：这些方法体直接引用 server.py 模块级的名字（STATE、_logger 等）。
若在本模块 import server 会形成循环导入（server 要 import 本模块来拼 Handler）。
因此用 bind() 把当前 server 模块的命名空间注入进来，方法体**一字不改**仍能解析
到同一对象；名字改了会立刻 AttributeError 而不是静默拿错。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

# 方法体直接引用 server.py 模块级的名字（STATE、_logger）。本模块若 import server
# 会循环导入（server 需要 import 本模块拼 Handler）；因此由 server.py 在顶层对象
# 全部定义完后调用 bind(globals())，把这些名字挂进本模块全局，方法体一字不改。
# 绑定发生在模块导入完成后、实例化 Handler 之前，运行期没有问题。
_NAMES = ("STATE", "_log_internal_error", "_logger")


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class SyncMixin:
    """云端同步 HTTP 接口。混入 Handler 后提供 /api/sync/* 全部路由。"""

    def _require_sync_admin(self):
        """单用户版：同步接口对已通过令牌门的请求放行。"""
        return True
    def _api_sync_status(self, params=None):
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "enabled": False, "error": "云同步未初始化"}, 503)
            return
        self._json(STATE.SYNC.status())
    def _api_sync_log(self, params):
        """返回 after 之后的新同步日志，供前端实时轮询展示"""
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "logs": [], "last_id": 0, "running": False}, 503)
            return
        try:
            after = int(params.get("after", ["0"])[0])
        except Exception:
            after = 0
        self._json(STATE.SYNC.log_after(after))
    def _api_sync_log_export(self, _payload=None):
        """导出同步日志全文（内存环形缓冲，不是页面当前可见的 300 行）。"""
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        self._json({"ok": True, "text": STATE.SYNC.export_logs()})
    def _api_sync_config(self, data):
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(STATE.SYNC.update_config(data))
    def _api_sync_scan(self, data=None):
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(STATE.SYNC.scan_now())
    def _api_sync_backup_now(self, data=None):
        """立即把设置与下载记录备份到百度网盘（同步执行，文件通常 1~2MB）。"""
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        try:
            res = STATE.SYNC.backup_meta_now()
            self._json(res)
        except Exception as e:
            _log_internal_error("POST", "/api/sync/backup_now", e)
            self._json({"ok": False, "error": "备份失败，详情见服务端日志"}, 500)
    def _api_sync_restore_backup(self, data=None):
        """从百度网盘下载最新设置/记录备份并应用到当前实例（恢复前自动快照）。"""
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        data = dict(data or {})
        try:
            res = STATE.SYNC.download_meta_backup()
            if not res.get("ok"):
                self._json({"ok": False, "error": res.get("error") or "下载网盘备份失败"}, 400)
                return
            payload = res.get("payload") or {}
            snap = self._create_restore_snapshot()
            options = {
                "apply_app": data.get("apply_app", True),
                "apply_sync": data.get("apply_sync", True),
                "apply_credentials": False,
                "apply_history": data.get("apply_history", True),
                "apply_authors": data.get("apply_authors", True),
            }
            out = self._apply_backup_payload(payload, options)
            if out.get("ok"):
                out.update({
                    "source": "baidu",
                    "remote_file": res.get("remote_file") or "",
                    "size": res.get("size") or 0,
                    "exported_at": payload.get("exported_at") or "",
                    "snapshot": snap or "",
                })
                try:
                    STATE.SYNC._log("info", "已从网盘恢复设置/记录备份（导出时间：%s）" % (payload.get("exported_at") or "未知"))
                except Exception:
                    pass
                self._json(out)
            else:
                self._json(out, 400)
        except Exception as e:
            _log_internal_error("POST", "/api/sync/restore_backup", e)
            self._json({"ok": False, "error": "恢复备份失败，详情见服务端日志"}, 500)
    def _api_sync_auth_url(self, params=None):
        if not self._require_sync_admin():
            return
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        # 以前这里不捕获异常，缺凭据时直接 500「服务器内部错误」，
        # 前端只能弹一句没信息量的提示，用户根本不知道该去配 AppKey。
        # 现在把可预期的失败原因原样回给前端（200 + ok:false），
        # 真正的意外异常仍走 500 并记录日志。
        try:
            url = STATE.SYNC.auth_url()
        except RuntimeError as e:
            self._log_sync_auth_reason(e)
            self._json({"ok": False, "error": str(e) or "无法生成授权链接"})
            return
        except Exception as e:
            _log_internal_error("GET", "/api/sync/auth_url", e)
            self._json({"ok": False, "error": "生成授权链接失败，详情见服务端日志"})
            return
        self._json({"ok": True, "url": url,
                    "token_file": STATE.SYNC.token_file(),
                    "authorized": STATE.SYNC.authorized()})
    def _log_sync_auth_reason(self, exc):
        """把授权失败的可读原因同时写进服务日志，便于事后回溯。"""
        try:
            _logger.warning("[云同步] 无法生成授权链接：%s", exc)
        except Exception:
            pass
    def _api_sync_auth_code(self, data):
        if STATE.SYNC is None:
            self._json({"ok": False, "error": "云同步未初始化"}, 503)
            return
        if not self._require_sync_admin():
            return
        self._json(STATE.SYNC.authorize((data or {}).get("code") or ""))
    def _api_sync_reset_failed(self, _payload=None):
        if STATE.SYNC is None:
            self._json({"error": "同步模块未启用"}, 404)
            return
        self._json(STATE.SYNC.reset_failed())
    def _api_sync_reset_auth(self, _payload=None):
        """取消百度网盘授权（删除本地凭据）。

        前端需二次确认：删除后必须重新走一遍 OAuth 授权才能继续同步。
        """
        if STATE.SYNC is None:
            self._json({"error": "同步模块未启用"}, 404)
            return
        if not self._require_sync_admin():
            return
        self._json(STATE.SYNC.reset_auth())


def _install():
    """把 bind() 注入的名字挂到模块全局，使方法体里的裸名可解析。

    放在这里而不是 bind() 里，是为了让「先 import 模块、后 bind」也能生效
    （server.py 底部会先 bind 再 _install，但测试里可能只 import）。
    """
    for k, v in _NS.items():
        globals()[k] = v
