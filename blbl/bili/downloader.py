# -*- coding: utf-8 -*-
"""downloader.py - BilibiliAPI 的「视频下载（多P/DASH/FLV/FFmpeg 合并）与动态下载」mixin。

从 blbl/bilibili.py 的 BilibiliAPI 类按功能拆出；方法体保持原样
（仅把可变全局 VERIFY_SSL / FFMPEG_TIMEOUT 改为读写 runtime.RUNTIME）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from .constants import DEFAULT_HEADERS
from .author_dir import resolve_author_name
from .errors import _is_conn_error
from .files import _ensure_disk_space, _valid_video_file
from .ffmpeg import find_ffmpeg, low_priority_cmd
from .labels import _qn_label_from_play, dyn_folder_type_from_dynamic
from .naming import render_template, sanitize_filename
from .runtime import RUNTIME
from .tasks import DownloadCancelled, is_cancelled, update_task


class DownloaderMixin:
    """视频下载（多P/DASH/FLV/FFmpeg 合并）与动态下载。"""

    def download_video(self, bvid, base_dir, task_id=None, qn=None,
                       folder_template=None, file_template=None, extra_vars=None,
                       max_duration=0, num_threads=3, target_page=None,
                       use_stage=True, cache_root=None, max_pages=0):
        """下载视频完整流程，支持多P（分P）视频。

        - target_page=None：下载全部分P，每P一个独立文件（修复"只下第一P"）。
        - target_page=N（1-based）：只下载第 N 集。
        - max_duration：单P超长则跳过；多P时跳过该P，单P时整体跳过；0=不限。
        - max_pages：仅下载前 N 集（1-based 截断）；0=不限。用于自动监控防爆盘
          （如监控的 UP 发长番剧，避免一次性下几十 G）。与 target_page 互斥，
          target_page 优先级更高。
        """
        if is_cancelled(task_id):
            raise DownloadCancelled()
        update_task(task_id, "downloading", 0, "正在获取视频信息...")
        os.makedirs(base_dir, exist_ok=True)

        info = self.get_video_info(bvid)
        title_raw = info.get("title", bvid)
        pic = info.get("pic", "")
        pages, total_pages, is_multi_source = self._dv_plan_pages(
            info, title_raw, target_page, max_pages, max_duration, task_id)
        out_dir, base_name = self._dv_render_out(
            base_dir, title_raw, bvid, qn, info, extra_vars, folder_template, file_template)
        os.makedirs(out_dir, exist_ok=True)

        final_mp4 = os.path.join(out_dir, base_name + ".mp4")
        if _valid_video_file(final_mp4):
            update_task(task_id, "done", 100, f"文件已存在，跳过: {base_name}.mp4")
            return final_mp4
        stage = self._dv_make_stage(use_stage, cache_root, task_id)
        try:
            cover_stage = self._dv_download_cover(pic, out_dir, base_name, stage, task_id)
            downloaded_files = []
            skipped_no_cid = []
            for idx, p in enumerate(pages):
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                final_path, page_no, skipped = self._dv_download_one(
                    bvid, p, idx, total_pages, title_raw, is_multi_source,
                    base_name, out_dir, stage, task_id, qn, num_threads)
                if skipped:
                    skipped_no_cid.append(page_no)
                    continue
                downloaded_files.append(final_path)
            self._dv_assert_outputs(downloaded_files, skipped_no_cid)
            if is_cancelled(task_id):
                raise DownloadCancelled()
            # 封面先留在 stage，视频全部成功后才转正，避免失败/取消时留下孤立封面文件
            if cover_stage and os.path.isfile(cover_stage):
                os.makedirs(out_dir, exist_ok=True)
                shutil.move(cover_stage, os.path.join(out_dir, f"{base_name}_封面.jpg"))
            update_task(task_id, "done", 100,
                        f"下载完成：共 {len(downloaded_files)} 个分P" if total_pages > 1 else "下载完成")
            return downloaded_files[0] if len(downloaded_files) == 1 else downloaded_files
        finally:
            if stage:
                # 只删自己专属的 stage 目录，绝不碰其它并发任务
                shutil.rmtree(stage, ignore_errors=True)

    def _dv_plan_pages(self, info, title_raw, target_page, max_pages, max_duration, task_id):
        """挑出要下载的分P，应用 target_page / max_pages / max_duration 过滤。"""
        pages = info.get("pages") or []
        if not pages:
            pages = [{"page": 1, "cid": info.get("cid"), "part": title_raw,
                      "duration": info.get("duration", 0)}]
        is_multi_source = len(pages) > 1
        if target_page:
            pages = [p for p in pages if p.get("page") == int(target_page)]
            if not pages:
                raise Exception(f"未找到第 {target_page} 集")
        elif max_pages and max_pages > 0:
            pages = pages[:int(max_pages)]
            if not pages:
                raise Exception(f"未找到前 {max_pages} 集内容")
        total_pages = len(pages)
        if max_duration:
            if total_pages == 1:
                dur_sec = int(pages[0].get("duration", 0) or 0)
                if dur_sec / 60 > max_duration:
                    raise Exception(
                        f"视频时长 {int(dur_sec / 60)} 分 {int(dur_sec % 60)} 秒，"
                        f"超过设置上限 {max_duration} 分钟，已自动跳过"
                    )
            else:
                keep = []
                for p in pages:
                    pdur = int(p.get("duration", 0) or 0)
                    if pdur / 60 > max_duration:
                        update_task(task_id, "downloading", 0, f"P{p.get('page')} 时长超上限，跳过")
                    else:
                        keep.append(p)
                pages = keep
                total_pages = len(pages)
                if total_pages == 0:
                    raise Exception(f"所有分P均超过 {max_duration} 分钟上限，已跳过")
        if total_pages == 0:
            raise Exception("没有可下载的分P")
        return pages, total_pages, is_multi_source

    def _dv_render_out(self, base_dir, title_raw, bvid, qn, info, extra_vars, folder_template, file_template):
        """渲染输出目录与基础文件名。"""
        try:
            owner = info.get("owner", {}) or {}
            owner_mid = str(owner.get("mid", "") or "").strip()
            owner_name = str(owner.get("name", "") or "").strip()
            locked_up_name = resolve_author_name(owner_mid, owner_name)
            pubdate_ts = info.get("pubdate", 0)
            template_vars = {
                "avTitle": title_raw,
                "UpName": locked_up_name or owner_name,
                "bvid": bvid,
                "qn": str(qn) if qn else "",
                "uid": owner_mid,
                "dynType": "普通视频",
            }
            if pubdate_ts:
                t = time.localtime(int(pubdate_ts))
                template_vars["pubdate"] = time.strftime("%Y-%m-%d", t)
                template_vars["pubtime"] = time.strftime("%H-%M-%S", t)
            if extra_vars:
                template_vars.update(extra_vars)
            if folder_template == "__FLAT__":
                folder_path = ""
            else:
                folder_path = render_template(folder_template or "视频", template_vars)
            folder_path = folder_path.replace("\\", "/").strip("/")
            file_name = render_template(file_template or "avTitle", template_vars)
            file_name = os.path.basename(file_name.replace("\\", "/").rstrip("/"))
            if not file_name.strip():
                file_name = sanitize_filename(title_raw)
            rel_path = folder_path + "/" + file_name if folder_path else file_name
            out_dir = os.path.join(base_dir, os.path.dirname(rel_path)) if "/" in rel_path else base_dir
            out_dir = os.path.normpath(out_dir)
            base_name = os.path.basename(rel_path) or sanitize_filename(title_raw)
            return out_dir, base_name
        except Exception as e:
            raise Exception(f"命名模板渲染失败：{e}")

    @staticmethod
    def _dv_make_stage(use_stage, cache_root, task_id):
        """创建缓存中转目录；use_stage=False 时返回 None。"""
        if not use_stage:
            return None
        stage_tag = str(task_id) if task_id else uuid.uuid4().hex
        stage = os.path.join(cache_root or tempfile.gettempdir(), "bili_cache", stage_tag)
        os.makedirs(stage, exist_ok=True)
        return stage

    def _dv_download_cover(self, pic, out_dir, base_name, stage, task_id=None):
        """下载封面图（仅一次）；失败忽略。

        stage 模式返回 stage 内的封面路径，由调用方在视频分P全部成功后移入最终目录；
        避免下载中途失败/取消时最终目录留下孤立封面文件。
        """
        if not pic:
            return None
        cover_name = f"{base_name}_封面.jpg"
        try:
            if stage:
                cover_stage = os.path.join(stage, cover_name)
                self._download_file_simple(pic, cover_stage, task_id)
                return cover_stage
            self._download_file_simple(pic, os.path.join(out_dir, cover_name), task_id)
        except DownloadCancelled:
            raise
        except Exception:
            pass
        return None

    def _dv_page_base(self, base_name, title_raw, page_no, part, is_multi_source):
        """多P源给单P文件名追加 _P{n} 与分集标题。"""
        if not is_multi_source:
            return base_name
        suffix = f"_P{page_no}"
        if part and part != title_raw:
            suffix += f"_{sanitize_filename(part)}"
        return base_name + suffix

    def _dv_download_one(self, bvid, p, idx, total_pages, title_raw, is_multi_source,
                         base_name, out_dir, stage, task_id, qn, num_threads):
        """下载单个分P；返回 (最终文件路径或 None, 页码, 是否因缺 cid 跳过)。"""
        page_no = p.get("page", idx + 1)
        cid = p.get("cid")
        if not cid:
            return None, page_no, True
        part = p.get("part", "") or ""
        page_base = self._dv_page_base(base_name, title_raw, page_no, part, is_multi_source)
        final_out_path = os.path.join(out_dir, page_base + ".mp4")
        if _valid_video_file(final_out_path):
            return final_out_path, page_no, False
        p_base = int(100 * idx / total_pages)
        p_span = int(100 / total_pages)
        update_task(task_id, "downloading", p_base, f"正在获取播放地址… [P{page_no}/{total_pages}]")
        play_data = self.get_play_url(bvid, cid, qn=qn)
        qn_label = _qn_label_from_play(play_data)
        update_task(task_id, "downloading", p_base,
                    f"正在下载 P{page_no}/{total_pages}" + (f" {part}" if part else ""),
                    quality=qn_label or None)
        stage_dir = stage if stage else out_dir
        if "dash" in play_data:
            out = self._download_dash(play_data["dash"], stage_dir, page_base, task_id,
                                      num_threads, progress_base=p_base, progress_span=p_span)
        elif "durl" in play_data:
            out = self._download_durl(play_data["durl"], stage_dir, page_base, task_id,
                                      num_threads, progress_base=p_base, progress_span=p_span)
        else:
            raise Exception(f"P{page_no} 无法获取下载地址，可能需要登录B站")
        if stage:
            final_out = os.path.join(out_dir, os.path.basename(out))
            # 保存目录可能被网盘同步的“清理空目录”并发删掉，移入前重建
            os.makedirs(os.path.dirname(final_out), exist_ok=True)
            shutil.move(out, final_out)
            return final_out, page_no, False
        return out, page_no, False

    @staticmethod
    def _dv_assert_outputs(downloaded_files, skipped_no_cid):
        """没有任何分P产出时报错，避免把空结果当成功写历史。"""
        if downloaded_files:
            return
        if skipped_no_cid:
            raise Exception(
                f"没有可下载的分P：{len(skipped_no_cid)} 个分P缺少 cid"
                f"（P{',P'.join(str(n) for n in skipped_no_cid[:5])}"
                f"{' 等' if len(skipped_no_cid) > 5 else ''}），"
                f"视频信息可能不完整，请稍后重试"
            )
        raise Exception("没有下载到任何分P（全部被跳过或已失效），请检查视频是否可访问")

    def _candidate_urls(self, stream):
        """从单个流里收集所有候选下载地址（baseUrl + backupUrl），
        并按可达性排序：upos 节点优先，mcdn 节点垫后。"""
        if not stream:
            return []
        urls = []
        u = stream.get("baseUrl") or stream.get("base_url")
        if u:
            urls.append(u)
        backup = stream.get("backupUrl") or stream.get("backup_url")
        if backup and isinstance(backup, str):
            backup = [backup]
        if isinstance(backup, list):
            for b in backup:
                if b and b not in urls:
                    urls.append(b)
        if len(urls) > 1:
            urls = _sort_cdn_urls(urls)
        return urls

    def _download_dash(self, dash, save_dir, title, task_id, num_threads=3, progress_base=0, progress_span=100):
        """下载 DASH 格式：视频流+音频流分别下载，再用FFmpeg合并。
        progress_base/progress_span：多P时把本P进度映射到整体 0-100 区间。"""
        # 选画质最高的视频流
        videos = dash.get("video", [])
        if not videos:
            raise Exception("没有可用的视频流")
        video_stream = max(videos, key=lambda x: x.get("id", 0))

        # 选码率最高的音频流（原实现恒取第一条=最低码率）
        audios = dash.get("audio", [])
        audio_stream = max(
            audios,
            key=lambda x: int(x.get("bandwidth") or x.get("id") or 0),
        ) if audios else None
        ffmpeg = None
        if audio_stream:
            ffmpeg = find_ffmpeg()
            if not ffmpeg:
                raise Exception("未找到FFmpeg，无法合并音视频流。请确认FFmpeg已安装")

        video_url = self._candidate_urls(video_stream)
        audio_url = self._candidate_urls(audio_stream) if audio_stream else []

        video_path = os.path.join(save_dir, f"{title}_video.m4s")
        audio_path = os.path.join(save_dir, f"{title}_audio.m4s")
        output_path = os.path.join(save_dir, f"{title}.mp4")

        # 如果已下载过，跳过
        if _valid_video_file(output_path):
            update_task(task_id, "downloading", progress_base + progress_span, f"文件已存在: {title}.mp4")
            return output_path

        # 下载视频流（进度映射进本P区间）
        vb = progress_base + progress_span * 0.03
        ve = progress_base + progress_span * 0.50
        update_task(task_id, "downloading", int(vb), f"正在下载视频流: {title}")
        self._download_file(video_url, video_path, task_id, "下载视频流", int(vb), int(ve), num_threads)

        if audio_url:
            ab = progress_base + progress_span * 0.50
            ae = progress_base + progress_span * 0.80
            update_task(task_id, "downloading", int(ab), f"正在下载音频流: {title}")
            self._download_file(audio_url, audio_path, task_id, "下载音频流", int(ab), int(ae), num_threads)

            update_task(task_id, "merging", int(progress_base + progress_span * 0.80), f"正在合并音视频: {title}")
            self._merge_av(ffmpeg, video_path, audio_path, output_path, task_id=task_id)

            # 清理临时文件
            for tmp in (video_path, audio_path):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        else:
            # 没有独立音频流：直接把视频流当成品。
            # 这里必须用 shutil.move 而不是 os.rename：save_dir 在缓存中转模式下是
            # tempfile.gettempdir()（多见于 /tmp，常是 tmpfs 或独立分区），而最终保存
            # 目录在下载盘上 —— 跨文件系统时 os.rename 必抛
            # [Errno 18] Invalid cross-device link，导致所有「无独立音轨」的视频必然失败。
            # shutil.move 内部会先尝试 rename，遇 EXDEV 自动退化为 copy+unlink。
            shutil.move(video_path, output_path)

        update_task(task_id, "downloading", progress_base + progress_span, f"完成: {title}.mp4")
        return output_path

    def _run_ffmpeg_cmd(self, cmd, task_id, log_path=None):
        """运行 ffmpeg（支持取消与超时）。

        以前用 subprocess.run 阻塞到结束：合并阶段点取消完全无效，合并完还会把任务标 done。
        现在每 0.5 秒检查取消标记，命中即终止 ffmpeg 并抛 DownloadCancelled；
        超过 ffmpeg_timeout 同样终止并报错。
        log_path 给定时 stdout/stderr 重定向到该文件并返回 (returncode, b"")；
        否则捕获 stderr 返回 (returncode, bytes)。
        """
        fh = None
        proc = None
        cmd = low_priority_cmd(cmd)
        try:
            if log_path:
                fh = open(log_path, "w")
                proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT)
            else:
                # 不读管道，避免输出过多把管道写满导致进程阻塞
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.time() + RUNTIME.ffmpeg_timeout
            while True:
                rc = proc.poll()
                if rc is not None:
                    return rc, b""
                if is_cancelled(task_id):
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    raise DownloadCancelled()
                if time.time() > deadline:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    raise Exception(f"FFmpeg执行超时（{RUNTIME.ffmpeg_timeout}秒）")
                time.sleep(0.5)
        finally:
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _merge_av(self, ffmpeg, video_path, audio_path, output_path, task_id=None):
        """用FFmpeg合并视频和音频。

        task_id 只用于给 ffmpeg 日志文件起名，避免并发任务互相覆盖。0f54046 引入
        _log_tag 时漏加了这个形参，函数体里直接引用 task_id 会 NameError——
        而 NameError 不在 RETRYABLE_CODES 里，表现成「未知下载错误」直接失败，
        所有需要合并音视频的下载（即几乎所有 DASH 视频）全部下不动。
        """
        # 检查文件是否存在
        if not os.path.isfile(ffmpeg):
            raise Exception("FFmpeg可执行文件不存在，请检查安装路径")
        if not os.path.isfile(video_path):
            raise Exception("视频流文件不存在")
        if not os.path.isfile(audio_path):
            raise Exception("音频流文件不存在")

        # 删除可能存在的旧输出文件
        if os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass

        # FFmpeg 日志文件（用文件重定向代替管道，避免 Windows/沙箱编码问题）
        # 日志名含唯一标识，避免并发任务互相覆盖（无 task_id 时用 uuid）
        _log_tag = "t%s_%s" % (task_id if task_id else "s", uuid.uuid4().hex[:8])
        log_file = os.path.join(os.path.dirname(output_path), "_ffmpeg_%s.log" % _log_tag)

        # 先尝试直接复制流（最快，不重新编码）
        cmd = [ffmpeg, "-y", "-i", video_path, "-i", audio_path,
               "-c:v", "copy", "-c:a", "copy", output_path]
        try:
            rc1, _ = self._run_ffmpeg_cmd(cmd, task_id, log_path=log_file)
        except DownloadCancelled:
            for _p in (output_path, log_file):
                try:
                    os.remove(_p)
                except OSError:
                    pass
            raise
        except Exception as e:
            raise Exception(f"FFmpeg启动失败: {e}")

        if rc1 == 0:
            # 清理日志文件
            try:
                os.remove(log_file)
            except OSError:
                pass
            return

        # 读取第一次失败的日志
        err1 = ""
        try:
            with open(log_file, "r", errors="replace") as f:
                err1 = f.read()[-300:]
        except OSError:
            err1 = "(无法读取日志)"

        # 删除第一次可能产生的部分输出文件
        if os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                pass

        # 直接复制失败，改用 aac 编码音频
        cmd2 = [ffmpeg, "-y", "-i", video_path, "-i", audio_path,
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", output_path]
        try:
            rc2, _ = self._run_ffmpeg_cmd(cmd2, task_id, log_path=log_file)
        except DownloadCancelled:
            for _p in (output_path, log_file):
                try:
                    os.remove(_p)
                except OSError:
                    pass
            raise
        except Exception as e:
            raise Exception(f"FFmpeg启动失败(第二次): {e}")

        if rc2 == 0:
            # 清理日志文件
            try:
                os.remove(log_file)
            except OSError:
                pass
            return

        # 两次都失败，读取错误信息
        err2 = ""
        try:
            with open(log_file, "r", errors="replace") as f:
                err2 = f.read()[-500:]
        except OSError:
            err2 = "(无法读取日志)"
        raise Exception(f"FFmpeg合并失败: {err2}（首次尝试 copy 流也失败: {err1}）")

    def _download_durl(self, durl_list, save_dir, title, task_id, num_threads=3, progress_base=0, progress_span=100):
        """下载旧格式（单文件，不分音视频）。progress_base/progress_span 同 _download_dash。"""
        output_path = os.path.join(save_dir, f"{title}.mp4")
        if _valid_video_file(output_path):
            update_task(task_id, "downloading", progress_base + progress_span, f"文件已存在: {title}.mp4")
            return output_path
        if len(durl_list) == 1:
            urls = self._candidate_urls(durl_list[0])
            self._download_file(urls, output_path, task_id, "下载视频",
                                int(progress_base + progress_span * 0.03),
                                int(progress_base + progress_span * 0.95), num_threads)
        else:
            # 多分段：逐个下载后合并
            seg_paths = []
            for i, seg in enumerate(durl_list):
                seg_path = os.path.join(save_dir, f"{title}_part{i}.mp4")
                urls = self._candidate_urls(seg)
                self._download_file(
                    urls, seg_path, task_id, f"下载第{i+1}段",
                    int(progress_base + progress_span * 0.03),
                    int(progress_base + progress_span * 0.80), num_threads
                )
                seg_paths.append(seg_path)
            # 用FFmpeg合并分段
            ffmpeg = find_ffmpeg()
            if ffmpeg and len(seg_paths) > 1:
                update_task(task_id, "merging", int(progress_base + progress_span * 0.80), "正在合并分段视频")
                cmd = [ffmpeg, "-y", "-i", "concat:" + "|".join(seg_paths), "-c", "copy", output_path]
                _log_durl = os.path.join(save_dir, "_ffmpeg_durl_%s.log" % (task_id or uuid.uuid4().hex[:8]))
                try:
                    _rc, _ = self._run_ffmpeg_cmd(cmd, task_id, log_path=_log_durl)
                    if _rc != 0:
                        _err = ""
                        try:
                            with open(_log_durl, "r", errors="replace") as _f:
                                _err = _f.read()[-500:]
                        except OSError:
                            pass
                        raise RuntimeError(f"分段合并失败(ffmpeg returncode={_rc}): {_err}")
                except DownloadCancelled:
                    for _p in (output_path, _log_durl):
                        try:
                            os.remove(_p)
                        except OSError:
                            pass
                    raise
                finally:
                    try:
                        os.remove(_log_durl)
                    except OSError:
                        pass
                for sp in seg_paths:
                    try:
                        os.remove(sp)
                    except OSError:
                        pass
            elif len(seg_paths) > 1:
                # 无 ffmpeg 时多分段只留第一段是静默丢数据，明确报错
                raise RuntimeError("多分段视频需要 ffmpeg 才能合并（当前未找到 ffmpeg）")
            elif seg_paths:
                # 单分段：直接转正。用 shutil.move 而非 os.rename：
                # ① 目标已存在时 Windows 的 os.rename 会抛 FileExistsError；
                # ② seg 与最终路径虽同在 save_dir，但 save_dir 自身也可能是挂载点边界，
                #    shutil.move 会自己处理 EXDEV。
                shutil.move(seg_paths[0], output_path)
        update_task(task_id, "downloading", progress_base + progress_span, f"完成: {title}.mp4")
        return output_path

    def _download_file(self, url, filepath, task_id, message, start_pct, end_pct, num_threads=3):
        """下载文件，带进度跟踪与多源回退。
        url 可为单个地址或候选地址列表；列表时优先 upos 节点，
        遇到网络层连接/超时错误（curl 7/28）自动换下一个候选源再试。
        """
        candidates = url if isinstance(url, (list, tuple)) else [url]
        if len(candidates) > 1:
            candidates = _sort_cdn_urls(candidates)
        RETRY = 3  # 每个候选源最多重试次数（应对间歇性 HTTP/2 流错误 curl (92) 等）
        last_err = None
        for idx, cur_url in enumerate(candidates, 1):
            for attempt in range(RETRY):
                try:
                    self._download_file_impl(
                        cur_url, filepath, task_id, message,
                        start_pct, end_pct, num_threads, idx, len(candidates),
                    )
                    return
                except Exception as e:
                    last_err = e
                    # 仅网络层连接/超时/传输错误才重试；鉴权/风控/文件类错误直接抛出
                    if not _is_conn_error(e):
                        raise
                    # 连接/传输错误：先同地址重试，用完重试次数再换下一个候选源
                    if task_id:
                        if attempt + 1 < RETRY:
                            update_task(task_id, "downloading", start_pct,
                                        f"{message}（源{idx}/{len(candidates)} 传输中断，重试 {attempt+1}/{RETRY}...）")
                        elif idx < len(candidates):
                            update_task(task_id, "downloading", start_pct,
                                        f"{message}（源{idx}失败，换备用源...）")
        raise Exception(f"{message}失败：下载源连接/传输不稳定，已重试仍失败（{last_err}）")

    def _download_file_impl(self, url, filepath, task_id, message, start_pct, end_pct, num_threads, src_idx, src_total):
        """单地址实际下载（供 _download_file 多源回退调用）。"""
        src_tag = f" [源{src_idx}/{src_total}]" if src_total > 1 else ""
        headers = {**DEFAULT_HEADERS, "Referer": "https://www.bilibili.com/"}
        resp = self.session.get(url, stream=True, headers=headers, timeout=30, verify=RUNTIME.verify_ssl)
        try:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length", 0))

            # 确保输出目录存在（保险，避免并发/子文件夹场景下的 [Errno 2]）
            os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)

            # 空间预检：分包（多线程）时磁盘要能同时容纳全部分段 + 合并产物
            need = total * 2 if (total and num_threads > 1) else total
            _ensure_disk_space(os.path.dirname(filepath) or ".", need, task_id)

            # 小于 5MB 或单线程或限速 → 直接下载（限速时强制单线程）
            if total < 5 * 1024 * 1024 or num_threads <= 1 or (self.speed_limit > 0):
                if self.speed_limit > 0 and num_threads > 1:
                    update_task(task_id, "downloading", 0, "限速模式：已自动切换单线程")
                self._dfl_single_stream(resp, filepath, task_id, message, start_pct, end_pct, src_tag, total)
                return

            # 多线程路径只用响应头，释放初始响应后再各分段自行建连。
            try:
                resp.close()
            except Exception:
                pass
            # === 多线程分段下载 ===
            self._dfl_multipart(url, filepath, headers, task_id, message, start_pct, end_pct, num_threads, src_tag, total)
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def _dfl_single_stream(self, resp, filepath, task_id, message, start_pct, end_pct, src_tag, total):
        """单流下载（小文件 / 单线程 / 限速模式）。"""
        downloaded = 0
        last_update = 0
        # 速度计量
        speed_samples = []
        speed_bytes_done = 0
        speed_sec_start = time.time()
        with open(filepath, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 512):
                f.write(chunk)
                downloaded += len(chunk)
                # 限速：确保每秒不超过 speed_limit KB
                if self.speed_limit > 0:
                    speed_bytes_done += len(chunk)
                    elapsed = time.time() - speed_sec_start
                    if elapsed >= 1.0:
                        speed_bytes_done = 0
                        speed_sec_start = time.time()
                    else:
                        target_bytes = self.speed_limit * 1024 * (elapsed + 0.001)
                        if speed_bytes_done > target_bytes:
                            sleep_time = speed_bytes_done / (self.speed_limit * 1024) - elapsed
                            if sleep_time > 0.001:
                                time.sleep(sleep_time)
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                if task_id and total > 0:
                    now = time.time()
                    if now - last_update > 0.5:
                        ratio = downloaded / total
                        progress = round(start_pct + ratio * (end_pct - start_pct))
                        speed_samples.append((now, downloaded))
                        speed_samples = [(ts, db) for ts, db in speed_samples if now - ts <= 2]
                        speed = 0
                        eta = 0
                        if len(speed_samples) >= 2:
                            first_ts, first_db = speed_samples[0]
                            last_ts, last_db = speed_samples[-1]
                            elapsed_sp = last_ts - first_ts
                            if elapsed_sp > 0:
                                speed = (last_db - first_db) / elapsed_sp
                                remaining = total - downloaded
                                eta = remaining / speed if speed > 0 else 0
                        if speed >= 1048576:
                            speed_str = f"{speed/1048576:.1f} MB/s"
                        elif speed >= 1024:
                            speed_str = f"{speed/1024:.0f} KB/s"
                        elif speed > 0:
                            speed_str = f"{speed:.0f} B/s"
                        else:
                            speed_str = ""
                        msg = f"{message}{src_tag} ({progress}%)"
                        if speed_str:
                            msg += f" {speed_str}"
                            if eta > 0:
                                eta_str = f"{int(eta//60)}分{int(eta%60)}秒" if eta >= 60 else f"{int(eta)}秒"
                                msg += f" 剩余{eta_str}"
                        update_task(task_id, "downloading", progress, msg)
                        last_update = now
        # 落地字节数校验：HTTP 200 不等于完整下载，正文长度不符视为失败
        if total > 0 and downloaded != total:
            raise RuntimeError(
                f"下载字节数不符：期望 {total}，实际 {downloaded}（源文件不完整）"
            )
        update_task(task_id, "downloading", end_pct, f"{message}{src_tag} 完成")
        return

    def _dfl_multipart(self, url, filepath, headers, task_id, message, start_pct, end_pct, num_threads, src_tag, total):
        """多线程分段下载 + 合并（流式合并，内存占用恒定）。"""
        n = min(num_threads, 8)
        chunk_size = total // n
        part_files = []
        threads_list = []
        progress_lock = threading.Lock()
        finished = [0] * n
        total_done = [0]
        err_box = []  # 收集分段线程异常（子线程异常不会自动冒泡到主线程）
        mt_start = time.time()  # 多线程开始时间，用于速度估算

        def _dl_part(i, start, end):
            part_path = filepath + f".part{i}"
            part_files.append(part_path)
            hdrs = {**headers, "Range": f"bytes={start}-{end}"}
            try:
                # 确保分段文件所在目录存在（保险）
                os.makedirs(os.path.dirname(part_path) or ".", exist_ok=True)
                r = self.session.get(url, headers=hdrs, timeout=60, verify=RUNTIME.verify_ssl, stream=True)
                r.raise_for_status()
                if r.status_code != 206:
                    raise RuntimeError(f"分段下载失败：期望 HTTP 206，实际 {r.status_code}")
                expect_part = end - start + 1
                part_bytes = 0
                with open(part_path, "wb") as pf:
                    for chunk in r.iter_content(chunk_size=1024 * 512):
                        pf.write(chunk)
                        part_bytes += len(chunk)
                        if is_cancelled(task_id):
                            raise DownloadCancelled()
                if part_bytes != expect_part:
                    raise RuntimeError(
                        f"分段{i}字节数不符：期望 {expect_part}，实际 {part_bytes}"
                    )
                with progress_lock:
                    finished[i] = 1
                    total_done[0] += 1
                    if task_id:
                        pct = round(start_pct + total_done[0] / n * (end_pct - start_pct))
                        done_segs = total_done[0]
                        down_bytes = done_segs * (total // n)
                        elapsed = time.time() - mt_start
                        speed = down_bytes / elapsed if elapsed > 0 else 0
                        remaining = total - down_bytes
                        eta = remaining / speed if speed > 0 else 0
                        msg = f"{message}{src_tag} ({total_done[0]}/{n})"
                        if speed >= 1048576:
                            msg += f" {speed/1048576:.1f} MB/s"
                        elif speed >= 1024:
                            msg += f" {speed/1024:.0f} KB/s"
                        if eta > 0:
                            eta_str = f"{int(eta//60)}分{int(eta%60)}秒" if eta >= 60 else f"{int(eta)}秒"
                            msg += f" 剩余{eta_str}"
                        update_task(task_id, "downloading", pct, msg)
            except DownloadCancelled:
                # 取消必须原样透传：以前它被下面的 except Exception 一起包成普通
                # Exception，主线程 raise 出去后 server 的 except DownloadCancelled
                # 永不命中，用户点「取消」得到的是「下载失败」而不是「已取消」，
                # 还会白白进入自动重试流程。
                err_box.append(DownloadCancelled())
                return
            except Exception as e:
                err_box.append(Exception(f"分段{i}下载失败: {e}"))
                return

        # 启动分段下载线程
        for i in range(n):
            seg_start = i * chunk_size
            seg_end = seg_start + chunk_size - 1 if i < n - 1 else total - 1
            t = threading.Thread(target=_dl_part, args=(i, seg_start, seg_end), daemon=True)
            t.start()
            threads_list.append(t)
        for t in threads_list:
            t.join()
        # 任意分段下载失败 -> 主线程抛出，避免合并出损坏文件（子线程异常不会自动冒泡）
        if err_box:
            raise err_box[0]
        # 任意分段被取消 -> 终止合并，让 DownloadCancelled 冒泡到 server.run
        if task_id and is_cancelled(task_id):
            raise DownloadCancelled()

        # 合并分段
        #
        # 必须分块流式拷贝，**不能** pf.read() 一次性读完：分段大小约为
        # total/n（2 线程下即文件一半），而 B 站高码率视频单个就有数百 MB，
        # 一次读入会让进程内存瞬间涨到「一个分段的大小」。在内存吃紧的机器上
        # （例如 1.7G 小云主机）这一步足以直接触发内核 OOM，表现为下载到
        # 99% 时进程被杀、文件半途而废。改成固定 1MB 分块后，内存占用与文件
        # 大小无关，恒为常数。
        merged_bytes = 0
        with open(filepath, "wb") as out:
            for i in range(n):
                part_path = filepath + f".part{i}"
                with open(part_path, "rb") as pf:
                    while True:
                        data = pf.read(1024 * 1024)
                        if not data:
                            break
                        out.write(data)
                        merged_bytes += len(data)
                try:
                    os.remove(part_path)
                except OSError:
                    pass
        if merged_bytes != total:
            raise RuntimeError(
                f"合并后字节数不符：期望 {total}，实际 {merged_bytes}（下载不完整）"
            )
        update_task(task_id, "downloading", end_pct, f"{message}{src_tag} 完成")

    def _download_file_simple(self, url, filepath, task_id=None):
        """简单下载文件（不跟踪进度，用于小文件如封面图/动态图片）。"""
        # 已存在的非空文件直接跳过：图文动态重试/续下不用把所有图片重下一遍
        try:
            if os.path.isfile(filepath) and os.path.getsize(filepath) > 0:
                return
        except OSError:
            pass
        headers = {**DEFAULT_HEADERS, "Referer": "https://www.bilibili.com/"}
        tmp_path = filepath + ".part"
        resp = None
        try:
            # 注意：curl_cffi 的 Response 不支持 with 上下文管理器（没有 __exit__），
            # 必须手动 close()，否则会抛 TypeError 把图片/封面下载全打断。
            resp = self.session.get(url, headers=headers, timeout=30,
                                    verify=RUNTIME.verify_ssl, stream=True)
            resp.raise_for_status()
            os.makedirs(os.path.dirname(filepath) or ".", exist_ok=True)
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        continue
                    f.write(chunk)
                    if task_id and is_cancelled(task_id):
                        raise DownloadCancelled()
            # 完整下载后再原子改名，取消/失败只留下 .part 会被清掉，不会污染重试时的「已存在」判断
            os.replace(tmp_path, filepath)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        finally:
            try:
                if resp is not None and hasattr(resp, "close"):
                    resp.close()
            except Exception:
                pass

    def download_dynamic(self, dynamic_data, save_dir, task_id=None, qn=None,
                          folder_template=None, file_template=None, uid="", up_name="",
                          use_stage=True, cache_root=None):
        """下载动态：图片动态下载图片+文字，视频动态走视频下载流程"""
        os.makedirs(save_dir, exist_ok=True)
        dtype = dynamic_data.get("type", "")
        text = dynamic_data.get("text", "")
        images = dynamic_data.get("images", [])
        title = dynamic_data.get("title", "")
        bvid = dynamic_data.get("bvid", "")

        if dtype == "video":
            # 视频动态 -> 走视频下载
            if bvid:
                update_task(task_id, "downloading", 0, f"正在下载视频动态: {title or bvid}")
                extra = {"dynType": dyn_folder_type_from_dynamic(dynamic_data), "dynamicId": str(dynamic_data.get("id", ""))}
                out = self.download_video(bvid, save_dir, task_id, qn=qn,
                                          folder_template=folder_template,
                                          file_template=file_template, extra_vars=extra,
                                          use_stage=use_stage, cache_root=cache_root)
                # 动态文字保存到视频同一目录下
                if text and out:
                    # download_video 在多 P（同一个 BV 的多个分 P）时返回的是**文件列表**，
                    # 直接 os.path.dirname(list) 会抛 TypeError，导致动态文字永远写不进去。
                    # 这里取第一个文件所在目录（多 P 共用同一目录）。
                    if isinstance(out, (list, tuple)):
                        first = out[0] if out else ""
                    else:
                        first = out
                    if isinstance(first, str) and first.strip():
                        text_path = os.path.join(os.path.dirname(first), "动态文字.txt")
                    else:
                        text_path = os.path.join(save_dir, "动态文字.txt")
                    with open(text_path, "w", encoding="utf-8") as f:
                        f.write(text)
                return out
            raise Exception("视频动态缺少BV号")

        # 专栏文章（article）与图文/文字同为「正文 + 图片」的落盘方式，
        # 走同一条分支：正文存 {file_name}_文字.txt，配图按序号下载。
        if dtype in ("image", "text", "article"):
            # ===== 命名模板：图文/文字/专栏动态也按模板建子目录 =====
            ts = int(dynamic_data.get("timestamp", 0) or 0)
            dyn_vars = {
                "avTitle": sanitize_filename((title or text or str(dynamic_data.get("id", "")))[:50]),
                "UpName": resolve_author_name(uid, up_name) or up_name or "",
                "bvid": dynamic_data.get("bvid", ""),
                "qn": "",  # 图文/文字无画质，条件语法 (:qn 默认) 会走默认
                "dynamicId": str(dynamic_data.get("id", "")),
                "dynType": {"image": "图文", "text": "文字", "article": "专栏"}[dtype],
                "uid": str(uid or ""),
            }
            if ts:
                t = time.localtime(ts)
                dyn_vars["pubdate"] = time.strftime("%Y-%m-%d", t)
                dyn_vars["pubtime"] = time.strftime("%H-%M-%S", t)
            try:
                folder_path = render_template(folder_template or "动态", dyn_vars)
                folder_path = folder_path.replace("\\", "/").strip("/")
                file_name = render_template(file_template or "avTitle", dyn_vars)
                file_name = os.path.basename(file_name.replace("\\", "/").rstrip("/"))
                if not file_name.strip():
                    file_name = sanitize_filename(title or text or str(dynamic_data.get("id", "")))
                out_dir = os.path.join(save_dir, folder_path) if folder_path else save_dir
            except Exception as e:
                raise Exception(f"命名模板渲染失败：{e}")
            os.makedirs(out_dir, exist_ok=True)
            # 图文/文字动态 -> 模板命名图片和文字文件
            if text:
                text_path = os.path.join(out_dir, f"{file_name}_文字.txt")
                with open(text_path, "w", encoding="utf-8") as f:
                    f.write(text)

            if not images:
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                update_task(task_id, "done", 100, "文字动态已保存")
                return out_dir

            total = len(images)
            for i, img_url in enumerate(images):
                if is_cancelled(task_id):
                    raise DownloadCancelled()
                ext = "jpg"
                m = re.search(r"\.(jpg|jpeg|png|gif|webp)", img_url, re.I)
                if m:
                    ext = m.group(1).lower()
                # 多图加序号，单图不加
                suffix = f"_{i+1:02d}" if total > 1 else ""
                img_path = os.path.join(out_dir, f"{file_name}{suffix}.{ext}")
                update_task(
                    task_id, "downloading",
                    round(i / total * 95),
                    f"正在下载图片 {i+1}/{total}",
                )
                self._download_file_simple(img_url, img_path, task_id)

            if is_cancelled(task_id):
                raise DownloadCancelled()
            update_task(task_id, "done", 100, f"图文已保存（{total}张图片）")
            return out_dir

        raise Exception(f"暂不支持下载此类型动态: {dtype}")


def _sort_cdn_urls(urls):
    """按 CDN 节点可达性排序候选下载地址。

    B站 playurl 每个流会返回多个候选地址（baseUrl + backupUrl）。
    - `upos-*` 节点走标准端口(80/443)，家庭网络/防火墙通常放行 -> 优先；
    - `mcdn*` 节点走非标准端口(8082/8084)，家庭网络常被拦截 -> 垫后。
    这样遇到 mcdn 连不上的情况时，会优先用 upos 源，连不上再回退到 mcdn。
    """
    def score(u):
        try:
            host = u.split("//", 1)[1].split("/", 1)[0].lower()
        except Exception:
            host = u.lower()
        if host.startswith("upos"):
            return 0
        if "mcdn" in host:
            return 2
        return 1
    return sorted(urls, key=score)

__all__ = ['DownloaderMixin', '_sort_cdn_urls']
