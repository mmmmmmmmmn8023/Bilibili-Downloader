# -*- coding: utf-8 -*-
"""routes.py - HTTP 路由表。

集中成两张表：路径 -> Handler 方法名。新增接口 = 加一行，
路由用字符串反射调用（getattr(self, name)），因此**方法名不能随意改**。

从 server.py 的「路由表」区段原样搬来，未改任何条目。
"""

# GET 路由表
GET_ROUTES = {
    "/api/health": "_api_health",
    "/api/overview": "_api_overview",
    "/api/me": "_api_me",
    "/api/search": "_api_search",
    "/api/videos": "_api_videos",
    "/api/dynamics": "_api_dynamics",
    "/api/status": "_api_status",
    "/api/history": "_api_history",
    "/api/history/keys": "_api_history_keys",
    "/api/config": "_api_get_config",
    "/api/check_cookie": "_api_check_cookie",
    "/api/up_card": "_api_up_card",
    "/api/self": "_api_self",
    "/api/watchlater": "_api_watchlater",
    "/api/favorites": "_api_favorites",
    "/api/video_pages": "_api_video_pages",
    "/api/video_page_counts": "_api_video_page_counts",
    "/api/video_infos": "_api_video_infos",
    "/api/resolve_links": "_api_resolve_links",
    "/api/auto/log": "_api_auto_log",
    "/api/auto/log/export": "_api_auto_log_export",
    "/api/logs/download": "_api_logs_download",
    "/api/image": "_api_image",
    "/api/local_dl": "_api_local_dl",
    "/api/qr/status": "_api_qr_status",
    "/api/sync/status": "_api_sync_status",
    "/api/sync/log": "_api_sync_log",
    "/api/sync/log/export": "_api_sync_log_export",
    "/api/sync/auth_url": "_api_sync_auth_url",
    "/api/backup/export": "_api_backup_export",
    "/api/live/status": "_api_live_status",
    "/api/live/log": "_api_live_log",
}

# POST 路由表
POST_ROUTES = {
    "/api/login": "_api_login",
    "/api/change_password": "_api_change_password",
    "/api/logout": "_api_logout",
    "/api/download/video": "_api_download_video",
    "/api/download/dynamic": "_api_download_dynamic",
    "/api/local_dl/prepare": "_api_local_dl_prepare",
    "/api/config": "_api_save_config",
    "/api/backup/import": "_api_backup_import",
    "/api/check_cookie": "_api_check_cookie",
    "/api/history/clear": "_api_clear_history",
    "/api/history/remove": "_api_history_remove",
    "/api/watchlater/remove": "_api_watchlater_remove",
    "/api/favorites/remove": "_api_favorites_remove",
    "/api/auto/check": "_api_auto_check",
    "/api/auto/status": "_api_auto_status",
    "/api/download/cancel": "_api_cancel_task",
    "/api/download/retry": "_api_retry_task",
    "/api/tasks/clear": "_api_clear_tasks",
    "/api/tasks/remove": "_api_remove_task",
    "/api/live/start": "_api_live_start",
    "/api/live/stop": "_api_live_stop",
    "/api/live/config": "_api_live_config",
    "/api/qr/generate": "_api_qr_generate",
    "/api/qr/poll": "_api_qr_poll",
    "/api/sync/config": "_api_sync_config",
    "/api/sync/scan": "_api_sync_scan",
    "/api/sync/backup_now": "_api_sync_backup_now",
    "/api/sync/restore_backup": "_api_sync_restore_backup",
    "/api/sync/auth_code": "_api_sync_auth_code",
    "/api/sync/reset_failed": "_api_sync_reset_failed",
    "/api/sync/reset_auth": "_api_sync_reset_auth",
}
