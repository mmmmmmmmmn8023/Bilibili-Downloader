// ==================== 顶部导航「设置」下拉菜单 ====================
function toggleNavSettings(e) {
  if (e) e.stopPropagation();
  const menu = document.getElementById("navSettingsMenu");
  if (!menu) return;
  menu.style.display = (menu.style.display === "block") ? "none" : "block";
}
// 点击页面其它地方关闭「设置」菜单
document.addEventListener("click", function (e) {
  const menu = document.getElementById("navSettingsMenu");
  const wrap = document.getElementById("navSettings");
  if (menu && menu.style.display === "block" && wrap && !wrap.contains(e.target)) {
    menu.style.display = "none";
  }
});

// ==================== 下载画质（清晰度）选择 ====================
const QN_OPTIONS = [127, 120, 116, 112, 80, 64, 32, 16];
// 下载偏好唯一权威：服务端 /api/config。dlPrefs 由 syncDownloadPrefs() 初始化，
// localStorage 仅作离线兜底，避免「换浏览器/清缓存后全禁下载」。
let dlPrefs = null;
let downloadTargetPref = "server";
function getDownloadTarget() {
  return downloadTargetPref === "local" ? "local" : "server";
}
const HINT_DL_LOCAL = "仅影响本页手动下载：服务器暂存/合并后自动推送到当前浏览器下载，完整传完即删暂存文件；不写入服务器历史、不上传网盘。自动监控与直播录制仍保存到服务器；多文件自动打 zip。";
const HINT_DL_SERVER = "保存到服务器下载目录，按模板分目录，写入下载历史并参与网盘同步。";
function isLocalDownloadMode() {
  return getDownloadTarget() === "local";
}
function updateLocalTargetBadge() {
  const el = document.getElementById("localTargetBadge");
  if (el) el.classList.toggle("hidden", !isLocalDownloadMode());
}
function updateDownloadTargetUI() {
  updateLocalTargetBadge();
  const sel = document.getElementById("downloadTargetSelect");
  if (sel && sel.value !== getDownloadTarget()) sel.value = getDownloadTarget();
  const hint = document.getElementById("downloadTargetHint");
  if (hint) {
    hint.textContent = getDownloadTarget() === "local" ? HINT_DL_LOCAL : HINT_DL_SERVER;
  }
  if (sel && sel.dataset.bound !== "1") {
    sel.dataset.bound = "1";
    sel.addEventListener("change", () => {
      // 只预览说明文字，不改生效变量和顶栏胶囊；只有点「保存设置」成功后才生效
      const hint = document.getElementById("downloadTargetHint");
      if (hint) hint.textContent = sel.value === "local" ? HINT_DL_LOCAL : HINT_DL_SERVER;
    });
  }
}
function _dlTypes() {
  // 用 DYN_CATEGORIES 做白名单过滤，防止 localStorage 被篡改后非法类型下发到服务端。
  //
  // 关键：必须区分「配置不存在」与「配置存在但为空」。
  //   不存在 → 首次运行，默认全部允许；
  //   存在但为空数组 → 用户明确勾掉了所有类型（保存时还二次确认过），必须原样返回空，
  //   不能回退成全选 —— 否则「全部禁用」被静默变成「全部允许」，禁令形同虚设。
  // 服务端 _auto_download_up 对空数组就是「全禁」，两边语义必须一致。
  const allowed = DYN_CATEGORIES.slice();
  const sanitize = (arr) => (Array.isArray(arr) ? arr : [])
    .filter((x) => allowed.includes(String(x)));
  if (dlPrefs && Array.isArray(dlPrefs.types)) return sanitize(dlPrefs.types);
  let raw = null;
  try { raw = localStorage.getItem("bili_dl_types"); } catch (e) {}
  if (raw != null) return sanitize(raw.split(",").filter(Boolean));
  return getDownloadTypeCategories(); // 首次无配置 → 全部允许
}
function getVideoQn() {
  if (dlPrefs && dlPrefs.qn) return dlPrefs.qn;
  const v = parseInt(_lsGet("bili_qn") || "80", 10);
  return QN_OPTIONS.includes(v) ? v : 80;
}
async function syncDownloadPrefs(cfg) {
  if (!cfg) {
    try {
      const resp = await fetch("/api/config");
      if (resp.ok) cfg = await resp.json();
    } catch (e) {}
  }
  if (!cfg) return;
  const types = Array.isArray(cfg.download_types) ? cfg.download_types : getDownloadTypeCategories();
  const qnNum = Number(cfg.qn);
  const qn = QN_OPTIONS.includes(qnNum) ? qnNum : 80;
  downloadTargetPref = cfg.download_target === "local" ? "local" : "server";
  dlPrefs = { types, qn, target: downloadTargetPref };
  try {
    localStorage.setItem("bili_dl_types", types.join(","));
    localStorage.setItem("bili_qn", String(qn));
  } catch (e) {}
}

function hideAllHelp() {
  ["folderHelp", "fileHelp", "syncAuthHelp"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = "none";
  });
}
function toggleHelp(id) {
  const el = document.getElementById(id);
  if (!el) return;
  const visible = el.style.display === "block";
  hideAllHelp();
  if (!visible) el.style.display = "block";
}

// ==================== 下载设置弹窗（画质 + 保存位置 + 命名方式）====================
function openDlModal() {
  const qnSel = document.getElementById("qnSelectModal");
  fetch("/api/config").then(r => {
    if (!r.ok) throw new Error("HTTP " + r.status);
    return r.json();
  }).then(cfg => {
    if (qnSel) qnSel.value = String(cfg.qn != null ? cfg.qn : getVideoQn());
    const inp = document.getElementById("downloadDirInput");
    if (inp) inp.value = cfg.download_dir || "";
    downloadTargetPref = cfg.download_target === "local" ? "local" : "server";
    updateDownloadTargetUI();
    const ft = document.getElementById("folderTemplateInput");
    if (ft) ft.value = cfg.folder_template || "";
    const fl = document.getElementById("fileTemplateInput");
    if (fl) fl.value = cfg.file_template || "";
    const md = document.getElementById("maxDurationInput");
    if (md) md.value = cfg.max_duration || "0";
    const tc = document.getElementById("threadCountInput");
    if (tc) tc.value = cfg.download_threads || "3";
    const ftc = document.getElementById("ffmpegTimeoutInput");
    if (ftc) ftc.value = cfg.ffmpeg_timeout || "600";
    const px = document.getElementById("proxyInput");
    if (px) px.value = cfg.proxy || "";
    const sl = document.getElementById("speedLimitInput");
    if (sl) sl.value = cfg.speed_limit || "0";
    const mc = document.getElementById("maxConcurrentInput");
    if (mc) mc.value = cfg.max_concurrent || "2";
    const mp = document.getElementById("maxPagesInput");
    if (mp) mp.value = cfg.max_pages && String(cfg.max_pages) !== "0" ? cfg.max_pages : "0";
    // 下载类型复选框由 DYN_CATEGORIES 动态渲染（与 TAB 栏同步）；选中状态取自服务端配置，未配置则全选
    const dlTypes = Array.isArray(cfg.download_types) ? cfg.download_types : getDownloadTypeCategories();
    renderDownloadTypeCheckboxes(dlTypes);
    // 配置加载成功后才打开弹窗：失败时不让用户面对一片空表单误保存
    if (typeof clearSettingsDirty === "function") clearSettingsDirty("dlModal");
    document.getElementById("dlModal").classList.add("show");
  }).catch((e) => {
    showToast("加载下载设置失败：" + (e && e.message ? e.message : "请稍后重试"), "err");
  });
}
function closeDlModal() {
  document.getElementById("dlModal").classList.remove("show");
  hideAllHelp();
  if (typeof clearSettingsDirty === "function") clearSettingsDirty("dlModal");
  if (typeof updateDownloadTargetUI === "function") updateDownloadTargetUI();
}
let dlSaving = false;
async function saveDlSettings() {
  if (dlSaving) return;
  dlSaving = true;
  const qnSel = document.getElementById("qnSelectModal");
  const inp = document.getElementById("downloadDirInput");
  const ft = document.getElementById("folderTemplateInput");
  const fl = document.getElementById("fileTemplateInput");
  const md = document.getElementById("maxDurationInput");
  const tc = document.getElementById("threadCountInput");
  const mc = document.getElementById("maxConcurrentInput");
  const ac = document.getElementById("typeCheckGroup");
  const payload = {};
  if (inp) payload.download_dir = inp.value.trim();
  if (ft) payload.folder_template = ft.value.trim();
  if (fl) payload.file_template = fl.value.trim();
  if (md) payload.max_duration = Math.max(0, parseInt(md.value, 10) || 0);
  if (tc) payload.download_threads = Math.max(1, Math.min(8, parseInt(tc.value, 10) || 3));
  const ftc = document.getElementById("ffmpegTimeoutInput");
  if (ftc) payload.ffmpeg_timeout = Math.max(60, Math.min(7200, parseInt(ftc.value, 10) || 600));
  if (mc) payload.max_concurrent = Math.max(1, Math.min(8, parseInt(mc.value, 10) || 2));
  const mp = document.getElementById("maxPagesInput");
  if (mp) payload.max_pages = Math.max(0, parseInt(mp.value, 10) || 0);
  const px = document.getElementById("proxyInput");
  const tsel = document.getElementById("downloadTargetSelect");
  payload.download_target = (tsel && tsel.value === "local") ? "local" : "server";
  if (px) {
    const pv = px.value.trim();
    if (pv && !/^https?:\/\//i.test(pv)) { showToast("HTTP 代理需以 http:// 或 https:// 开头", "err"); dlSaving = false; return; }
    payload.proxy = pv;
  }
  const sl = document.getElementById("speedLimitInput");
  if (sl) payload.speed_limit = Math.max(0, parseInt(sl.value, 10) || 0);
  // 画质 qn 写入全局 config，使"下载设置"成为唯一权威来源（手动/自动下载都读 config.qn）
  const qnNum = qnSel ? parseInt(qnSel.value, 10) : 80;
  payload.qn = QN_OPTIONS.includes(qnNum) ? qnNum : 80;
  let savedTypes = null;
  if (ac) {
    const types = [];
    ac.querySelectorAll("input[type=checkbox]:checked").forEach(cb => types.push(cb.value));
    if (types.length === 0) {
      const okNoType = await askConfirm({
        title: "禁用全部下载类型",
        message: "一个下载类型都没勾选。",
        lines: ["保存后，手动下载和自动下载都会被禁止"],
        foot: "之后可在「下载设置」里重新勾选恢复。",
        okText: "全部禁用",
        danger: true,
      });
      if (!okNoType) { dlSaving = false; return; }
    }
    payload.download_types = types;
    savedTypes = types;
  }
  try {
    const resp = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await resp.json();
    if (!d.ok) { showToast("保存失败：" + (d.error || "请检查后重试"), "err"); return; }
    // 服务端保存成功后再更新本地权威；失败时本地从未改动，自然无需回滚
    downloadTargetPref = payload.download_target;
    dlPrefs = { types: savedTypes || getDownloadTypeCategories(), qn: payload.qn, target: downloadTargetPref };
    updateLocalTargetBadge();
    if (typeof refreshCardsForDownloadMode === "function") refreshCardsForDownloadMode();
    if (typeof clearSettingsDirty === "function") clearSettingsDirty("dlModal");
    try {
      localStorage.setItem("bili_qn", String(payload.qn));
      if (savedTypes) localStorage.setItem("bili_dl_types", savedTypes.join(","));
    } catch (e) {}
    // 设置变更后重新校验已勾选的项目：若用户刚把某类型关掉，
    // 之前全选上去的同类条目必须立刻取消勾选，否则界面上仍勾着、
    // 点批量下载才被静默跳过（等于这次改设置"看起来没生效"）。
    pruneSelectionByDownloadTypes();
    closeDlModal();
  } catch (e) {
    showToast("保存失败：" + e.message, "err");
  } finally {
    dlSaving = false;
  }
}

// 按当前下载类型设置清理已选集合，并刷新勾选状态与内容区。
// 供「保存下载设置」后调用；无变更时也安全（幂等）。
// 目的：把某类型关掉后，之前全选上去的同类条目要立刻取消勾选，
// 否则界面上仍勾着、点批量下载才被静默跳过，等于这次改设置"看起来没生效"。
function pruneSelectionByDownloadTypes() {
  let changed = false;
  if (currentData) {
    for (const bvid of Array.from(selectedVideos)) {
      const v = (typeof videoById !== "undefined" && videoById[bvid])
        || (currentData.videos || []).find(x => String(x.bvid) === String(bvid));
      // 列表里找不到该条时不强删（可能已翻页离开当前数组），交给全选框状态兜底
      if (v && !checkDownloadType("投稿视频", !!v.charge_only, true)) {
        selectedVideos.delete(bvid);
        changed = true;
      }
    }
    for (const id of Array.from(selectedDynamics)) {
      const d = (typeof dynById !== "undefined" && dynById[id])
        || (currentData.dynamics || []).find(x => String(x.id) === String(id));
      if (!d) continue;
      if (!["video", "image", "text", "article"].includes(d.type)
          || !checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true)) {
        selectedDynamics.delete(id);
        changed = true;
      }
    }
  }
  if (changed) {
    updateSelectAllCheckbox();
    updateSelectedCount();
    if (typeof rerenderCurrentTab === "function") rerenderCurrentTab();
  }
}

// ==================== 网盘同步（百度网盘） ====================
let syncInfo = null;
async function openSyncModal() {
  const el = document.getElementById("syncModal");
  // 先取回服务端配置再打开弹窗：加载失败时不让用户面对空表单误保存覆盖
  const ok = await loadSyncStatus(true);
  if (!ok) { showToast("读取网盘同步设置失败，请稍后重试", "err"); return; }
  if (typeof clearSettingsDirty === "function") clearSettingsDirty("syncModal");
  if (el) el.classList.add("show");
  kickSyncLogPoll();   // 实时日志：打开弹窗立即拉一次并进入高频轮询
  // 已移除旧的 window._syncPoll setInterval：它与 scheduleSyncLog 重复拉取日志，
  // 状态轮询统一由 scheduleSyncLog 承载（含 generation 防重）。
}

function closeSyncModal() {
  const el = document.getElementById("syncModal");
  if (el) el.classList.remove("show");
  stopSyncLogPolling();
  if (typeof clearSettingsDirty === "function") clearSettingsDirty("syncModal");
}

// ---- 网盘同步实时日志轮询（与自动化下载同一套机制；仅弹窗打开时高频）----
let syncLogLastId = 0;
let syncLogSession = "";   // 服务重启后 id 变化 -> 重置游标，避免日志断层
let syncLogTimer = null;
let syncLogGeneration = 0;
let syncLogReqSeq = 0;     // 同步日志请求序号：丢弃乱序旧响应
let syncRunning = false;   // 同步线程是否存活（只要启用就一直 true）
let syncBusy = false;      // 本轮是否真的在扫描/上传
const SYNC_FAST_MS = 2000;
function isSyncModalOpen() {
  const m = document.getElementById("syncModal");
  return !!m && m.classList.contains("show");
}
function scheduleSyncLog(gen) {
  if (_bldAuthLost) return;
  if (gen === undefined) {
    gen = ++syncLogGeneration;
  } else if (gen !== syncLogGeneration) {
    return;
  }
  pollSyncLog().finally(() => {
    if (_bldAuthLost || gen !== syncLogGeneration) return;
    syncLogTimer = setTimeout(() => scheduleSyncLog(gen), isSyncModalOpen() ? SYNC_FAST_MS : AUTO_IDLE_MS);
  });
}
function kickSyncLogPoll() {
  syncLogGeneration++;
  if (syncLogTimer) { clearTimeout(syncLogTimer); syncLogTimer = null; }
  scheduleSyncLog();
}
function stopSyncLogPolling() {
  syncLogGeneration++;
  if (syncLogTimer) { clearTimeout(syncLogTimer); syncLogTimer = null; }
}
async function pollSyncLog() {
  // 页面隐藏/登录失效时不发请求；由 scheduleSyncLog 负责下一次续期
  if (pageHidden || _bldAuthLost) return;
  const gen = syncLogGeneration;
  const seq = ++syncLogReqSeq;
  const after = syncLogLastId;
  try {
    const r = await fetch("/api/sync/log?after=" + after);
    if (!r.ok) return;
    const d = await r.json();
    if (gen !== syncLogGeneration || seq !== syncLogReqSeq || after !== syncLogLastId) return;
    if (d.session_id) {
      if (syncLogSession && d.session_id !== syncLogSession) {
        syncLogLastId = 0;                       // 服务重启，旧 after 已失效
        const box = document.getElementById("syncLog");
        if (box) box.innerHTML = "";
      }
      syncLogSession = d.session_id;
    }
    if (typeof d.last_id === "number") syncLogLastId = d.last_id;
    syncRunning = !!d.running;
    syncBusy = !!d.busy;
    // 轮询每 2 秒一次，进度/错误要跟着更新，否则指示器只在打开弹窗那一刻才准。
    if (syncInfo) {
      if (d.progress) syncInfo.progress = d.progress;
      syncInfo.last_error = d.last_error || "";
      syncInfo.busy = syncBusy;
      syncInfo.running = syncRunning;
    }
    updateSyncRunIndicator();
    if (d.logs && d.logs.length) appendSyncLogs(d.logs);
  } catch (e) { /* 轮询失败忽略 */ }
}
function appendSyncLogs(logs) {
  const el = document.getElementById("syncLog");
  if (!el) return;
  // 用户往上翻看历史日志时不要被轮询强行拽回底部
  const stickBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
  const frag = document.createDocumentFragment();
  for (const l of logs) {
    const div = document.createElement("div");
    div.style.color = l.level === "error" ? "#ff7b72" : l.level === "warn" ? "#d29922" : "#9da7b3";
    let ts = "";
    if (l.ts) { try { ts = new Date(l.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }); } catch (e) {} }
    div.textContent = (ts ? "[" + ts + "] " : "") + l.text;
    frag.appendChild(div);
  }
  el.appendChild(frag);
  while (el.childNodes.length > 300) el.removeChild(el.firstChild);
  if (stickBottom) el.scrollTop = el.scrollHeight;
}
function updateSyncRunIndicator() {
  const pill = document.getElementById("syncRunPill");
  const txt = document.getElementById("syncRunText");
  if (!pill || !txt) return;
  // 四态：已关闭(off 灰) / 空闲(idle 蓝) / 同步中(running 绿) / 出错(err 红)
  // 优先级：出错 > 同步中 > 已关闭 > 空闲（出错最需要被看到）
  const enabled = syncInfo ? !!syncInfo.enabled : true;
  const alive = syncInfo ? !!syncInfo.running : syncRunning;
  const hasErr = !!(syncInfo && syncInfo.last_error);
  const prog = (syncInfo && syncInfo.progress) || null;

  pill.classList.remove("running", "idle", "err", "off");

  if (!syncInfo) {
    pill.classList.add("off");
    txt.textContent = "读取中…";
    pill.title = "正在读取网盘同步状态";
    return;
  }
  if (hasErr) {
    pill.classList.add("err");
    // 错误文案压缩到一行：凭据失效/授权类问题给出可操作提示
    const e = String(syncInfo.last_error || "");
    txt.textContent = /授权|凭据|auth/i.test(e) ? "需要授权" : "同步出错";
    pill.title = e;
    return;
  }
  if (!enabled || !alive) {
    pill.classList.add("off");
    txt.textContent = !enabled ? "已关闭" : "未运行";
    pill.title = !enabled ? "自动同步未开启" : "同步线程未启动";
    return;
  }
  if (syncBusy) {
    pill.classList.add("running");
    // 同步中：带上进度数字（3/9），没有总数时只显示「同步中」
    const done = prog ? Number(prog.done || 0) : 0;
    const total = prog ? Number(prog.total || 0) : 0;
    if (total > 0) {
      txt.innerHTML = `同步中 <span class="run-count">${done}/${total}</span>`;
      pill.title = prog.name ? `正在上传：${prog.name}` : "正在同步";
    } else {
      txt.textContent = "同步中";
      pill.title = "正在扫描";
    }
    return;
  }
  pill.classList.add("idle");
  txt.textContent = "空闲";
  // 空闲时把上一轮的成果放进 tooltip，不占胶囊宽度
  const last = syncInfo && syncInfo.last_scan;
  pill.title = last && last.ts
    ? `上次同步：成功 ${last.uploaded || 0} · 失败 ${last.failed || 0} · 跳过 ${last.skipped || 0}`
    : "已启用，等待下一轮扫描";
}
function clearSyncLog() {
  const el = document.getElementById("syncLog");
  if (el) el.innerHTML = "";
}
async function exportSyncLog() {
  let text = "";
  try {
    const r = await fetch("/api/sync/log/export");
    const d = await r.json();
    if (d.ok && typeof d.text === "string") text = d.text;
  } catch (e) { /* 接口不可用时回退到当前可见 DOM */ }
  if (!text) {
    const el0 = document.getElementById("syncLog");
    text = el0 ? (el0.innerText || el0.textContent) : "";
  }
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "sync-log-" + new Date().toISOString().replace(/[:.]/g, "-") + ".txt";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function _fmtSize(n) {
  n = Number(n) || 0;
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + " GB";
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

// 同步记录行：状态用 SVG 图标 + 颜色表达，不用 emoji（emoji 在各系统渲染不一致）
const _SYNC_MARKS = {
  done: { icon: "check-circle", cls: "sync-ok" },
  failed: { icon: "x-circle", cls: "sync-bad" },
  running: { icon: "refresh", cls: "sync-run" },
};
function _syncLine(text, cls, state) {
  const div = document.createElement("div");
  div.className = "sync-line" + (cls ? " " + cls : "");
  const mark = _SYNC_MARKS[state];
  if (mark) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "i " + mark.cls);
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#ic-" + mark.icon);
    svg.appendChild(use);
    div.appendChild(svg);
  }
  div.appendChild(document.createTextNode(text));
  return div;
}

async function loadSyncStatus(fillForm) {
  const box = document.getElementById("syncStatusBox");
  const recent = document.getElementById("syncRecent");
  const g = id => document.getElementById(id);
  try {
    const resp = await fetch("/api/sync/status");
    const s = await resp.json();
    if (!s.ok) {
      if (box) box.textContent = s.error || "读取失败";
      return false;
    }
    syncInfo = s;
    syncBusy = !!s.busy;
    updateSyncRunIndicator();
    const cfg = s.config || {};
    // 只在首次打开时回填表单；轮询刷新状态时绝不能覆盖用户正在编辑、尚未保存的值。
    if (fillForm) {
      if (g("syncEnabled")) g("syncEnabled").checked = !!cfg.enabled;
      if (g("syncRemoteDir")) g("syncRemoteDir").value = cfg.remote_dir || "bilibili";
      if (g("syncSettle")) g("syncSettle").value = (cfg.settle_seconds === undefined || cfg.settle_seconds === null) ? 300 : cfg.settle_seconds;
      if (g("syncInterval")) g("syncInterval").value = cfg.interval_seconds || 60;
      if (g("syncSpeedLimit")) g("syncSpeedLimit").value = (cfg.upload_speed_limit === undefined || cfg.upload_speed_limit === null) ? 0 : cfg.upload_speed_limit;
      // 上传时段：拆成起/止两个 time 选择框（空 = 全天）
      {
        const _win = String(cfg.upload_window || "");
        const _parts = _win.split("-");
        if (g("syncWindowStart")) g("syncWindowStart").value = (_parts[0] || "").trim();
        if (g("syncWindowEnd")) g("syncWindowEnd").value = (_parts[1] || "").trim();
      }
      if (g("syncDeleteLocal")) g("syncDeleteLocal").checked = !!cfg.delete_local;
      const _localHours = (cfg.local_retention_hours !== undefined && cfg.local_retention_hours !== null) ? cfg.local_retention_hours : 168;
      const _recHours = (cfg.record_retention_hours !== undefined && cfg.record_retention_hours !== null) ? cfg.record_retention_hours : 168;
      if (g("syncRetention")) g("syncRetention").value = _localHours;
      if (g("syncRecordRetention")) g("syncRecordRetention").value = _recHours;
      if (typeof syncRetentionToggle === "function") syncRetentionToggle();
      if (g("syncOnDup")) g("syncOnDup").value = cfg.on_dup || "overwrite";
      if (g("syncRemoteHint")) {
        const _appDir = cfg.app_dir_name || "blblbdy";
        const _rdir = cfg.remote_dir || "bilibili";
        g("syncRemoteHint").textContent = cfg.remote_display || ("/apps/" + _appDir + "/" + _rdir);
      }
      if (g("syncMetaEnabled")) g("syncMetaEnabled").checked = cfg.meta_backup_enabled !== false;
      if (g("syncMetaInterval")) g("syncMetaInterval").value = cfg.meta_backup_interval_hours || 24;
      if (g("syncMetaHistory")) g("syncMetaHistory").checked = cfg.meta_backup_include_history !== false;
    }
    {
      const mb = s.meta_backup || {};
      const ms = document.getElementById("syncMetaStatus");
      if (ms) {
        if (!mb.enabled) ms.textContent = "自动备份已关闭";
        else if (mb.last_error) ms.textContent = "上次备份失败：" + mb.last_error;
        else if (mb.last_ts) {
          const dt = new Date(mb.last_ts * 1000);
          const mm = String(dt.getMonth() + 1).padStart(2, "0");
          const dd = String(dt.getDate()).padStart(2, "0");
          const hh = String(dt.getHours()).padStart(2, "0");
          const mi = String(dt.getMinutes()).padStart(2, "0");
          ms.textContent = "上次备份 " + mm + "-" + dd + " " + hh + ":" + mi
            + " · " + _fmtSize(mb.last_size || 0)
            + (mb.include_history ? " · 含下载记录" : " · 不含下载记录");
          ms.title = mb.last_file || "";
        } else {
          ms.textContent = "尚未备份（保存设置后按间隔自动备份，或点右侧立即备份）";
        }
      }
    }

    if (box) {
      box.textContent = "";
      const pill = (text, cls) => {
        const sp = document.createElement("span");
        sp.className = "status-pill" + (cls ? " " + cls : "");
        // 与其它状态胶囊一致：前面带状态圆点（颜色由 .status-pill 的修饰类决定）
        const dot = document.createElement("i");
        dot.className = "dot";
        sp.appendChild(dot);
        sp.appendChild(document.createTextNode(text));
        return sp;
      };
      // 传输引擎：本项目自研的 blblbdy。
      const engine = s.engine || "blblbdy";
      box.appendChild(pill(s.engine_ready ? `${engine} 已就绪` : `${engine} 未就绪`,
                           s.engine_ready ? "ok" : "err"));
      box.appendChild(pill(s.authorized ? "网盘已连接" : "网盘未连接", s.authorized ? "ok" : "err"));
      box.appendChild(pill(cfg.enabled ? "自动同步已开启" : "自动同步已关闭", cfg.enabled ? "ok" : "off"));
      const c = s.counts || {};
      // 失败 / 待传 只有大于 0 才显示；已同步始终显示
      {
        const parts = [`已同步 ${c.done || 0}`];
        if (Number(c.skipped || 0) > 0) parts.push(`跳过 ${c.skipped}`);
        const failed = Number(c.failed || 0);
        const pending = Number(c.pending || 0);
        if (failed > 0) parts.push(`失败 ${failed}`);
        if (pending > 0) parts.push(`待传 ${pending}`);
        box.appendChild(pill(parts.join(" · "), failed > 0 ? "err" : ""));
      }
      const last = s.last_scan || {};
      if (last.ts) {
        // 时间简写为「月-日 时:分」，不显示年份和秒
        const dt = new Date(last.ts * 1000);
        const mm = String(dt.getMonth() + 1).padStart(2, "0");
        const dd = String(dt.getDate()).padStart(2, "0");
        const hh = String(dt.getHours()).padStart(2, "0");
        const mi = String(dt.getMinutes()).padStart(2, "0");
        const timeTxt = `${mm}-${dd} ${hh}:${mi}`;
        // 上传数加量词「个」；无上传但本轮扫过时显示「无新文件」
        const up = Number(last.uploaded || 0);
        const lastFailed = Number(last.failed || 0);
        const lastSkipped = Number(last.skipped || 0);
        let statTxt = up > 0 ? `+${up} 个` : "无新文件";
        if (lastFailed > 0) statTxt += ` · 失败 ${lastFailed}`;
        if (lastSkipped > 0) statTxt += ` · 跳过 ${lastSkipped}`;
        box.appendChild(pill(`上次扫描 ${timeTxt}：${statTxt}`,
          (last.error || lastFailed > 0) ? "err" : ""));
      }
    }
    const authSec = document.getElementById("syncAuthSection");
    if (authSec) authSec.classList.toggle("done", !!s.authorized);
    if (recent) {
      recent.textContent = "";
      const list = s.recent || [];
      if (!list.length) recent.appendChild(_syncLine("暂无同步记录"));
      list.slice(0, 5).forEach(it => {
        const err = it.error ? " · " + it.error : "";
        const st = (it.status === "done" || it.status === "skipped") ? "done" : (it.status === "failed" ? "failed" : "running");
        recent.appendChild(_syncLine(it.name + " · " + _fmtSize(it.size) + err,
          it.status === "failed" ? "sync-bad" : "", st));
      });
    }
    return true;
  } catch (e) {
    if (box) box.textContent = "读取失败: " + e.message;
    return false;
  }
}

async function syncResetFailed() {
  const okReset = await askConfirm({
    title: "重置失败记录",
    message: "重置所有失败的同步记录？",
    foot: "它们会在下一轮扫描时立即重新尝试上传。",
    okText: "重置",
  });
  if (!okReset) return;
  try {
    const resp = await fetch("/api/sync/reset_failed", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "重置失败", "err"); return; }
    showToast("已重置 " + d.reset + " 条失败记录");
    loadSyncStatus();
  } catch (e) { showToast("重置失败: " + e.message, "err"); }
}

/* 「上传后删本地」勾选时才显示保留小时，未勾选时整行禁用并置灰 */
function syncRetentionToggle() {
  const cb = document.getElementById("syncDeleteLocal");
  const rows = [
    document.getElementById("syncRetentionRow"),
    document.getElementById("syncRecordRetentionRow"),
  ];
  const inps = [
    document.getElementById("syncRetention"),
    document.getElementById("syncRecordRetention"),
  ];
  const on = !!(cb && cb.checked);
  rows.forEach((row) => { if (row) row.style.opacity = on ? "1" : "0.45"; });
  inps.forEach((inp) => { if (inp) inp.disabled = !on; });
}

// 汇总「上传时段」两个 time 选择框 → "HH:MM-HH:MM"（空 = 全天）。
// 只填一个视为无效，返回空串（避免用户只填开始时间导致全天封锁/误判）。
function _readSyncWindow() {
  const g = id => document.getElementById(id);
  const a = g("syncWindowStart") ? (g("syncWindowStart").value || "").trim() : "";
  const b = g("syncWindowEnd") ? (g("syncWindowEnd").value || "").trim() : "";
  if (!a && !b) return "";
  if (!a || !b) return "";          // 只填一半 → 不生效
  return a + "-" + b;
}

// 「清空」按钮：两个框都清空 = 恢复全天可传
function clearSyncWindow() {
  const a = document.getElementById("syncWindowStart");
  const b = document.getElementById("syncWindowEnd");
  if (a) a.value = "";
  if (b) b.value = "";
}

async function saveSyncConfig() {
  const g = id => document.getElementById(id);
  const _hoursValue = (id, dflt) => {
    const el = g(id);
    const n = el ? parseInt(el.value, 10) : NaN;
    return Number.isFinite(n) ? Math.max(0, Math.min(8760, n)) : dflt;
  };
  const payload = {
    enabled: !!(g("syncEnabled") && g("syncEnabled").checked),
    remote_dir: g("syncRemoteDir") ? g("syncRemoteDir").value.trim() : "",
    settle_seconds: g("syncSettle") ? (function () {
      const n = parseInt(g("syncSettle").value, 10);
      return Number.isFinite(n) ? Math.max(0, Math.min(3600, n)) : 300;
    })() : 300,
    interval_seconds: g("syncInterval") ? (parseInt(g("syncInterval").value, 10) || 60) : 60,
    upload_speed_limit: g("syncSpeedLimit") ? Math.max(0, Math.min(102400, parseInt(g("syncSpeedLimit").value, 10) || 0)) : 0,
    upload_window: _readSyncWindow(),
    delete_local: !!(g("syncDeleteLocal") && g("syncDeleteLocal").checked),
    local_retention_hours: _hoursValue("syncRetention", 168),
    record_retention_hours: _hoursValue("syncRecordRetention", 168),
    on_dup: g("syncOnDup") ? g("syncOnDup").value : "overwrite",
    meta_backup_enabled: !!(g("syncMetaEnabled") && g("syncMetaEnabled").checked),
    meta_backup_interval_hours: g("syncMetaInterval") ? Math.max(1, Math.min(168, parseInt(g("syncMetaInterval").value, 10) || 24)) : 24,
    meta_backup_include_history: !!(g("syncMetaHistory") && g("syncMetaHistory").checked),
  };
  try {
    const resp = await fetch("/api/sync/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "保存失败", "err"); return; }
    if (typeof clearSettingsDirty === "function") clearSettingsDirty("syncModal");
    showToast(d.config && d.config.enabled ? "已保存，自动同步已开启" : "已保存");
    closeSyncModal();
  } catch (e) {
    showToast("保存失败: " + e.message, "err");
  }
}

async function syncScanNow() {
  try {
    const resp = await fetch("/api/sync/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    const d = await resp.json();
    showToast(d.ok ? "已触发一次性扫描（不受自动同步开关限制），稍后刷新查看结果"
                  : (d.error || "扫描失败"), d.ok ? "ok" : "err");
    if (d.ok) setTimeout(loadSyncStatus, 4000);
  } catch (e) {
    showToast("扫描失败: " + e.message, "err");
  }
}

async function syncBackupNow(btn) {
  if (btn) { btn.disabled = true; btn.textContent = "备份中…"; }
  try {
    const resp = await fetch("/api/sync/backup_now", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    const d = await resp.json();
    if (!d.ok) { showToast("备份失败: " + (d.error || "未知错误"), "err"); }
    else if (d.skipped) { showToast("备份内容未变化，已跳过上传", "info"); }
    else { showToast("设置与下载记录已备份（" + _fmtSize(d.size || 0) + "" + (d.history_count ? "，" + d.history_count + " 条记录" : "") + "）"); }
    loadSyncStatus(false);
  } catch (e) {
    showToast("备份失败: " + e.message, "err");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "立即备份到网盘"; }
  }
}

async function syncRestoreBackup(btn) {
  const ok = await askConfirm({
    title: "从百度网盘恢复最新备份",
    message: "将从百度网盘下载最新的设置与下载记录备份并应用，恢复前会自动保存当前数据库快照。",
    lines: [
      "会恢复：设置、网盘同步配置、下载记录（按现有记录去重追加）",
      "不会覆盖：百度网盘授权凭据",
      "当前设置会被备份中的值覆盖",
    ],
    okText: "恢复",
    danger: true,
  });
  if (!ok) return;
  if (btn) { btn.disabled = true; btn.textContent = "恢复中…"; }
  try {
    const resp = await fetch("/api/sync/restore_backup", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    const d = await resp.json().catch(() => ({}));
    if (!d.ok) { showToast("恢复失败: " + (d.error || "未知错误"), "err"); return; }
    const parts = [];
    if (d.applied && d.applied.length) parts.push("已应用：" + d.applied.join("、"));
    if (d.skipped && d.skipped.length) parts.push("跳过：" + d.skipped.join("、"));
    showToast("恢复完成" + (parts.length ? "：" + parts.join("；") : ""));
    loadSyncStatus(false);
    await askNotice({ message: "恢复完成，建议刷新页面；部分设置需重启服务后完全生效。" + (d.snapshot ? "\n本地快照：" + d.snapshot : "") });
  } catch (e) {
    showToast("恢复失败: " + e.message, "err");
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "从网盘恢复最新备份"; }
  }
}

async function syncAuthStart() {
  try {
    const resp = await fetch("/api/sync/auth_url");
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "获取授权链接失败", "err"); return; }
    window.open(d.url, "_blank", "noopener");
    const codeEl = document.getElementById("syncAuthCode");
    if (codeEl) codeEl.focus();
    showToast("已打开授权页：登录后复制授权码，粘贴到输入框再提交", "info");
  } catch (e) {
    showToast("获取授权链接失败: " + e.message, "err");
  }
}

async function syncAuthSubmit() {
  const el = document.getElementById("syncAuthCode");
  const code = el ? el.value.trim() : "";
  if (!code) { showToast("请先粘贴授权码", "warn"); return; }
  try {
    const resp = await fetch("/api/sync/auth_code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    const d = await resp.json();
    showToast(d.ok ? (d.message || "授权成功") : (d.error || "授权失败"), d.ok ? "ok" : "err");
    if (d.ok) {
      if (el) el.value = "";
      loadSyncStatus();
    }
  } catch (e) {
    showToast("授权失败: " + e.message, "err");
  }
}

async function syncAuthChange() {
  // 「更换账号」必须真的清掉旧凭据：只把 section 的 done 类去掉只是视觉上的，
  // 旧授权凭据还在，新授权码写进去也不会覆盖（等于换不了账号）。
  // 接 POST /api/sync/reset_auth，删凭据后再让用户走一遍授权流程。
  const okChange = await askConfirm({
    title: "更换网盘账号",
    message: "更换账号会清除当前的百度网盘授权凭据。",
    lines: ["需要重新走一遍授权流程（扫码 / 粘贴授权码）"],
    okText: "更换",
    danger: true,
  });
  if (!okChange) return;
  try {
    const resp = await fetch("/api/sync/reset_auth", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "清除授权失败", "err"); return; }
    showToast(d.removed ? "已清除旧的授权凭据，请重新授权" : "当前没有已保存的授权凭据，请直接授权", "info");
    const sec = document.getElementById("syncAuthSection");
    if (sec) sec.classList.remove("done");
    const code = document.getElementById("syncAuthCode");
    if (code) { code.value = ""; code.focus(); }
    loadSyncStatus();
  } catch (e) {
    showToast("清除授权失败: " + e.message, "err");
  }
}
