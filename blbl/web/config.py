# -*- coding: utf-8 -*-
"""config.py - 配置读写与备份导入导出 的 HTTP 接口 mixin。

方法体内直接引用 server.py 的模块级名字，由 server.py 末尾调用 bind(globals())
注入本模块全局（与 server.py 共享同一批对象）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from urllib.parse import urlparse

from ..core.bindutil import bind_namespace
from ..core.util import BACKUP_CONFIG_KEYS
from ..bili import author_dir as _author_dir
from .. import liverecord as _liverecord


_QN_ALLOWED = frozenset({127, 120, 116, 112, 80, 64, 32, 16})
_DL_INT_RULES = (
    ("max_duration", 0, 1000000, "时长上限"),
    ("download_threads", 1, 8, "下载线程"),
    ("max_concurrent", 1, 8, "并发任务"),
    ("max_pages", 0, 10000, "分P上限"),
    ("speed_limit", 0, 10 * 1024 * 1024, "下载限速"),
)


def _as_bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _normalize_live_patch(mapping):
    """把 patch 里的 live_* 键归一化到合法布尔/整数范围（只处理出现的键）。"""
    keys = [k for k in (mapping or {}) if k in _liverecord.DEFAULT_CONFIG]
    if not keys:
        return mapping
    norm = _liverecord.normalize_config({k: mapping[k] for k in keys})
    for k in keys:
        mapping[k] = norm[k]
    return mapping


def _normalize_auto_patch(mapping, strict=True):
    """自动监控写侧布尔/数值收敛。strict 时非法值返回错误字段。"""
    if "auto_schedule_enabled" in mapping:
        mapping["auto_schedule_enabled"] = _as_bool(mapping.get("auto_schedule_enabled"))
    if "auto_interval" in mapping:
        try:
            v = int(mapping.get("auto_interval"))
        except (TypeError, ValueError):
            if strict:
                return "自动检查间隔必须是整数秒"
            v = 1800
        if v < 300 or v > 86400:
            if strict:
                return "自动检查间隔需在 300~86400 秒之间"
            v = max(300, min(86400, v))
        mapping["auto_interval"] = v
    if "auto_cooldown_minutes" in mapping:
        try:
            cd = int(mapping.get("auto_cooldown_minutes"))
        except (TypeError, ValueError):
            if strict:
                return "风控冷却必须是整数分钟"
            cd = 30
        if cd < 0 or cd > 10080:
            if strict:
                return "风控冷却需在 0~10080 分钟之间"
            cd = max(0, min(10080, cd))
        mapping["auto_cooldown_minutes"] = cd
    _normalize_live_patch(mapping)
    return None


def _valid_auto_batch_limit(value):
    """每轮最多提交数：1~50 的整数；非法返回 None。"""
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not v.is_integer() or v < 1 or v > 50:
        return None
    return int(v)


def _clean_download_settings(mapping):
    """校验并规范化下载设置（只处理出现的键）。返回 (cleaned, [(key, msg), ...])。"""
    out = dict(mapping or {})
    errors = []
    for k, lo, hi, label in _DL_INT_RULES:
        if k not in out:
            continue
        try:
            iv = int(out[k])
        except (TypeError, ValueError):
            errors.append((k, f"{label}必须是整数"))
            out.pop(k, None)
            continue
        if iv < lo or iv > hi:
            errors.append((k, f"{label}需在 {lo}~{hi} 之间"))
            out.pop(k, None)
            continue
        out[k] = iv
    if "qn" in out:
        try:
            qv = int(out["qn"])
        except (TypeError, ValueError):
            errors.append(("qn", "画质代码必须是整数"))
            out.pop("qn", None)
        else:
            if qv not in _QN_ALLOWED:
                errors.append(("qn", "不支持的画质代码"))
                out.pop("qn", None)
            else:
                out["qn"] = qv
    if "proxy" in out:
        pv = str(out.get("proxy") or "").strip()
        if pv:
            pu = urlparse(pv)
            if pu.scheme not in ("http", "https") or not pu.hostname:
                errors.append(("proxy", "HTTP 代理需以 http:// 或 https:// 开头"))
                out.pop("proxy", None)
            else:
                out["proxy"] = pv
        else:
            out["proxy"] = ""
    for k, label in (("folder_template", "文件夹结构"), ("file_template", "文件命名")):
        if k not in out:
            continue
        v = str(out.get(k) or "").strip()
        if len(v) > 300 or "\x00" in v:
            errors.append((k, f"{label}不能超过 300 字符或包含非法字符"))
            out.pop(k, None)
        else:
            out[k] = v
    if "download_target" in out:
        tv = str(out.get("download_target") or "server").strip().lower()
        if tv not in ("server", "local"):
            errors.append(("download_target", "下载去向必须是 server 或 local"))
            out.pop("download_target", None)
        else:
            out["download_target"] = tv
    return out, errors

_NAMES = ('DEFAULT_DOWNLOAD_TYPES', 'STATE', '_CONFIG_CACHE', '_CONFIG_CACHE_LOCK', '_CONFIG_VER', '_CONFIG_WRITABLE_KEYS', '_auto_resume', '_bump_config_version', '_sanitize_auto_uids', 'bilibili', 'db', 'json', 'load_config', 'os', 'start_auto_scheduler', 'stop_auto_scheduler', 'time', 'validate_download_dir')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


class ConfigMixin:
    """配置读写与备份导入导出 的 HTTP 接口（混入 Handler）。"""

    def _api_backup_export(self, params=None):
        """导出设置备份：下载设置 + 网盘同步设置 + B站登录态 + 下载记录。

        返回 JSON，前端下载成文件。下载记录可按 include_history 控制（可能很大）。
        B站登录态（SESSDATA / bili_jct）明文导出 —— 这是「用户自己的备份」，不是下发给前端页面的常规配置，
        请求已过登录鉴权；普通 /api/config 仍然永远不下发明文。
        """
        if not self._require_sync_admin():
            return
        cfg = load_config()
        opts = params if isinstance(params, dict) else {}
        def _qp(name):
            val = opts.get(name)
            if isinstance(val, (list, tuple)):
                val = val[0] if val else ""
            return str(val or "").strip()
        include_history = _qp("include_history").lower()[:1] in ("1", "t", "y")
        try:
            history_limit = max(0, min(100000, int(_qp("history_limit") or 0)))
        except (TypeError, ValueError):
            history_limit = 0

        out = {
            "kind": "bili-downloader-backup",
            "version": 1,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

        # 1) 下载/自动/直播/常用UP 等设置
        app_cfg = {}
        for k in BACKUP_CONFIG_KEYS:
            if k in cfg:
                app_cfg[k] = cfg.get(k)
        out["app_config"] = app_cfg

        # 2) 网盘同步设置
        sync_cfg = {}
        try:
            if STATE.SYNC is not None:
                sync_cfg = dict(STATE.SYNC._load() or {})
        except Exception as e:
            out["sync_error"] = str(e)[:120]
        out["sync_config"] = sync_cfg

        # 3) 百度网盘凭据（应用凭据 + token）——可选，便于整机迁移
        # 路径统一通过 SYNC.credential_path() 解析（数据目录 data/）。
        try:
            for fn, key in ((".baidu_app.json", "baidu_app"),
                            (".blblbdy_token.json", "baidu_token")):
                p = STATE.SYNC.credential_path(fn) if STATE.SYNC is not None else None
                if p and os.path.isfile(p):
                    with open(p, "r", encoding="utf-8") as f:
                        out[key] = json.load(f)
        except Exception as e:
            out["credential_error"] = str(e)[:120]

        # 4) 作者目录映射（UID -> 首次昵称/目录）
        try:
            out["authors"] = _author_dir.export_authors()
        except Exception as e:
            out["authors"] = []
            out["authors_error"] = str(e)[:120]

        # 5) 下载记录（可选）
        if include_history:
            rows = []
            try:
                with db._db_lock:
                    conn = db._connect()
                    try:
                        sql = ("SELECT data_dyid,bvid,title,up_uid,up_name,time,created_at "
                               "FROM downloads ORDER BY id")
                        if history_limit:
                            sql += " LIMIT ?"
                            cur = conn.execute(sql, (history_limit,))
                        else:
                            cur = conn.execute(sql)
                        for r in cur:
                            rows.append({"data_dyid": r[0], "bvid": r[1], "title": r[2],
                                         "up_uid": r[3], "up_name": r[4], "time": r[5],
                                         "created_at": r[6]})
                    finally:
                        conn.close()
            except Exception as e:
                out["history_error"] = str(e)[:120]
            out["history"] = rows
            out["history_count"] = len(rows)

        self._json(out)
    def _api_backup_import(self, data):
        """导入设置备份。只接受 kind=bili-downloader-backup 的文件。"""
        if not self._require_sync_admin():
            return
        try:
            self._create_restore_snapshot()
        except Exception as e:
            self._json({"ok": False, "error": str(e)[:200]}, 500)
            return
        data = dict(data or {})
        payload = data.get("backup")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                self._json({"ok": False, "error": "备份内容不是合法 JSON"}, 400)
                return
        result = self._apply_backup_payload(payload, data)
        self._json(result, 200 if result.get("ok") else 400)

    def _apply_backup_payload(self, payload, options=None):
        """校验并应用备份内容（本地上传导入与百度网盘恢复共用实现）。

        可选项（默认全开）：apply_app / apply_sync / apply_credentials / apply_history。
        导入是「合并 + 覆盖」，不会删除现有记录；下载记录按 (bvid|dyid) 去重插入。
        """
        options = dict(options or {})
        if not isinstance(payload, dict):
            return {"ok": False, "error": "备份内容格式不对"}
        if payload.get("kind") != "bili-downloader-backup":
            return {"ok": False, "error": "不是本应用的备份文件（kind 不符）"}
        version = payload.get("version", 1)
        if not isinstance(version, int) or version < 1 or version > 1:
            return {"ok": False, "error": "不支持的备份版本（version=%s）" % version}
        applied, skipped = [], []
        want_app = options.get("apply_app", True)
        want_sync = options.get("apply_sync", True)
        want_cred = options.get("apply_credentials", True)
        want_hist = options.get("apply_history", True)
        want_authors = options.get("apply_authors", True)

        # 1) 应用设置：只写白名单键，避免备份文件塞入 host/insecure_tls 之外的怪键
        if want_app and isinstance(payload.get("app_config"), dict):
            incoming = {k: v for k, v in payload["app_config"].items()
                        if k in _CONFIG_WRITABLE_KEYS or k in ("sessdata", "bili_jct")}
            incoming, _dl_errs = _clean_download_settings(incoming)
            if "bili_jct" in incoming:
                incoming["bili_jct"] = str(incoming.get("bili_jct") or "").strip()
            for _ek, _em in _dl_errs:
                skipped.append(f"忽略非法 {_ek}（{_em}）")
            # 备份导入同样要过边界校验：不能借备份文件绕过 /api/config 对
            # download_dir / ffmpeg_timeout / 布尔值 / auto_uids 的校验。
            if "download_dir" in incoming:
                _ok_dir, _dir_msg = validate_download_dir(incoming.get("download_dir"))
                if _ok_dir:
                    incoming["download_dir"] = _dir_msg
                else:
                    incoming.pop("download_dir", None)
                    skipped.append(f"忽略非法 download_dir（{_dir_msg}）")
            if "ffmpeg_timeout" in incoming:
                try:
                    _ff = int(incoming.get("ffmpeg_timeout"))
                    if _ff < 60 or _ff > 7200:
                        raise ValueError()
                    incoming["ffmpeg_timeout"] = _ff
                except (TypeError, ValueError):
                    incoming.pop("ffmpeg_timeout", None)
                    skipped.append("忽略非法 ffmpeg_timeout")
            if "insecure_tls" in incoming:
                _it = incoming.get("insecure_tls")
                if isinstance(_it, str):
                    _it = _it.strip().lower() in ("1", "true", "yes", "on")
                else:
                    _it = bool(_it)
                incoming["insecure_tls"] = _it
            if "auto_uids" in incoming:
                incoming["auto_uids"] = _sanitize_auto_uids(incoming.get("auto_uids") or [])
            _normalize_auto_patch(incoming, strict=False)
            if "download_types" in incoming:
                _dt = incoming.get("download_types")
                if (not isinstance(_dt, list)
                        or any((not isinstance(x, str) or x not in DEFAULT_DOWNLOAD_TYPES) for x in _dt)):
                    incoming.pop("download_types", None)
                    skipped.append("忽略非法 download_types")
                else:
                    incoming["download_types"] = list(dict.fromkeys(_dt))
            if "auto_cutoff_date" in incoming:
                _cd = str(incoming.get("auto_cutoff_date") or "").strip()
                if _cd:
                    try:
                        datetime.strptime(_cd, "%Y-%m-%d")
                    except ValueError:
                        incoming.pop("auto_cutoff_date", None)
                        skipped.append("忽略非法 auto_cutoff_date")
                    else:
                        incoming["auto_cutoff_date"] = _cd
                else:
                    incoming["auto_cutoff_date"] = ""
            if "auto_batch_limit" in incoming:
                _bl = _valid_auto_batch_limit(incoming.get("auto_batch_limit"))
                if _bl is None:
                    incoming.pop("auto_batch_limit", None)
                    skipped.append("忽略非法 auto_batch_limit")
                else:
                    incoming["auto_batch_limit"] = _bl
            if incoming:
                ok, _cfg = db.update_config(lambda c: dict(c, **incoming))
                if ok:
                    _bump_config_version()
                    if "insecure_tls" in incoming:
                        bilibili.VERIFY_SSL = not _cfg.get("insecure_tls", False)
                    if "proxy" in incoming:
                        bilibili.set_proxy(_cfg.get("proxy", ""))
                    applied.append(f"设置 {len(incoming)} 项")
                    # 与 /api/config 一致：导入的配置把录播总开关关掉时停掉正在进行的录制
                    if "live_record_enabled" in incoming and not _cfg.get("live_record_enabled"):
                        try:
                            if STATE.LIVEREC is not None:
                                STATE.LIVEREC.stop_all_sessions()
                        except Exception:
                            pass
                    if "auto_interval" in incoming or "auto_schedule_enabled" in incoming:
                        try:
                            stop_auto_scheduler()
                            start_auto_scheduler()
                        except Exception:
                            pass
                    if incoming.get("sessdata"):
                        # 备份恢复了 B站登录态：若此前因登录失效暂停，则自动恢复监控
                        try:
                            _auto_resume()
                        except Exception:
                            pass
                    if "live_record_enabled" in incoming and _cfg.get("live_record_enabled"):
                        try:
                            if STATE.LIVEREC is not None:
                                STATE.LIVEREC.poll_now()
                        except Exception:
                            pass
                else:
                    skipped.append("设置写入失败")
            dropped = set(payload["app_config"]) - set(incoming)
            if dropped:
                skipped.append(f"忽略非白名单键 {len(dropped)} 个")

        # 2) 网盘同步设置
        if want_sync and isinstance(payload.get("sync_config"), dict) and STATE.SYNC is not None:
            try:
                r = STATE.SYNC.update_config(payload["sync_config"])
                if r.get("ok"):
                    applied.append("网盘同步设置")
                else:
                    skipped.append("网盘同步设置失败")
            except Exception as e:
                skipped.append(f"网盘同步设置异常:{str(e)[:80]}")

        # 3) 百度网盘凭据
        if want_cred and (payload.get("baidu_app") or payload.get("baidu_token")):
            for key, fn in (("baidu_app", ".baidu_app.json"),
                            ("baidu_token", ".blblbdy_token.json")):
                blob = payload.get(key)
                if not isinstance(blob, dict):
                    continue
                try:
                    # 导入一律写到数据目录 data/
                    if STATE.SYNC is not None:
                        d = STATE.SYNC.credential_dir()
                        p = os.path.join(d, fn)
                    else:
                        # config.py 位于 blbl/web/，程序根目录是上三层
                        p = os.path.join(os.path.dirname(os.path.dirname(
                            os.path.dirname(os.path.abspath(__file__)))), fn)
                    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
                    with open(p, "w", encoding="utf-8") as f:
                        json.dump(blob, f, ensure_ascii=False, indent=1)
                    os.chmod(p, 0o600)
                    applied.append(f"凭据 {key}")
                except Exception as e:
                    skipped.append(f"凭据 {key} 写入失败:{str(e)[:80]}")

        # 4) 下载记录：去重插入
        if want_hist and isinstance(payload.get("history"), list):
            try:
                items = [x for x in payload["history"] if isinstance(x, dict)]
                added, dup = db.add_history_many(items)
                applied.append(f"下载记录 +{added}（跳过重复 {dup}）")
            except Exception as e:
                skipped.append(f"下载记录导入失败:{str(e)[:80]}")

        # 5) 作者目录映射：按 uid upsert；旧备份没有 authors 字段时直接跳过
        if want_authors and "authors" in payload:
            if isinstance(payload.get("authors"), list):
                try:
                    r = _author_dir.restore_authors(payload["authors"])
                    applied.append("作者目录 %d 条（跳过 %d）" % (
                        r.get("applied", 0), r.get("skipped", 0)))
                except Exception as e:
                    skipped.append(f"作者目录导入失败:{str(e)[:80]}")
            else:
                skipped.append("忽略非法 authors")

        return {"ok": True, "applied": applied, "skipped": skipped,
                "history_total": db.count_history("default")}

    def _create_restore_snapshot(self):
        """恢复备份前通过 SQLite 在线备份当前数据库；返回快照路径或空串。"""
        try:
            snap_dir = os.path.join(os.path.dirname(db.DB_PATH), "restore_snapshots")
            os.makedirs(snap_dir, exist_ok=True)
            name = "bili_history-before-restore-%s.db" % time.strftime("%Y%m%d-%H%M%S")
            dst_path = os.path.join(snap_dir, name)
            with db._db_lock:
                src = db._connect()
                dst = sqlite3.connect(dst_path)
                try:
                    src.backup(dst)
                finally:
                    dst.close(); src.close()
            os.chmod(dst_path, 0o600)
            files = sorted(os.path.join(snap_dir, x) for x in os.listdir(snap_dir) if x.endswith(".db"))
            for old in files[:-5]:
                try:
                    os.remove(old)
                except OSError:
                    pass
            return dst_path
        except Exception as e:
            raise RuntimeError("创建恢复前快照失败：%s" % str(e)[:160])

    def _api_get_config(self, params):
        """返回配置。**B站登录态（SESSDATA / bili_jct）与访问令牌永远不出现明文**，
        只给 has_sessdata / has_bili_jct。

        前端不持有登录态，所有 B站请求由后端从配置读取。

        结果做内存缓存：读一次配置要开 SQLite 连接 + 读 30 行 + 逐行 json.loads
        （实测 0.62ms）。前端每次打开设置类弹窗都会调这个接口，而配置绝大多数
        时间不变。用版本号失效：任何写配置的路径都会调 _bump_config_version()。
        """
        with _CONFIG_CACHE_LOCK:
            _ver = _CONFIG_VER[0]
            cached = _CONFIG_CACHE["data"]
            if cached is not None and _CONFIG_CACHE["ver"] == _ver:
                self._json(cached)
                return
            cached_ver = _ver

        config = load_config()
        cfg_out = dict(config)
        raw = cfg_out.pop("sessdata", "") or ""
        raw_jct = cfg_out.pop("bili_jct", "") or ""
        cfg_out.pop("access_token", None)
        # 登录凭据绝不下发（P0）：固定盐派生令牌可被算出，等于把登录门送给任何
        # 能读 /api/config 的人；前端也不需要这两个键。
        cfg_out.pop("login_password", None)
        cfg_out.pop("login_user", None)
        cfg_out["has_sessdata"] = bool(raw)
        cfg_out["has_bili_jct"] = bool(raw_jct)
        if cfg_out.get("download_target") not in ("server", "local"):
            cfg_out["download_target"] = "server"
        # `host` 曾经是「库内 0.0.0.0、实际却监听 127.0.0.1」的误导源：真正生效的是
        # 环境变量 BIND_HOST（见 main()），而 host 又不在可写键里，界面上怎么改都不生效。
        # 这里下发**实际生效值**，另给两个字段说明来源与是否可写，避免再被误读。
        cfg_out["host"] = STATE.EFFECTIVE_HOST or cfg_out.get("host") or "127.0.0.1"
        cfg_out["host_effective"] = cfg_out["host"]
        cfg_out["host_writable"] = False
        cfg_out["host_source"] = ("env:BIND_HOST" if STATE.EFFECTIVE_HOST_FROM_ENV
                                  else "config:host")
        # 回填缓存：用读之前记下的版本号，若期间有写入则这份缓存自然会失效
        try:
            with _CONFIG_CACHE_LOCK:
                _CONFIG_CACHE["data"] = cfg_out
                _CONFIG_CACHE["ver"] = cached_ver
        except Exception:
            pass
        self._json(cfg_out)
    def _api_save_config(self, data):
        data = dict(data or {})
        # 键白名单：以前是 config.update(data) 全盘合并，任何键都能写进去，
        # 于是 host / download_dir / proxy 这类「能改服务行为」的键也变成了可写
        # （CSRF 演示过：跨站一个 text/plain 请求就能把 download_dir 改成任意路径）。
        # 这里只放行前端「设置」页真正会改的键；未知键直接丢弃。
        # 登录态（sessdata / bili_jct）只由扫码登录与备份恢复写入，不在白名单内。
        _allowed = _CONFIG_WRITABLE_KEYS
        dropped = [k for k in data if k not in _allowed]
        if dropped:
            data = {k: v for k, v in data.items() if k in _allowed}
        # 下载设置的数值/画质/代理/模板也过边界校验：后端不能只依赖前端 clamp，
        # 否则脚本或旧客户端可写入字符串/越界值，下载时 int() 报错或线程异常。
        data, _dl_errs = _clean_download_settings(data)
        if _dl_errs:
            _ek, _em = _dl_errs[0]
            self._json({"error": _em, "field": _ek}, 400)
            return
        # 不参与热更新、或只允许服务端/环境决定的键，单独拦掉
        data.pop("access_token", None)
        _err = _normalize_auto_patch(data, strict=True)
        if _err:
            self._json({"error": _err}, 400)
            return
        # 下载目录必须过边界校验：空串=默认目录；非空必须落在允许的根目录之内。
        # 以前这里只判断「键在不在白名单」，值可以是任意路径（实测可直接写成
        # /etc/nginx），等于给登录者一个任意目录写入能力。
        if "download_dir" in data:
            ok_dir, dir_msg = validate_download_dir(data.get("download_dir"))
            if not ok_dir:
                self._json({"error": dir_msg, "field": "download_dir"}, 400)
                return
            data["download_dir"] = dir_msg
        # ffmpeg 超时：非数字/越界一律拒掉，而不是静默钳到默认值——
        # 用户填错时应当立刻看到错误，否则会以为设置生效了。
        if "ffmpeg_timeout" in data:
            try:
                _ff = int(data.get("ffmpeg_timeout"))
            except (TypeError, ValueError):
                self._json({"error": "ffmpeg 超时必须是整数秒", "field": "ffmpeg_timeout"}, 400)
                return
            if _ff < 60 or _ff > 7200:
                self._json({"error": "ffmpeg 超时需在 60~7200 秒之间", "field": "ffmpeg_timeout"}, 400)
                return
            data["ffmpeg_timeout"] = _ff
        # TLS 校验开关做布尔归一：前端/脚本可能传 "false"/"0"/"off"，
        # 而 bool("false") 是 True —— 不收敛就会把「关闭校验」当成「开启校验」的反面。
        if "insecure_tls" in data:
            _it = data.get("insecure_tls")
            if isinstance(_it, str):
                _it = _it.strip().lower() in ("1", "true", "yes", "on")
            else:
                _it = bool(_it)
            data["insecure_tls"] = _it
        # 监控列表在写入侧也清洗一遍：读取侧虽然会清洗，但直接调 /api/config 的脚本
        # 能往库里塞非法 UID / 畸形字典，导致列表渲染异常或反复无效请求。
        if "auto_uids" in data:
            data["auto_uids"] = _sanitize_auto_uids(data.get("auto_uids") or [])
        if "download_types" in data:
            _dt = data.get("download_types")
            if not isinstance(_dt, list):
                self._json({"error": "下载类型必须是列表", "field": "download_types"}, 400)
                return
            _bad = [x for x in _dt if (not isinstance(x, str) or x not in DEFAULT_DOWNLOAD_TYPES)]
            if _bad:
                self._json({"error": "包含不支持的下载类型: %s" % ", ".join(map(str, _bad[:5])),
                            "field": "download_types"}, 400)
                return
            data["download_types"] = list(dict.fromkeys(_dt))
        if "auto_cutoff_date" in data:
            _cd = str(data.get("auto_cutoff_date") or "").strip()
            if _cd:
                try:
                    datetime.strptime(_cd, "%Y-%m-%d")
                except ValueError:
                    self._json({"error": "起始日期格式应为 YYYY-MM-DD", "field": "auto_cutoff_date"}, 400)
                    return
            data["auto_cutoff_date"] = _cd
        if "auto_batch_limit" in data:
            _bl = _valid_auto_batch_limit(data.get("auto_batch_limit"))
            if _bl is None:
                self._json({"error": "每轮最多提交必须为 1~50 的整数", "field": "auto_batch_limit"}, 400)
                return
            data["auto_batch_limit"] = _bl
        # 读-改-写放在 db 的同一把文件锁内：并发保存不再互相覆盖
        def _apply(cfg):
            cfg.update(data)
            return cfg
        ok, config = db.update_config(_apply)
        if not ok:
            self._json({"error": "保存配置失败：数据库写入异常，请稍后重试"}, 500)
            return
        _bump_config_version()
        # 若涉及 TLS 校验开关，立即同步到运行中的 API 客户端
        if "insecure_tls" in data:
            bilibili.VERIFY_SSL = not config.get("insecure_tls", False)
        # 代理热更新：所有后续构造的 BilibiliAPI 立即使用新值
        if "proxy" in data:
            bilibili.set_proxy(config.get("proxy", ""))
        # 如果保存的配置涉及定时检查，重建调度器
        if "auto_interval" in data or "auto_schedule_enabled" in data:
            stop_auto_scheduler()
            start_auto_scheduler()
        # 严格模式：通过 /api/config 把录播总开关关掉时，同样停掉进行中的录制
        if "live_record_enabled" in data and not config.get("live_record_enabled"):
            try:
                if STATE.LIVEREC is not None:
                    STATE.LIVEREC.stop_all_sessions()
            except Exception:
                pass
        self._json({"ok": True, "has_sessdata": bool(config.get("sessdata")),
                    "dropped_keys": dropped})
