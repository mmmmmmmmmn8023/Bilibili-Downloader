/**
 * app.js - 前端交互逻辑
 * =====================
 * 负责：搜索UP主、展示视频/动态列表、触发下载、轮询进度
 */

// 全局状态
let currentData = null;   // 当前搜索结果
let currentTab = "dynamics"; // 当前选中的标签（视频标签已移除，默认「全部」）
let cookie = "";           // 本页面持有的 SESSDATA（安全改造后通常为空，由后端兜底）
let serverHasCookie = false; // 服务端库里是否已保存 SESSDATA（前端不再拿明文）
let downloadTasks = {};    // 下载任务进度
let dlRenderedIds = [];    // 上一轮渲染的任务 id 顺序（增量渲染用，避免整表重绘）
let dlTaskVersions = {};   // {task_id: _v} 本地已知版本表，供 /api/status 增量拉取
let prevActiveCount = 0;   // 上一轮"进行中"任务数（用于完成提示判定）
let pollTimer = null;      // 轮询定时器
let downloadedItems = new Set();  // 已下载记录：{data-dyid}|{bvid} 键集合
let autoUpList = [];              // 监控UP主列表 [{uid, name, enabled}]（自动化下载弹窗共用）
const dlInflightKeys = new Set(); // 提交下载请求中的目标，防双击/请求中断后重复提交
const doneTasksNoMappingHandled = new Set(); // 已处理过的「无本地映射」终态任务（重载前提交的任务）

function markDownloaded(dataDyid, bvid) {
  if (dataDyid && dataDyid !== "0") downloadedItems.add("dy:" + dataDyid);
  if (bvid && bvid !== "0") downloadedItems.add("bv:" + bvid);
}
function unmarkDownloaded(dataDyid, bvid) {
  if (dataDyid && dataDyid !== "0") downloadedItems.delete("dy:" + dataDyid);
  if (bvid && bvid !== "0") downloadedItems.delete("bv:" + bvid);
}
function isDownloadedCheck(dataDyid, bvid) {
  if (dataDyid && dataDyid !== "0" && downloadedItems.has("dy:" + dataDyid)) return true;
  if (bvid && bvid !== "0" && downloadedItems.has("bv:" + bvid)) return true;
  return false;
}

// 分页状态
let currentUid = "";        // 当前搜索的UID
let currentVideoPage = 1;   // 当前视频页码
let videoPerPage = 12;      // 每页视频数（与「我的」页面一致，4 列 × 3 行）
let videoTotal = 0;         // 视频总数
// 已成功加载的视频页缓存：{page: videos[]}，命中缓存直接渲染、不重复请求；
// 同时作为深页请求失败时的数据兜底，避免整页空白/回退到第1页。
let videoPageCache = {};

// 动态分页状态（每页10条，点下一页才向后拉一批，避免一次性狂拉触发B站风控）
let currentDynPage = 1;     // 当前动态页码
let dynPerPage = 12;        // 每页动态数（与B站 feed/space 原生批次对齐）
let dynHasMore = false;     // 缓冲里是否还有更多
let dynLoaded = 0;          // 缓冲累计已加载条数
let dynImageText = 0;       // 缓冲里图文(type==image)条数（简介里展示）
let dynTypeFilter = "全部"; // 动态类型筛选（全部/投稿视频/动态视频/充电专属/图文/文字/转发…），按 dy-type 分类
let dynTypeCounts = {};     // 整个已加载缓冲的各类型计数（筛选栏用，服务端返回）
let dynFilteredLoaded = 0;  // 当前筛选类型在缓冲里的总条数（筛选分页用）


// 可选批量下载
let selectedVideos = new Set();   // 勾选的视频bvid
let selectedDynamics = new Set(); // 勾选的动态id

// 下载任务→项目映射（用于检测下载成功后标记"已下载"）
let taskItemMap = {};  // { task_id: { type: "video"|"dynamic", id: "bvid"|dynamic_id } }

// ==================== B站登录门禁（前端侧）====================
// 后端只判「是否填了 SESSDATA」，空值直接 412；前端这里补上「填了但确认失效」的拦截。
// 关键约束（用户确认）：只有 verifyCookie() 明确得到 reason=expired 才设 __biliExpired=true；
// 风控 blocked / 网络 error 一律放行+警告，绝不误判成登录失效。
// /api/up_card 是免 SESSDATA 的头像兜底接口，故意不放进拦截名单。
const _BILI_GATE_PATHS = [
  "/api/search", "/api/videos", "/api/dynamics", "/api/video_pages", "/api/video_page_counts",
  "/api/self", "/api/watchlater", "/api/favorites",
  "/api/download/video", "/api/download/dynamic", "/api/auto/status",
];
function _isBiliGateUrl(url) {
  try {
    const p = new URL(String(url), location.href).pathname;
    return _BILI_GATE_PATHS.indexOf(p) !== -1;
  } catch (e) { return false; }
}
function _biliGatePrompt(msg) {
  try { showToast(msg || "请先设置 B站 SESSDATA 或扫码登录"); } catch (e) {}
  try { openAccountModal(); } catch (e) {}
}
const _nativeFetch = window.fetch.bind(window);

// localStorage 安全封装：Safari 隐私模式 / 禁用 Cookie / 配额满时，访问
// localStorage 会直接抛异常（SecurityError / QuotaExceededError）。
// 此前有 7 处裸调用，其中 initApp() 里的 getItem("bilibili_sessdata") 一旦抛出，
// 整个初始化流程会静默中断 —— 表现为页面卡在登录门或白屏，且没有任何提示。
// 统一走这三个封装：读失败返回默认值，写失败静默忽略（缓存丢了不影响主流程）。
function _lsGet(key, dflt = "") {
  try { const v = localStorage.getItem(key); return v === null ? dflt : v; }
  catch (e) { return dflt; }
}
function _lsSet(key, val) {
  try { localStorage.setItem(key, val); return true; } catch (e) { return false; }
}
function _lsDel(key) {
  try { localStorage.removeItem(key); return true; } catch (e) { return false; }
}

function _apiToken() {
  try { return localStorage.getItem("bili_token_input") || ""; } catch (e) { return ""; }
}
window.fetch = async function (url, options) {
  let path = "";
  try { path = new URL(String(url), location.href).pathname; } catch (e) {}
  if (path.indexOf("/api/") === 0) {
    const tok = _apiToken();
    if (tok) {
      options = options || {};
      const h = new Headers(options.headers || {});
      if (!h.has("X-Access-Token")) h.set("X-Access-Token", tok);
      options = Object.assign({}, options, { headers: h });
    }
  }
  const gated = _isBiliGateUrl(url);
  if (gated && window.__biliExpired === true) {
    _biliGatePrompt("SESSDATA 已失效，请重新设置或扫码登录");
    return new Response(JSON.stringify({
      error: "SESSDATA 已失效，请重新设置或扫码登录",
      code: -101,
      need_bili_login: true,
    }), { status: 412, headers: { "Content-Type": "application/json" } });
  }
  const resp = await _nativeFetch(url, options);
  // token 失效/未登录：清 token 并弹登录门，避免把 401 响应当正常数据处理。
  // /api/login 自身的 401 是「账号或密码错误」，由 submitLogin 显示错误，不弹登录门。
  if (resp.status === 401 && path.indexOf("/api/login") === -1) {
    try { localStorage.removeItem("bili_token_input"); } catch (e) {}
    try { document.getElementById("loginOverlay").classList.add("show"); } catch (e) {}
    return new Response(JSON.stringify({ error: "登录已失效，请重新登录" }), {
      status: 401, headers: { "Content-Type": "application/json" }
    });
  }
  if (gated && resp.status === 412) {
    try {
      const d = await resp.clone().json();
      if (d && d.need_bili_login) _biliGatePrompt();
    } catch (e) {}
  }
  return resp;
};

// ==================== 初始化（页面加载时自动读取保存的SESSDATA）====================

async function initApp() {
  // 先同步服务端下载偏好（唯一权威），确保 _dlTypes 读到的是服务端值
  await syncDownloadPrefs();
  // 1. 先从localStorage读取
  const saved = _lsGet("bilibili_sessdata");
  if (saved) {
    cookie = saved;
    updateCookieStatus();
  }
  // 2. 查服务端是否已保存 SESSDATA（如果localStorage没有）
  //    安全改造：/api/config 不再返回明文，只返回 has_sessdata / sessdata_masked。
  //    前端保持 cookie=""，所有请求由后端从数据库兜底读取登录态。
  if (!cookie) {
    try {
      const resp = await fetch("/api/config");
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (data.has_sessdata) {
        serverHasCookie = true;
        updateCookieStatus();
      }
    } catch (e) {
      // 忽略
    }
  }
  // 3. 加载「已下载」索引（只取 id 两列，不再整份拉历史）
  await refreshDownloadedIndex();
  // 4. 验证 SESSDATA 是否有效（让用户一打开就知道状态，后端会从配置兜底读取）
  verifyCookie();
  // 5. 填充 navbar 上的登录用户头像（『我的』入口）
  loadSelfChip();
  // 6. 加载常用UP主列表（localStorage 持久化）
  loadFavUps();
  // 7. 每 5 分钟自动复检一次，SESSDATA 过期时能实时反映到状态灯
  renderDownloadPanel(); // 初始化下载面板（空闲态统计）
  renderDownloadTypeCheckboxes(); // 预渲染下载类型复选框（与 TAB 栏同步，默认全选；打开设置时再用服务端配置覆盖）
  if (!window.__cookieWatchTimer) {
    window.__cookieWatchTimer = setInterval(verifyCookie, 5 * 60 * 1000);
  }
  // 8. 常驻轮询自动化下载实时日志（即使弹窗关闭也更新右下角状态）
  startAutoLogPolling();
  // 直播录制状态：启动即轮询，保证监控列表上的「录制中」标记能显示出来
  startLivePoll();
  // 9. 页面一加载就常驻轮询下载任务面板。
  //    否则硬刷(Ctrl+F5)后若没手动点过下载，轮询不会启动，
  //    此时「立即检查」自动下发的任务虽已写入服务端 download_tasks，
  //    但前端镜像为空 → 面板显示「暂无下载任务」。
  startPolling();
  // 10. 首次打开且前后端都没有 cookie → 弹出设置弹窗
  if (!cookie && !serverHasCookie) openAccountModal();
}

// ==================== 搜索 ====================

let _searchTimer = null;  // 0.5s 防抖，避免快速连击搜索

// 从输入里提取 UID：纯数字，或 space.bilibili.com/123 之类的主页链接。
// 规则必须与服务端 BilibiliAPI.parse_uid 保持一致，否则前端放行、后端报错。
async function doSearch() {
  const input = document.getElementById("searchInput");
  const query = input.value.trim();
  if (!query) {
    await askNotice({ message: "请输入 UP 主 UID、主页链接或昵称" });
    return;
  }
  // 不再强制要求 UID / 链接格式：不是这两种就按「昵称」搜索。
  // 原来这里直接拦下来提示"只能填 UID 或主页链接"，把按名字找人的需求挡在门外。
  if (_searchTimer) clearTimeout(_searchTimer);
  const btn = document.getElementById("searchBtn");
  btn.disabled = true;
  btn.textContent = "...";
  _searchTimer = setTimeout(() => {
    _searchTimer = null;
    searchByQuery(query);
  }, 500);
}

// 渲染「按昵称搜索」的候选 UP 主列表。
// 每项点击后以该 UID 重新搜索，走的是与直接填 UID 完全相同的流程，
// 因此后续的视频/动态/下载逻辑不需要任何特殊处理。
function renderUserCandidates(keyword, candidates) {
  const content = document.getElementById("content");
  if (!content) return;
  const rows = candidates.map((u) => {
    const uid = String(u.uid || "");
    const name = escapeHtml(u.name || ("UID:" + uid));
    const init = escapeHtml((u.name || "?").slice(0, 1));
    const avatar = u.face
      ? `<img class="uc-avatar" src="${escapeAttr(u.face)}" loading="lazy"
              onerror="this.style.display='none';var p=this.nextElementSibling;if(p)p.style.display='flex';">
         <span class="uc-avatar uc-avatar-fb" style="display:none;">${init}</span>`
      : `<span class="uc-avatar uc-avatar-fb">${init}</span>`;
    // 粉丝数/投稿数：接口偶尔缺字段，缺了就不显示，不留 "undefined"
    const meta = [];
    if (u.fans) meta.push(`粉丝 ${fmtCount(u.fans)}`);
    if (u.videos) meta.push(`投稿 ${fmtCount(u.videos)}`);
    const metaHtml = meta.length ? `<span class="uc-meta">${meta.join(" · ")}</span>` : "";
    const signHtml = u.sign ? `<div class="uc-sign">${escapeHtml(u.sign)}</div>` : "";
    return `<div class="uc-item" onclick='searchByQuery(${jsAttr(uid)})' title="点击查看 ${escapeAttr(u.name || uid)}">
      ${avatar}
      <div class="uc-body">
        <div class="uc-top"><span class="uc-name">${name}</span>${metaHtml}</div>
        <div class="uc-uid">UID: ${escapeHtml(uid)}</div>
        ${signHtml}
      </div>
      <button class="btn-favup" onclick='event.stopPropagation();addUp(${jsAttr(uid)}, ${jsAttr(u.name || "")}, ${jsAttr(u.face || "")})'>收藏</button>
    </div>`;
  }).join("");
  content.innerHTML = `
    <div class="uc-head">
      按昵称「${escapeHtml(keyword)}」找到 ${candidates.length} 个 UP 主，点击选择：
    </div>
    <div class="uc-list">${rows}</div>
  `;
}

// 大数字缩写：12345 → 1.2万，便于在候选行里显示粉丝数
function fmtCount(n) {
  const v = Number(n) || 0;
  if (v >= 100000000) return (v / 100000000).toFixed(1).replace(/\.0$/, "") + "亿";
  if (v >= 10000) return (v / 10000).toFixed(1).replace(/\.0$/, "") + "万";
  return String(v);
}

// 按 BV 号展示视频卡（搜索框直接填 BV 时走这条路径）。
// 不走 UP 主搜索流程：没有 UP 主信息、没有动态/分页，只把输入里的 BV 逐个取信息展示，
// 每张卡都能直接下载（复用 downloadVideo，与其它入口完全一致）。
let bvResultVideos = [];   // 当前 BV 结果集的镜像，供勾选/下载回调按 bvid 查找

async function showVideosByBvids(bvids) {
  const btn = document.getElementById("searchBtn");
  document.getElementById("userCard").style.display = "none";
  document.getElementById("tabs").style.display = "none";
  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="loading">
      <div class="spinner"></div>
      正在获取 ${bvids.length} 个视频信息…
    </div>
  `;
  try {
    const url = `/api/video_infos?bvids=${encodeURIComponent(bvids.join(","))}`;
    const resp = await fetch(url);
    const data = await resp.json();
    if (data.error && !(data.infos && data.infos.length)) {
      content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    const infos = data.infos || [];
    const missing = data.missing || [];
    bvResultVideos = infos;
    // 同步「已下载」本地索引用的状态：后端已带回 downloaded 字段，这里直接采用
    content.innerHTML = renderBvCards(infos, missing, bvids.length);
    // 顺序：内容渲染完再探测多P，让「分P」按钮按实际情况出现
    queueMicrotask(revealMultiP);
  } catch (e) {
    content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>获取失败: ${escapeHtml(e.message)}</div></div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "搜索"; }
  }
}

// 渲染 BV 结果卡片。结构刻意与 renderVideos 的卡片保持一致，
// 这样样式完全复用，不引入新的 CSS。
function renderBvCards(infos, missing, requestedCount) {
  const head = `<div class="uc-head">识别到 ${requestedCount} 个 BV 号，成功获取 ${infos.length} 个${missing.length ? `，失败 ${missing.length} 个` : ""}</div>`;
  if (!infos.length) {
    const list = missing.map((b) => `<code>${escapeHtml(b)}</code>`).join("、");
    return head + `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div>
      <div>没能获取到任何视频信息${list ? `<br><small style="color:#8b949e">${list}</small>` : ""}<br>
      <small style="color:#8b949e">请确认 BV 号是否正确、视频是否已删除或需要登录</small></div></div>`;
  }
  const cards = infos.map((v) => {
    const date = v.created ? new Date(v.created * 1000).toLocaleDateString("zh-CN") : "";
    videoTitleById[v.bvid] = v.title;
    const isDl = v.downloaded || isDownloadedCheck("0", v.bvid);
    const dlBtn = isDl
      ? `<button class="btn-download downloaded" disabled>已下载</button>`
      : `<button class="btn-download" onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, undefined, false, undefined, "普通视频")'>下载视频</button>`;
    const direct = `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`;
    const pagesBtn = `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`;
    const dd = v.pages_count > 1 ? `<span class="dy-duration">${v.pages_count}P</span>` : "";
    const owner = v.owner_name
      ? `<div class="uc-uid">UP: ${escapeHtml(v.owner_name)}</div>` : "";
    return `
    <div class="card video-card ${selectedVideos.has(v.bvid) ? "selected" : ""}" data-bvid="${escapeAttr(v.bvid)}">
      <div class="check-col"></div>
      <div class="vc-cover-wrap">
        <img class="thumb" src="${escapeAttr(thumbUrl(v.cover, 320))}" alt="${escapeAttr(v.title)}" title="${escapeAttr(v.title)}" loading="lazy"
             onerror="this.style.opacity=0.3">
        ${dd}
      </div>
      <div class="info">
        <div class="dy-content"><div class="vtitle">${escapeHtml(v.title)}</div></div>
        ${owner}
        <div class="meta">
          <span><svg class="i"><use href="#ic-clock"/></svg>${formatDuration(v.duration)}</span>
          <span>${date}</span>
        </div>
        <div class="dy-actions">${pagesBtn}${direct}${dlBtn}</div>
      </div>
    </div>`;
  }).join("");
  const missNote = missing.length
    ? `<div class="uc-head" style="color:#f0883e">未获取到：${missing.map((b) => `<code>${escapeHtml(b)}</code>`).join("、")}</div>`
    : "";
  return head + missNote + `<div class="video-grid">${cards}</div>`;
}

// 从输入中提取 BV 号（与后端 BilibiliAPI.extract_bvids 同一规则）。
// 用途：搜索框里填 BV（单个或多个）时，直接出视频卡而不是走 UP 主搜索。
function extractBvids(text) {
  const out = [], seen = new Set();
  const re = /BV[1-9A-HJ-NP-Za-km-z]{10}/g;
  let m;
  const raw = String(text || "");
  while ((m = re.exec(raw)) !== null) {
    if (!seen.has(m[0])) { seen.add(m[0]); out.push(m[0]); }
  }
  return out;
}

// 核心搜索逻辑（输入框与「常用UP主」列表共用）
async function searchByQuery(query) {
  // 输入里含 BV 号 → 直接出视频卡（支持单个/多个，也可混着分享链接）。
  // 优先级放在 UID/昵称判定之前：BV 号是强特征，不存在歧义。
  const bvids = extractBvids(query);
  if (bvids.length) {
    const input0 = document.getElementById("searchInput");
    if (input0) input0.value = bvids.join(" ");
    await showVideosByBvids(bvids);
    return;
  }
  // 允许昵称：不再要求必须是 UID / 主页链接，非这两种格式由后端按名称搜索候选。
  const input = document.getElementById("searchInput");
  if (input) input.value = query;  // 回显当前查询（点常用UP主时输入框显示其UID）
  const btn = document.getElementById("searchBtn");
  btn.disabled = true;
  btn.textContent = "搜索中...";
  document.getElementById("userCard").style.display = "none";
  document.getElementById("tabs").style.display = "none";
  document.getElementById("content").innerHTML = `
    <div class="loading">
      <div class="spinner"></div>
      正在搜索，请稍候...
    </div>
  `;

  try {
    const url = `/api/search?query=${encodeURIComponent(query)}`;
    const resp = await fetch(url);
    const data = await resp.json();

    // 按昵称搜索：后端返回候选列表而非某个 UP 主的详情。
    // 此时渲染选择列表，用户点一个再走正常流程（以该 uid 重新搜索）。
    if (data.mode === "user_candidates") {
      renderUserCandidates(data.keyword || query, data.candidates || []);
      return;
    }

    if (data.error) {
      document.getElementById("content").innerHTML = `
        <div class="empty"><div class="icon"><svg class="i"><use href="#ic-frown"/></svg></div><div>${escapeHtml(data.error)}</div></div>
      `;
      return;
    }

    currentData = data;
    currentData.video_limited = data.video_limited || false;
    currentData.video_fallback = data.video_fallback || false;
    currentUid = data.user && data.user.uid ? String(data.user.uid) : "";
    videoTotal = data.video_total || data.videos.length;
    currentVideoPage = 1;
    videoPageCache = {};   // 新搜索重置视频页缓存，避免混入上一个UP主的数据
    // 动态分页状态初始化（首屏后端已拉好第1页）
    currentDynPage = 1;
    dynHasMore = !!data.dyn_has_more;
    dynLoaded = data.dyn_loaded || 0;
    dynImageText = data.dyn_image_text || 0;
    dynTypeFilter = restoreDynFilter();            // 恢复上次筛选状态
    dynTypeCounts = data.dyn_type_counts || {};   // 整个缓冲的类型计数（筛选栏用）
    dynFilteredLoaded = dynLoaded;
    selectedVideos.clear();
    selectedDynamics.clear();
    renderUser(data.user, data.live);
    renderCounts(videoTotal, dynLoaded);
    document.getElementById("tabs").style.display = "flex";
    switchTab(currentTab);

    // 搜索成功后启用「收藏当前」按钮
    const addBtn = document.getElementById("favUpAddBtn");
    if (addBtn) addBtn.disabled = !(currentData && currentData.user && currentData.user.uid);

    // 如果有部分失败的警告，在顶部显示提示
    if (data.warnings && data.warnings.length > 0) {
      const warnDiv = document.createElement("div");
      warnDiv.style.cssText = "padding:10px 15px;margin:10px 0;border-radius:8px;background:#1c2128;border:1px solid #f0883e;color:#f0883e;font-size:13px;";
      warnDiv.innerHTML = `<b><svg class="i"><use href="#ic-alert"/></svg>部分功能受限：</b><br>${data.warnings.map(escapeHtml).join("<br>")}<br><br>建议在右上角设置Cookie后重试。`;
      document.getElementById("content").insertBefore(warnDiv, document.getElementById("content").firstChild);
    }
  } catch (e) {
    document.getElementById("content").innerHTML = `
      <div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>请求失败: ${escapeHtml(e.message)}</div></div>
    `;
  } finally {
    btn.disabled = false;
    btn.textContent = "搜索";
  }
}

// ==================== 常用UP主 ====================
// [{uid, name, face}]：以服务端库内的 fav_ups 为准（按账号隔离），
// 本地 localStorage 只做首屏缓存 —— 换浏览器/换设备登录同一账号，列表还在。
let favUps = [];
const FAV_UP_LIMIT = 30;

function readLocalFavUps() {
  try {
    const arr = JSON.parse(localStorage.getItem("bilibili_fav_ups") || "[]");
    return Array.isArray(arr) ? arr : [];
  } catch (e) {
    return [];
  }
}

function normalizeFavUps(arr) {
  return (Array.isArray(arr) ? arr : [])
    .filter((u) => u && String(u.uid || "").trim())
    .map((u) => ({
      uid: String(u.uid),
      name: u.name || ("UID:" + u.uid),
      face: /^https?:\/\//i.test(u.face || "") ? u.face : "",
    }))
    .slice(-FAV_UP_LIMIT);
}

function loadFavUps() {
  favUps = normalizeFavUps(readLocalFavUps());
  renderFavUps();
  syncFavUpsFromServer();  // 异步：以服务端为准
}

async function syncFavUpsFromServer() {
  try {
    const resp = await fetch("/api/config");
    if (!resp.ok) return;
    const cfg = await resp.json();
    if (Array.isArray(cfg.fav_ups)) {
      favUps = normalizeFavUps(cfg.fav_ups);
      _lsSet("bilibili_fav_ups", JSON.stringify(favUps));
      renderFavUps();
    } else if (favUps.length) {
      // 老用户：服务端还没有这份列表，把本地已有的迁移上去
      persistFavUps();
    }
  } catch (e) {
    // 网络异常时继续用本地缓存
  }
  refillMissingFaces();
}

// 头像兜底：SESSDATA 失效时 get_user_info() 只给昵称没有头像，
// 用免登录的 /api/up_card 把缺口补回来。每轮最多 6 个，失败的冷却 24 小时。
let _favFaceRetryAt = {};
async function refillMissingFaces() {
  const now = Date.now();
  const missing = favUps.filter((u) => {
    if (u.face) return false;
    return now >= (_favFaceRetryAt[u.uid] || 0);
  }).slice(0, 6);
  if (!missing.length) return;
  let changed = false;
  for (const u of missing) {
    try {
      const resp = await fetch("/api/up_card?mid=" + encodeURIComponent(u.uid));
      if (!resp.ok) { _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000; continue; }
      const d = await resp.json();
      if (d.ok && d.face && /^https?:\/\//i.test(d.face)) {
        u.face = d.face;
        if (!u.name && d.name) u.name = d.name;
        changed = true;
      } else {
        _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
      }
    } catch (e) {
      _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
    }
  }
  if (changed) { renderFavUps(); persistFavUps(); }
}

// 列表变化后：本地缓存 + 上报服务端（失败不影响界面使用）
function persistFavUps() {
  const payload = normalizeFavUps(favUps);
  favUps = payload;
  try { localStorage.setItem("bilibili_fav_ups", JSON.stringify(payload)); } catch (e) {}
  fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fav_ups: payload }),
  }).catch(() => {});
}

function renderFavUps() {
  const box = document.getElementById("favUpList");
  if (!box) return;
  if (!favUps.length) {
    box.innerHTML = `<span class="fav-up-empty">还没有收藏的UP主，搜索后点「收藏当前」即可加入</span>`;
    return;
  }
  const items = favUps.map((u) => {
    const uid = String(u.uid);
    const init = (u.name || "?").slice(0, 1);
    const placeholder = `<span class="fav-up-avatar" style="display:${u.face ? "none" : "flex"};align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:12px;">${escapeHtml(init)}</span>`;
    const face = u.face
      ? `<img class="fav-up-avatar" src="${escapeAttr(u.face)}" onerror="var p=this.nextElementSibling;if(p){this.style.display='none';p.style.display='flex';}else{this.style.visibility='hidden';}">` + placeholder
      : placeholder;
    const name = escapeHtml(u.name || ("UID:" + uid));
    return `<div class="fav-up-item" onclick='searchByQuery(${jsAttr(uid)})' title="${escapeAttr(u.name || ("UID:" + uid))}">
      ${face}
      <span class="fav-up-name">${name}</span>
      <span class="fav-up-del" onclick='event.stopPropagation();removeFavUp(${jsAttr(uid)})' title="移除"><svg class="i"><use href="#ic-x"/></svg></span>
    </div>`;
  });
  box.innerHTML = items.join("");
  // 判断是否超过两行：折叠态下 scrollHeight > clientHeight 说明内容溢出，
  // 需要显示「更多」按钮；否则隐藏。展开态下始终显示「收起」。
  const moreBtn = document.getElementById("favUpMore");
  if (moreBtn) {
    if (box.classList.contains("expanded")) {
      moreBtn.classList.add("visible");
      moreBtn.textContent = "收起";
    } else {
      const overflow = box.scrollHeight > box.clientHeight + 1;
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.textContent = "更多";
    }
  }
}

function toggleFavUpExpand() {
  const box = document.getElementById("favUpList");
  if (!box) return;
  box.classList.toggle("expanded");
  // 重算「更多/收起」按钮显隐
  const moreBtn = document.getElementById("favUpMore");
  if (box.classList.contains("expanded")) {
    if (moreBtn) { moreBtn.classList.add("visible"); moreBtn.textContent = "收起"; }
  } else {
    const overflow = box.scrollHeight > box.clientHeight + 1;
    if (moreBtn) {
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.textContent = "更多";
    }
  }
}

function addUp(uid, name, face) {
  uid = String(uid || "").trim();
  if (!uid) return;
  const existed = favUps.some((x) => String(x.uid) === uid);
  // 去重（按 uid）
  favUps = favUps.filter((x) => String(x.uid) !== uid);
  // 已收藏过 → 置顶（放到数组开头，列表顶部）；新收藏 → 置底（数组末尾）
  const entry = { uid, name: name || ("UID:" + uid), face: face || "" };
  if (existed) {
    favUps.unshift(entry);
  } else {
    favUps.push(entry);
  }
  // 超出上限时裁掉最旧的。以前这里是纯静默截断：用户看到「收藏成功」，
  // 却不知道列表顶部某个 UP 被挤掉了（也是一种"移除"，同样需要告知）。
  let evicted = "";
  if (favUps.length > FAV_UP_LIMIT) {
    const dropped = favUps.slice(0, favUps.length - FAV_UP_LIMIT);
    evicted = dropped.map((x) => x.name || ("UID:" + x.uid)).join("、");
    favUps = favUps.slice(-FAV_UP_LIMIT);  // 最多保留 30 个，保留最新的末尾 30 个
  }
  persistFavUps();
  renderFavUps();
  if (evicted) {
    showToast(`已收藏 ${name || uid}；超出 ${FAV_UP_LIMIT} 个上限，已移出最早收藏的 ${evicted}`);
  } else {
    showToast(existed ? "已置顶 · " + (name || ("UID:" + uid)) : "收藏成功 · " + (name || ("UID:" + uid)));
  }
}

function addCurrentUp() {
  if (!currentData || !currentData.user || !currentData.user.uid) {
    askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  const u = currentData.user;
  addUp(u.uid, u.name, u.face);
}

async function removeFavUp(uid) {
  const u = favUps.find((x) => String(x.uid) === String(uid));
  const label = u ? (u.name || ("UID:" + uid)) : ("UID:" + uid);
  // 二次确认（站内弹窗）：移除立即生效、无撤销入口（要加回得重新搜索再点「收藏当前」），
  // 胶囊上那个叉号又紧挨着整块点击区（点胶囊会触发搜索），误触概率不低。
  const ok = await askConfirm({
    title: "移除常用UP主",
    message: `确定从「常用UP主」移除 ${label} 吗？`,
    foot: "不会取消对它的自动下载监控，只是移出这个快捷列表。",
    okText: "移除",
    danger: true,
  });
  if (!ok) return;
  favUps = favUps.filter((x) => String(x.uid) !== String(uid));
  persistFavUps();
  renderFavUps();
}

// ==================== 渲染 ====================

// B站图片CDN缩略图：在 hdslb.com 图片 URL 末尾追加 @<width>w.webp 等比缩放参数，
// 卡片缩略显示用，点击预览/下载仍用原图 URL。已带处理参数(@)或查询串、非 hdslb、gif 等不动。
// 规范化图片 URL：统一成 https 绝对地址。
// 必须处理三种输入（B站 各接口给的形式不一致，实测都出现过）：
//   1. https://host/...  原样
//   2. http://host/...   升到 https（HTTPS 页面下否则会被 Mixed Content 拦截）
//   3. //host/...        协议相对 URL —— 浏览器在 <img> 里能补全，但
//      以前的 thumbUrl 只放行 ^https?:// ，这类会被判成非法而返回 ""，
//      导致「搜索结果里的头像/封面整块空白」。用户搜索 API 返回的 upic
//      恰好就是 // 开头，所以按昵称搜索时头像必然不显示。
// 非 http(s) 协议（javascript:/data: 等）返回 ""，保持既有 XSS 防护。
function normalizeImageUrl(url) {
  const raw = String(url == null ? "" : url).trim();
  if (!raw) return "";
  if (/^\/\//.test(raw)) return "https:" + raw;          // 协议相对 → https 绝对
  if (/^http:\/\//i.test(raw)) return raw.replace(/^http:\/\//i, "https://");
  if (/^https:\/\//i.test(raw)) return raw;
  return "";
}

function thumbUrl(url, width = 160) {
  if (!url) return url;
  // 安全 + 协议规范化：非 http(s) 一律回退空串（占位图），
  // 协议相对 URL 补成 https 绝对地址。
  url = normalizeImageUrl(url);
  if (!url) return "";
  try {
    const u = new URL(url);
    if (!/hdslb\.com$/i.test(u.hostname)) return url;
    if (u.pathname.includes("@") || u.search) return url;
    const ext = (u.pathname.split(".").pop() || "").toLowerCase();
    if (!["jpg", "jpeg", "png", "webp"].includes(ext)) return url;
    return url + "@" + width + "w.webp";
  } catch (e) {
    return "";
  }
}

// 秒级时间戳 → "2026年7月26日18时35分"（时/分零补齐，年/月/日不补）
function formatBiliDateTime(ts) {
  const dt = new Date(ts * 1000);
  const y = dt.getFullYear();
  const mo = dt.getMonth() + 1;
  const d = dt.getDate();
  const h = String(dt.getHours()).padStart(2, "0");
  const mi = String(dt.getMinutes()).padStart(2, "0");
  return `${y}年${mo}月${d}日${h}时${mi}分`;
}

function renderUser(user, live) {
  document.getElementById("userCard").style.display = "block";
  // 头像：有图则显示；加载失败或无图则回退到首字母占位，避免出现空白/破图
  const avatar = document.getElementById("userAvatar");
  const avatarFallback = document.getElementById("userAvatarFallback");
  if (user.face) {
    avatar.src = user.face;
    avatar.style.display = "block";
    if (avatarFallback) avatarFallback.style.display = "none";
  } else {
    avatar.style.display = "none";
    if (avatarFallback) {
      avatarFallback.textContent = (user.name || "?").trim().charAt(0);
      avatarFallback.style.display = "flex";
    }
  }
  document.getElementById("userName").textContent = user.name;
  const uidEl = document.getElementById("userUid");
  if (uidEl) uidEl.textContent = (user.uid != null && user.uid !== 0) ? "UID: " + user.uid : "";
  document.getElementById("userSign").textContent = user.sign || "";
  // 投稿数量：视频数（archive_count，navnum.video 校正）+ 图文数（album_count，navnum.album）
  const vcEl = document.getElementById("userVideoCount");
  if (vcEl) vcEl.textContent = (user.archive_count != null ? user.archive_count : "-");
  const acEl = document.getElementById("userAlbumCount");
  if (acEl) acEl.textContent = (user.album_count != null ? user.album_count : "-");
  // 等级徽章：按需求不展示用户等级，始终隐藏
  const lvEl = document.getElementById("userLevel");
  if (lvEl) lvEl.style.display = "none";
  // 最新投稿：格式 = 「最新投稿 - 完整日期 - 标题」
  const lp = document.getElementById("userLastPost");
  if (lp) lp.textContent = user.last_post ? " - " + formatBiliDateTime(user.last_post) : " -";
  const lpt = document.getElementById("userLastPostTitle");
  if (lpt) {
    if (user.last_post_title) {
      lpt.textContent = " - " + user.last_post_title;
      if (user.last_post_url) {
        lpt.classList.add("clickable");
        lpt.title = "点击直达该投稿";
        lpt.onclick = () => window.open(user.last_post_url, "_blank", "noopener");
      } else {
        lpt.classList.remove("clickable");
        lpt.title = "";
        lpt.onclick = null;
      }
    } else {
      lpt.textContent = "";
      lpt.classList.remove("clickable");
      lpt.title = "";
      lpt.onclick = null;
    }
  }
  syncMonitorBtn();
  renderUserLive(user, live);
}

// 当前直播信息（renderUserLive 写入，openLiveRoom 读取）
let _currentLiveUrl = "";

// 渲染用户卡下方的直播状态卡。
// live 为 null（没直播间/查询失败）或未在直播时直接隐藏 —— 不占位、不显示灰卡。
function renderUserLive(user, live) {
  const card = document.getElementById("userLiveCard");
  if (!card) return;
  _currentLiveUrl = "";
  if (!live || !live.live) { card.classList.add("hidden"); return; }
  const cover = document.getElementById("userLiveCover");
  if (cover) {
    cover.src = normalizeImageUrl(live.cover) || "";
    cover.style.display = "";
  }
  const title = document.getElementById("userLiveTitle");
  if (title) title.textContent = live.title || "直播中";
  _currentLiveUrl = live.url || (live.roomid ? `https://live.bilibili.com/${live.roomid}` : "");
  card.classList.remove("hidden");
}

function openLiveRoom() {
  if (!_currentLiveUrl) return;
  window.open(_currentLiveUrl, "_blank", "noopener");
}

// 用户卡片右上角「监控」按钮：与自动化下载列表共用 autoUpList
function syncMonitorBtn() {
  const btn = document.getElementById("userMonitorBtn");
  if (!btn) return;
  const uid = String(currentUid || "");
  const inList = !!uid && autoUpList.some(u => String(u.uid) === uid);
  btn.textContent = inList ? "已监控" : "+ 监控";
  btn.classList.toggle("added", inList);
  btn.disabled = !uid;
}

async function toggleMonitorCurrentUp() {
  const uid = String(currentUid || "");
  if (!uid) return;
  const idx = autoUpList.findIndex(u => String(u.uid) === uid);
  if (idx >= 0) {
    // 与监控列表里的「×」走同一套确认口径，避免两个入口一个问一个不问
    const uu = autoUpList[idx] || {};
    const lines2 = [];
    if (uu.enabled !== false) lines2.push("不再自动检查 / 下载他的新投稿与动态");
    if (uu.live_record) lines2.push("不再自动录制他的直播");
    const okDel = await askConfirm({
      title: "取消监控",
      message: `确定取消监控 ${uu.name || uid} 吗？`,
      lines: lines2,
      foot: "已下载的文件不受影响。",
      okText: "取消监控",
      danger: true,
    });
    if (!okDel) return;
    autoUpList.splice(idx, 1);
    showToast("已取消监控");
  } else {
    const usr = (currentData && currentData.user) || {};
    const name = usr.name || ("UID:" + uid);
    autoUpList.push({ uid, name, face: usr.face || "", enabled: true });
    showToast("已加入自动下载监控");
  }
  markAutoUidsDirty();
  syncMonitorBtn();
  renderAutoList();
  // 让自动化弹窗下次打开时拉到最新状态
  if (typeof autoStatus === "object") autoStatus = {};
}

function renderCounts(videoCount, dynamicCount) {
  const vc = document.getElementById("videoCount");
  if (vc) vc.textContent = videoCount; // 视频标签已移除，元素可能不存在
  const dc = document.getElementById("dynamicCount");
  if (dc) dc.textContent = dynamicCount; // 「全部投稿」Tab 计数
}

// 显示/隐藏全选框：有内容(视频或动态)时显示。
// 单独成函数，供 switchTab 与 loadDynPage 完成后统一调用，
// 避免 switchTab 在筛选恢复分支 early return 时漏掉显示（selectAllArea 永远 display:none）。
function updateSelectAllVisibility(tab) {
  const selectAllArea = document.getElementById("selectAllArea");
  if (!selectAllArea) return;
  const hasContent = tab === "videos"
    ? (videoTotal > 0)
    : (dynLoaded > 0);
  selectAllArea.style.display = hasContent ? "flex" : "none";
}

function switchTab(tab) {
  currentTab = tab;
  // 点击「全部投稿」Tab 时，若正处于某类型筛选，则回到"全部"视图（该 Tab 即代表全部）
  // 仅当用户主动点 Tab 时触发；doSearch 已先把 dynTypeFilter 重置为"全部"，不会误触发
  if (tab === "dynamics" && dynTypeFilter !== "全部") {
    dynTypeFilter = "全部";
    loadDynPage(1, true);
    return;
  }
  // 更新Tab样式
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === tab);
  });

  // 显示/隐藏全选框（视频或动态有内容时显示）
  updateSelectAllVisibility(tab);

  const content = document.getElementById("content");
  if (!currentData) return;

  if (tab === "videos") {
    content.innerHTML = renderVideos(currentData.videos);
  } else {
    content.innerHTML = renderDynamics(currentData.dynamics);
  }

  // 更新全选框状态
  updateSelectAllCheckbox();
  // 更新已选个数
  updateSelectedCount();
}

// 仅重渲染当前 Tab 内容：保留当前 dynTypeFilter，不重置筛选、不跳 Tab
// 注意：switchTab 在 dynamics 且 dynTypeFilter!=="全部" 时会把筛选重置为"全部"并重新加载，
// 因此"重渲染同一 Tab"（如全选/单一下载完成/历史移除）必须用本函数，否则筛选会被清掉跳回全部投稿
function rerenderCurrentTab() {
  const content = document.getElementById("content");
  if (!content || !currentData) return;
  if (currentTab === "videos") {
    content.innerHTML = renderVideos(currentData.videos);
  } else {
    content.innerHTML = renderDynamics(currentData.dynamics);
  }
  updateSelectAllCheckbox();
  updateSelectedCount();
}

// 只更新视频卡的「已下载」徽标，不重建 content DOM、不跳页、不打断翻页。
// 供下载轮询(pollStatus)在视频 tab 下调用，替代整页 rerenderCurrentTab——
// 后者会用滞后的 currentData.videos / currentVideoPage 重绘，把深页翻页打回旧页或吞掉重试提示。
function refreshVideoDownloadedBadges() {
  if (currentTab !== "videos") return;
  document.querySelectorAll("#content .video-card").forEach((card) => {
    const bvid = card.dataset.bvid;
    if (!bvid || !isDownloadedCheck("0", bvid)) return;
    const btn = card.querySelector(".btn-download");
    if (btn && !btn.classList.contains("downloaded")) {
      btn.classList.add("downloaded");
      btn.disabled = true;
      btn.textContent = "已下载";
    }
    const cb = card.querySelector(".item-checkbox");
    if (cb) cb.remove();
  });
}

// 只更新动态卡的「已下载」徽标，不重建 content DOM、不跳页、不打断翻页/筛选。
// 供下载轮询在 dynamics tab 下调用，替代整页 rerenderCurrentTab（同视频卡耦合 BUG）。
function refreshDynDownloadedBadges() {
  if (currentTab !== "dynamics") return;
  document.querySelectorAll("#content .dynamic-card").forEach((card) => {
    const dyid = card.dataset.dyid;
    const bvid = card.dataset.bvid;
    if (!dyid && !bvid) return;
    const done = isDownloadedCheck(dyid, bvid) || (bvid && isDownloadedCheck("0", bvid));
    if (!done) return;
    const dlBtn = card.querySelector(".btn-download");
    if (dlBtn && !dlBtn.classList.contains("downloaded")) {
      dlBtn.classList.add("downloaded");
      dlBtn.disabled = true;
      dlBtn.textContent = "已下载";
      dlBtn.removeAttribute("onclick");
    }
    // 已下载：把复选框换成占位，保持布局对齐（与 renderDyn 一致）
    const cb = card.querySelector(".item-checkbox");
    if (cb) {
      const ph = document.createElement("span");
      ph.className = "item-checkbox-placeholder";
      cb.replaceWith(ph);
    }
  });
}

// 只更新「我的」视图（稍后再看/收藏夹）视频卡的「已下载」徽标，不重建 selfContent DOM、不跳滚动。
// 供下载轮询在 selfActive 下调用，替代 switchSelfTab 整视图重建（后者还可能误触发网络重拉）。
function refreshSelfDownloadedBadges() {
  const box = document.getElementById("selfContent");
  if (!box) return;
  box.querySelectorAll(".self-card").forEach((card) => {
    const bvid = card.dataset.bvid;
    if (!bvid || !isDownloadedCheck("0", bvid)) return;
    const dlBtn = card.querySelector(".btn-download");
    if (dlBtn && !dlBtn.classList.contains("downloaded")) {
      dlBtn.classList.add("downloaded");
      dlBtn.disabled = true;
      dlBtn.textContent = "已下载";
      dlBtn.removeAttribute("onclick");
    }
  });
}

function renderVideos(videos) {
  if (!videos || videos.length === 0) {
    // 区分「接口受限」与「真没有视频」：受限时提示去动态 Tab 或设置 Cookie
    if (currentData && currentData.video_limited) {
      return `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div><div>视频列表接口受限，暂无可用视频<br><small style="color:#8b949e">可前往【动态】标签查看/下载，或在右上角设置 Cookie 后重试</small></div></div>`;
    }
    return `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>该UP主没有视频</div></div>`;
  }
  const cards = videos
    .map((v) => {
      const date = v.created
        ? new Date(v.created * 1000).toLocaleDateString("zh-CN")
        : "";
      videoTitleById[v.bvid] = v.title;
      const isDl = v.downloaded || isDownloadedCheck("0", v.bvid);
      // 充电专属角标：压在封面右上角，与动态卡共用 .charge-badge 样式
      const chargeBadge = v.charge_only
        ? `<span class="charge-badge">充电专属</span>`
        : "";
      const dlBtn = isDl
        ? `<button class="btn-download downloaded" disabled>已下载</button>`
        : `<button class="btn-download" onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, undefined, false, undefined, getFolderDynType(v))'>下载视频</button>`;
      const direct = v.bvid
        ? `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`
        : "";
      // 分P按钮：默认隐藏，revealMultiP 在后台探测到多P后才显示（单P不显示）
      const pagesBtn = `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`;
      // 复选框：已下载、或「下载设置里禁用了该类型」时不显示。
      // 视频 Tab 一律按「投稿视频」判定（与 batchDownload 的预过滤口径一致），
      // 充电专属视频额外需要「充电专属」开关打开。
      const checkbox = (isDl || !checkDownloadType("投稿视频", !!v.charge_only, true))
        ? ""
        : `<input type="checkbox" class="item-checkbox" data-bvid="${escapeAttr(v.bvid)}" ${selectedVideos.has(v.bvid) ? "checked" : ""} onchange='onVideoCheck(${jsAttr(v.bvid)}, this.checked)'>`;
      return `
      <div class="card video-card ${selectedVideos.has(v.bvid) ? "selected" : ""}" data-bvid="${escapeAttr(v.bvid)}">
        <div class="check-col">${checkbox}</div>
        <div class="vc-cover-wrap">
          <img class="thumb" src="${escapeAttr(thumbUrl(v.cover, 320))}" alt="${escapeAttr(v.title)}" title="${escapeAttr(v.title)}" loading="lazy"
               onerror="this.style.opacity=0.3">
          ${chargeBadge}
        </div>
        <div class="info">
          <div class="dy-content"><div class="vtitle">${escapeHtml(v.title)}</div></div>
          <div class="meta">
            <span><svg class="i"><use href="#ic-clock"/></svg>${v.duration}</span>
            <span>${date}</span>
          </div>
          <div class="dy-actions">${pagesBtn}${direct}${dlBtn}</div>
        </div>
      </div>`;
    })
    .join("");

  // 分页控件
  const totalPages = Math.ceil(videoTotal / videoPerPage);
  const pagination = renderPagination(currentVideoPage, totalPages, "loadVideoPage");
  // 后台探测哪些视频是多P，仅对多P显示 分P 按钮（microtask 在本次渲染写入 DOM 后执行）
  queueMicrotask(revealMultiP);
  // 降级提示条：视频列表接口受限时，当前展示的是动态流中的视频（非完整投稿）
  const fallbackBanner = (currentData && currentData.video_fallback)
    ? `<div class="video-fallback-banner"><svg class="i"><use href="#ic-alert"/></svg>视频列表接口受限，以下为近期视频动态（非完整投稿列表），可到【动态】标签查看全部</div>`
    : "";
  return fallbackBanner + `<div class="video-grid">${cards}</div>` + pagination;
}

// 联合投稿抓取关键词（与 server.py JOINT_SUBMISSION_KEYWORDS 一致）
const JOINT_KEYWORDS = ["合作视频", "联合投稿"];
function isJointSubmission(d) {
  const blob = `${d.title || ""}\n${d.text || ""}`;
  return JOINT_KEYWORDS.some((kw) => blob.includes(kw));
}
// 真实类型标签（不含联合投稿覆盖），用于服务端类型筛选 / 全选匹配，保持与 server._dyn_type_label 一致
function getDynRealType(d) {
  if (d.charge_only) return "充电专属";
  if (d.type_label === "视频" && d.dyn_video_type) return d.dyn_video_type;
  return d.type_label;
}
// 计算动态的类型徽章文字（与 dy-type 徽章一致）：充电专属 > 联合投稿 > 真实类型
function getDynTypeLabel(d) {
  if (d.charge_only) return "充电专属";
  if (isJointSubmission(d)) return "联合投稿";
  if (d.type_label === "视频" && d.dyn_video_type) return d.dyn_video_type;
  return d.type_label;
}
// 判断某条动态是否匹配指定筛选（联合投稿为互斥分类：联合动态不归入真实类型筛选）
function dynMatchesFilter(d, filter) {
  if (filter === "联合投稿") return isJointSubmission(d);
  if (isJointSubmission(d)) return false; // 联合投稿互斥：联合动态只在「联合投稿」筛选里出现
  return getDynRealType(d) === filter;
}
// 下载类型标签：联合投稿作为独立下载分类，与真实类型正交（充电专属仍最高优先级）
// 用于 checkDownloadType / 批量下载 / 下载全部 的下载许可判定。
function getDynDownloadLabel(d) {
  // 和卡片显示的 typeLabel 保持一致，直接用 getDynTypeLabel
  return getDynTypeLabel(d);
}

// 点击筛选按钮：TAB 级筛选——由服务端在整个已加载缓冲里过滤并重新分页（不是只筛当前页）
function setDynFilter(label) {
  // 再次点击当前已激活的胶囊 → 取消筛选，回到「全部」（避免筛选"卡住"无法退出）
  if (dynTypeFilter === label) {
    dynTypeFilter = "全部";
    updateDynFilterState();
    loadDynPage(1, true);
    return;
  }
  dynTypeFilter = label;
  updateDynFilterState();
  loadDynPage(1, true); // 切换筛选后回到第 1 页（强制请求，跳过"没有更多"守卫）
}

// 记住筛选状态到浏览器存储 + 同步 URL hash
function updateDynFilterState() {
  try {
    sessionStorage.setItem("dynTypeFilter", dynTypeFilter);
  } catch (e) { /* 忽略 */ }
  // URL hash 锚点同步（方便从外部直达）
  if (dynTypeFilter && dynTypeFilter !== "全部") {
    location.hash = encodeURIComponent(dynTypeFilter);
  } else {
    history.replaceState(null, "", location.pathname + location.search);
  }
}

// 读取筛选状态
function restoreDynFilter() {
  // 白名单校验：URL hash 是外部可控输入（谁都能发个链接过来），
  // 不校验就原样回填到 filter 变量，会顺着 setDynFilter(label) 拼进 onclick 属性。
  // 只接受 DYN_CATEGORIES 里的值或「全部」，其余一律丢弃。
  const isKnown = (v) => v === "全部" || DYN_CATEGORIES.includes(v);
  // 优先 URL hash（外部直达），其次浏览器存储
  let filter = "全部";
  if (location.hash) {
    try {
      const raw = decodeURIComponent(location.hash.slice(1));
      filter = isKnown(raw) ? raw : "全部";
    } catch (e) { /* 忽略 */ }
  } else {
    try {
      const stored = sessionStorage.getItem("dynTypeFilter") || "全部";
      filter = isKnown(stored) ? stored : "全部";
    } catch (e) { /* 忽略 */ }
  }
  return filter;
}

// ===== 分类单一数据源：TAB 栏筛选胶囊 与 下载类型复选框 都从这里派生 =====
// 修改这里一处，TAB 栏和下载设置会自动同步，无需再改两处。
// 「转发」既用于 TAB 筛选也是可下载分类；分类列表与 TAB 栏完全一致（无「未知」兜底）。
const DYN_CATEGORIES = ["投稿视频", "动态视频", "充电专属", "图文", "文字", "专栏", "转发", "联合投稿", "未知"];

// 下载类型 = TAB 栏分类完全一致（同一份 DYN_CATEGORIES，含「转发」「未知」）
function getDownloadTypeCategories() {
  return [...DYN_CATEGORIES];
}

// 动态渲染下载类型复选框（从 DYN_CATEGORIES 派生，与 TAB 栏同步）
function renderDownloadTypeCheckboxes(selectedTypes) {
  const group = document.getElementById("typeCheckGroup");
  if (!group) return;
  const cats = getDownloadTypeCategories();
  const sel = new Set((selectedTypes && selectedTypes.length) ? selectedTypes : getDownloadTypeCategories()); // 未传/空 → 默认全选
  group.innerHTML = cats.map((c) =>
    `<label class="type-check-item"><input type="checkbox" value="${c}" ${sel.has(c) ? "checked" : ""}> ${c}</label>`
  ).join("");
}

function renderDynamics(dynamics) {
  dynamics = dynamics || [];
  // ===== 类型筛选栏（TAB 级）：计数来自整个已加载缓冲（服务端 type_counts），不是本页 =====
  const typeCounts = dynTypeCounts || {};
  // 动态展示：只显示当前缓冲里 count>0 的类型（避免 0 计数胶囊占位；类型随加载逐步出现）
  // 顺序取自单一数据源 DYN_CATEGORIES（与下载类型复选框同步）
  const preferredOrder = DYN_CATEGORIES;
  // 排除服务端可能漏出的退化标签（如空 dyn_video_type 退化出的「视频」、缺 type_label 的「其他」）
  const hiddenLabels = new Set(["视频", "其他"]);
  const labels = preferredOrder
    .filter((l) => !hiddenLabels.has(l) && (typeCounts[l] || 0) > 0)
    .concat(
      Object.keys(typeCounts).filter(
        (l) => !preferredOrder.includes(l) && !hiddenLabels.has(l) && (typeCounts[l] || 0) > 0
      )
    );
  // 当前选中的筛选即使本批缓冲计数为 0 也保留入口（避免高亮消失、可一键切回"全部"）
  if (dynTypeFilter !== "全部" && !labels.includes(dynTypeFilter)) {
    labels.unshift(dynTypeFilter);
  }
  // 筛选按钮渲染到 Tab 栏「全部投稿」右边的 #dynFilterTabs 容器（不占内容区）
  const filterTabs = document.getElementById("dynFilterTabs");
  if (filterTabs) {
    if (labels.length === 0) {
      filterTabs.style.display = "none"; // 无任何有效类型时隐藏整条筛选栏
    } else {
      filterTabs.innerHTML = labels.map((label) => {
        const count = typeCounts[label] != null ? typeCounts[label] : 0;
        const active = dynTypeFilter === label ? " active" : "";
        return `<button class="dyn-filter-btn${active}" onclick="setDynFilter('${escapeAttr(label)}')">${escapeHtml(label)} <span class="f-count">${count}</span></button>`;
      }).join("");
      filterTabs.style.display = "flex"; // 仅动态标签激活时显示（renderDynamics 只在动态视图调用）
    }
  }
  // 主「全部投稿」Tab 仅在未选子筛选时高亮；选中某类型筛选时仅高亮对应胶囊，避免同时两个 active
  const mainTab = document.querySelector('.tab[data-tab="dynamics"]');
  if (mainTab) mainTab.classList.toggle("active", dynTypeFilter === "全部");
  // 本页数据已由服务端按筛选类型过滤好，直接渲染
  const shown = dynamics;

  const cards = shown
    .map((d) => {
      // 九宫格最多 9 张（B站 上限）。
      // 高度问题已由 CSS 解决：.dy-images 用 aspect-ratio:16/9 固定显示区高度，
      // 与视频封面等高，超出部分在容器内滚动 —— 不再靠削减图片数量来控制高度。
      const imgList = (d.images || []).slice(0, 9);
      // 单图：整张铺满 16:9（与投稿视频封面完全同款），不用九宫格。
      // 九宫格是 3 列布局，单图只占 1/3 宽、左边空出 2/3，
      // 而单图恰恰是「一张主图」的语义，铺满才对。
      const singleImage = imgList.length === 1 ? imgList[0] : "";
      const images = imgList.length > 1
        ? imgList.map((url) => `<img src="${escapeAttr(thumbUrl(url))}" loading="lazy" onclick='previewImage(${jsAttr(url)})'>`).join("")
        : "";
      // 标题也走表情渲染：opus 图文的标题里可能含 [表情名] 占位符或 Unicode emoji
      const titleHtml = d.title ? `<div class="dy-title">${renderTextWithEmoji(d.title, d.emoji_map)}</div>` : "";
      const dyTextRaw = (d.text || "").trim();
      // 正文有效性：非空、不是占位符 "-"、且不与标题逐字重复
      const hasText = dyTextRaw && dyTextRaw !== "-" && dyTextRaw !== (d.title || "").trim();
      // ===== 正文显示规则（按「这张卡有没有图」判断，而非只看类型）=====
      //   有图      → 不显示正文（图片就是内容主体）
      //   无图      → 显示正文，并让它占据图片本应所在的区域（16:9）
      //   专栏      → 总是显示正文（专栏的摘要就是内容，且通常无图）
      // 踩过的坑：DYNAMIC_TYPE_DRAW 归类为 image，但 B站 允许发「零图纯文字」的
      // 图文动态（实测 opus.title="", opus.pics=[], summary.text="今日不播。"）。
      // 早先只按 d.type 判断，这类卡就变成「只有头部一行、正文图片全空」的空白卡。
      const willShowImage = !!(d.cover || (d.images && d.images.length));
      const isArticle = d.type === "article";
      const showText = hasText && (isArticle || !willShowImage);
      // 无图且显示正文时，正文占用图片区高度（.dy-text-fill 带 16:9 约束），
      // 这样「无图的图文/文字/转发」与「有图的视频/图文」卡片高度一致。
      const textFillsImageArea = showText && !willShowImage && !isArticle;
      const textHtml = showText
        ? `<div class="dy-text${textFillsImageArea ? " dy-text-fill" : ""}">${renderTextWithEmoji(d.text, d.emoji_map)}</div>`
        : "";
      // 视频动态显示封面图；充电专属在封面右上角加角标（模仿 B站 封面右上角标志）
      const durationHtml = (d.type === "video" && d.duration)
        ? `<span class="dy-duration">${formatDuration(d.duration)}</span>` : "";
      // 封面区：视频动态用 d.cover；图文的「单张图片」也走同一结构，
      // 从而与投稿视频的封面在高度、圆角、点击预览行为上完全一致。
      const coverSrc = (d.type === "video")
        ? (d.cover || "")
        : singleImage;   // 图文单图
      const coverHtml = coverSrc
        ? `<div class="dy-cover-wrap">
             <img class="dy-cover" src="${escapeAttr(thumbUrl(coverSrc, 320))}" loading="lazy" onclick='previewImage(${jsAttr(coverSrc)})' onerror="this.style.display='none'">
             ${d.charge_only ? `<span class="charge-badge">充电专属</span>` : ""}
             ${durationHtml}
           </div>`
        : "";
      // 动态视频卡片：除动态历史(dynamic id)外，若其 bvid 已在 video 历史中（任何路径下载过，
      // 含自动下载只写了 video 历史的旧数据），也应视为已下载，保证视频/动态 Tab 状态一致
      const isDl = d.downloaded || isDownloadedCheck(d.id, d.bvid)
        || (d.bvid && isDownloadedCheck("0", d.bvid));
      dynById[d.id] = d;
      // 类型徽章：充电专属优先（把"投稿视频"替换为"充电专属"）；否则视频动态显示 动态视频/投稿视频；其余用默认标签
      const typeLabel = getDynTypeLabel(d);
      const dyTypeCls = d.charge_only ? "charge" : d.type;
      const canDownload = ["video", "image", "text", "article"].includes(d.type);
      const dlBtnText = "下载";
      const dlBtn = isDl
        ? `<button class="btn-download downloaded" disabled>已下载</button>`
        : (canDownload
            // 只传 id，由 downloadDynamic 从 dynById 取对象。
            // 以前把整包 JSON 塞进属性：单条 1.3KB（一页 16KB、翻 20 页 321KB 常驻 DOM），
            // 且 JSON.stringify 不转义 & 和 "，浏览器先解实体再交给 JS，标题含 &quot; 即可注入执行。
            ? `<button class="btn-download" onclick='downloadDynamic(${jsAttr(d.id)})'>${dlBtnText}</button>`
            : "");
      // 直达按钮：跳转到原动态页（t.bilibili.com/{动态ID}），新标签页打开
      const directUrl = d.id ? `https://t.bilibili.com/${encodeURIComponent(d.id)}` : "";
      const directBtn = directUrl
        ? `<a class="btn-direct" href="${directUrl}" target="_blank" rel="noopener">直达</a>`
        : "";
      // 复选框：已下载、类型本身不可下载、或「下载设置里被该类型禁用」时都不显示，
      // 用占位符保持布局对齐。以前只判前两者，于是充电专属（下载设置里关掉时）
      // 仍会显示可勾选复选框，勾上后批量下载却被静默跳过，用户以为功能坏了。
      const typeAllowed = checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true);
      const checkbox = (isDl || !canDownload || !typeAllowed)
        ? `<span class="item-checkbox-placeholder"></span>`
        : `<input type="checkbox" class="item-checkbox" data-dyid="${escapeAttr(d.id)}" ${selectedDynamics.has(d.id) ? "checked" : ""} onchange='onDynamicCheck(${jsAttr(d.id)}, this.checked)'>`;
      // 视频动态支持分P（懒加载，仅多P才显示按钮）
      const pagesBtn = (d.type === "video" && d.id && d.bvid)
        ? `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(d.bvid)}" data-kind="d" data-key="${escapeAttr(d.id)}" onclick='openPagesModal("d",${jsAttr(d.id)},${jsAttr(d.bvid)})'>分P</button>` : "";

      return `
      <div class="card dynamic-card ${selectedDynamics.has(d.id) ? "selected" : ""}" data-dyid="${escapeAttr(d.id)}" data-bvid="${escapeAttr(d.bvid || '')}">
        <div class="dy-header-wrap"><div class="dy-header">
          ${checkbox}
          ${d.pinned ? `<span class="dy-pinned">置顶</span>` : ""}
          <span class="dy-type ${dyTypeCls}">${typeLabel}</span>
          <span class="dy-time">${d.time_str}</span>
        </div></div>
        <!-- 标题区始终渲染：它固定占两行高度，是各卡封面图竖向对齐的基准。
             若在「无标题无正文」时跳过这个容器，该卡封面会整体上移约 41px，
             与同排其他卡的图片高度不一致。 -->
        <div class="dy-title-wrap">${titleHtml}</div>
        <!-- 正文：有图时不渲染；无图时渲染，并按 textFillsImageArea 决定
             是否占用图片区高度（16:9），以保持各卡等高。 -->
        ${textHtml}
        ${coverHtml}
        ${images ? `<div class="dy-images-wrap"><div class="dy-images">${images}</div></div>` : ""}
        <div class="dy-actions-wrap"><div class="dy-actions">
          ${pagesBtn}
          ${directBtn}
          ${dlBtn}
        </div></div>
      </div>`;
    })
    .join("");
  // 分页控件（每页 dynPerPage 条，点下一页才向后拉一批）
  // 顶部 + 底部都放一份，顶部无需下拉即可翻页；输入 id 需唯一避免冲突
  // 筛选状态下按「筛选后的总条数」分页显示
  const effLoaded = dynTypeFilter === "全部" ? dynLoaded : dynFilteredLoaded;
  const topPagination = renderDynPagination(currentDynPage, dynHasMore, effLoaded, "dynPageInputTop");
  const bottomPagination = renderDynPagination(currentDynPage, dynHasMore, effLoaded, "dynPageInput");
  const gridHtml = shown.length > 0
    ? `<div class="dyn-grid">${cards}</div>`
    : (dynHasMore
        ? `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>已加载的 ${dynLoaded} 条里暂无更多「${dynTypeFilter}」，点「下一页」继续向后查找</div></div>`
        : `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>没有「${dynTypeFilter}」类型的动态</div></div>`);
  // 后台探测哪些视频动态是多P，仅对多P显示 分P 按钮
  queueMicrotask(revealMultiP);
  return topPagination + gridHtml + bottomPagination;
}

// ==================== 分页 ====================

function renderPagination(current, total, loadFunc) {
  if (total <= 1) return "";
  let html = `<div class="pagination">`;
  // 上一页
  html += `<button class="page-btn" onclick="${loadFunc}(${current - 1})" ${current <= 1 ? "disabled" : ""}>‹ 上一页</button>`;
  // 页码（最多显示7个，中间用省略号）
  const pages = getPageNumbers(current, total);
  for (const p of pages) {
    if (p === "...") {
      html += `<span class="page-ellipsis">···</span>`;
    } else if (p === current) {
      html += `<button class="page-btn active">${p}</button>`;
    } else {
      html += `<button class="page-btn" onclick="${loadFunc}(${p})">${p}</button>`;
    }
  }
  // 下一页
  html += `<button class="page-btn" onclick="${loadFunc}(${current + 1})" ${current >= total ? "disabled" : ""}>下一页 ›</button>`;
  // 总数信息
  html += `<span class="page-info">共 ${total} 页</span>`;
  html += `</div>`;
  return html;
}

function getPageNumbers(current, total) {
  if (total <= 7) {
    return Array.from({length: total}, (_, i) => i + 1);
  }
  if (current <= 4) {
    return [1, 2, 3, 4, 5, "...", total];
  }
  if (current >= total - 3) {
    return [1, "...", total - 4, total - 3, total - 2, total - 1, total];
  }
  return [1, "...", current - 1, current, current + 1, "...", total];
}

function renderDynPagination(current, hasMore, loaded, inputId) {
  inputId = inputId || "dynPageInput";
  // .compact：动态流分页比视频/收藏分页更精简（上下各一份，出现频率高）
  let html = `<div class="pagination compact">`;
  // 首页
  html += `<button class="page-btn" onclick="loadDynPage(1)" ${current <= 1 ? "disabled" : ""}>« 首页</button>`;
  // 上一页
  html += `<button class="page-btn" onclick="loadDynPage(${current - 1})" ${current <= 1 ? "disabled" : ""}>‹ 上一页</button>`;
  const tail = hasMore ? "" : "（已全部加载）";
  const loadedLabel = dynTypeFilter === "全部" ? "已缓冲" : `「${dynTypeFilter}」已找到`;
  // 已全部加载时不显示「每页 N 条」，并加深字体
  const perPageText = hasMore ? ` · 每页 ${dynPerPage} 条` : "";
  const infoClass = hasMore ? "page-info" : "page-info all-loaded";
  const estPages = Math.ceil(loaded / dynPerPage);
  html += `<span class="${infoClass}">第 ${current} 页${perPageText} · ${loadedLabel} ${estPages}页${tail}</span>`;
  // 跳转到指定页
  html += `<input type="number" class="page-input" id="${inputId}" min="1" placeholder="页" onkeydown="if(event.key==='Enter') jumpDynPage('${inputId}')" />`;
  html += `<button class="page-btn" onclick="jumpDynPage('${inputId}')">跳转</button>`;
  // 下一页
  html += `<button class="page-btn" onclick="loadDynPage(${current + 1})" ${hasMore ? "" : "disabled"}>下一页 ›</button>`;
  html += `</div>`;
  return html;
}

function jumpDynPage(inputId) {
  inputId = inputId || "dynPageInput";
  const input = document.getElementById(inputId);
  if (!input) return;
  let p = parseInt(input.value, 10);
  if (isNaN(p) || p < 1) return;
  loadDynPage(p);
}

async function loadDynPage(page, force) {
  if (!currentUid || page < 1) return;
  // 没有更多且已到末尾时不再请求（按当前筛选视图的条数判断；force=切换筛选时跳过）
  const effLoaded = dynTypeFilter === "全部" ? dynLoaded : dynFilteredLoaded;
  if (!force && !dynHasMore && page * dynPerPage > effLoaded) return;
  const content = document.getElementById("content");
  content.innerHTML = `<div class="loading"><div class="spinner"></div>正在加载第 ${page} 页动态...</div>`;
  try {
    const dtypeParam = dynTypeFilter !== "全部" ? `&dtype=${encodeURIComponent(dynTypeFilter)}` : "";
    const url = `/api/dynamics?uid=${encodeURIComponent(currentUid)}&page=${page}${dtypeParam}`;
    const resp = await fetch(url);
    const data = await resp.json();
    if (data.error) {
      content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    if (!data.dynamics || data.dynamics.length === 0) {
      if (data.has_more) {
        // 缓冲还有更多动态没拉完，该稀少类型可能埋在更深处：提示继续查找而非假"没有更多"
        const tip = dynTypeFilter === "全部"
          ? `已加载 ${data.loaded} 条，点「下一页」继续加载`
          : `已加载 ${data.loaded} 条里暂未找到「${escapeHtml(dynTypeFilter)}」类型的动态，点「下一页」继续向后查找`;
        content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>${tip}</div></div>`;
      } else {
        content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>${dynTypeFilter === "全部" ? "没有更多动态了" : "没有「" + escapeHtml(dynTypeFilter) + "」类型的动态"}</div></div>`;
      }
      return;
    }
    // 更新动态分页状态（筛选状态下本页可能为空——继续渲染筛选栏和"继续查找"提示）
    currentData.dynamics = data.dynamics || [];
    // 后端在极端深页会把 page clamp 到缓冲能提供的最后一页，
    // 用响应里的实际页码同步分页控件，避免显示与实际内容不一致。
    currentDynPage = data.page || page;
    dynHasMore = data.has_more;
    dynLoaded = data.loaded;
    dynImageText = data.image_text;
    dynFilteredLoaded = data.filtered_loaded != null ? data.filtered_loaded : data.loaded;
    if (data.type_counts) dynTypeCounts = data.type_counts;
    // 标记已下载（服务端历史 + 本地集合）
    for (const d of data.dynamics) {
      d.downloaded = d.downloaded || isDownloadedCheck(d.id, d.bvid);
    }
    // 同步 Tab 栏动态数（累计已加载）
    const dc = document.getElementById("dynamicCount");
    if (dc) dc.textContent = dynLoaded;
    content.innerHTML = renderDynamics(currentData.dynamics);
    updateSelectAllVisibility(currentTab);  // 筛选恢复分支 early return 时 switchTab 漏显示，这里补
    updateSelectAllCheckbox();
  } catch (e) {
    content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

// 视频列表渲染后的收尾钩子：同步「全选栏显隐」。
function refreshSelectAllVisibility(content) {
  updateSelectAllVisibility(currentTab);
  return content || null;
}

async function loadVideoPage(page) {
  if (!currentUid || page < 1) return;
  const totalPages = Math.ceil(videoTotal / videoPerPage);
  if (page > totalPages) return;

  const content = document.getElementById("content");

  // 1) 命中缓存：直接渲染，零网络请求（深页重复浏览/失败兜底都不回退）
  if (videoPageCache[page] && videoPageCache[page].length) {
    currentVideoPage = page;
    currentData.videos = videoPageCache[page];
    content.innerHTML = renderVideos(currentData.videos);
    refreshSelectAllVisibility(content);
    updateSelectAllCheckbox();
    return;
  }

  // 显示加载中
  content.innerHTML = `<div class="loading"><div class="spinner"></div>正在加载第 ${page} 页...</div>`;

  try {
    // 带上最近一次已知有效总数，便于服务端在深页受限时沿用、避免前端误判到底
    const url = `/api/videos?uid=${encodeURIComponent(currentUid)}&page=${page}&last_total=${videoTotal}`;
    const resp = await fetch(url);
    const data = await resp.json();

    // 2) 失败/受限但非首页：保留当前页与列表，仅显示可重试提示，不覆盖数据、不置 videoTotal=0
    //    判定条件：明确 error，或「本页无数据(partial/空 total)」——服务端深页受限会下发 partial=true
    const isEmptyFail = (data.error || data.partial || (data.total === 0 && (!data.videos || data.videos.length === 0)));
    if (isEmptyFail && page > 1) {
      const msg = data.error
        ? data.error
        : "本页加载失败（可能是B站风控或网络超时），已为你保留当前页面。";
      content.innerHTML = `
        <div class="empty">
          <div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div>
          <div>${escapeHtml(msg)}</div>
          <button class="btn-pages" style="margin-top:12px" onclick="loadVideoPage(${page})">重试第 ${page} 页</button>
        </div>`;
      return;
    }
    if (data.error) {
      content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }

    // 3) 正常：写入缓存 + 更新总数 + 渲染
    currentData.videos = data.videos;
    videoPageCache[page] = data.videos;   // 缓存本页，供重试/重复浏览命中
    currentVideoPage = page;
    // 记录降级状态（视频列表接口受限时后端从动态流兜底）
    currentData.video_limited = data.limited || false;
    currentData.video_fallback = data.fallback || false;
    if (data.total !== undefined && data.total > 0) videoTotal = data.total;  // 仅有效总数才更新
    // 标记已下载状态
    for (const v of data.videos) {
      v.downloaded = v.downloaded || isDownloadedCheck("0", v.bvid);
    }
    content.innerHTML = renderVideos(currentData.videos);
    refreshSelectAllVisibility(content);
    // 更新全选框状态
    updateSelectAllCheckbox();
  } catch (e) {
    // 4) 网络异常：保留当前页，显示可重试提示（不回退）
    content.innerHTML = `
      <div class="empty">
        <div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div>
        <div>加载失败: ${escapeHtml(e.message)}</div>
        <button class="btn-pages" style="margin-top:12px" onclick="loadVideoPage(${page})">重试第 ${page} 页</button>
      </div>`;
  }
}

// ==================== 下载 ====================

function checkDownloadType(label, isCharge, silent, force) {
  // 下载类型过滤：权威来自服务端配置（dlPrefs），localStorage 只作离线兜底。
  // force=true 表示用户已在确认框里选了「仍要下载」，直接放行。
  // 注意：本函数必须保持同步（13 处调用依赖返回值），所以这里不弹确认框，
  // 「是否仍要下载」的询问由调用方（downloadVideo / downloadDynamic）负责。
  if (force) return true;
  const types = _dlTypes();
  if (isCharge && !types.includes("充电专属")) return false;
  if (isCharge) return true;
  if (!types.includes(label)) return false;
  return true;
}

// 类型被禁止时的询问框：允许用户「仍要下载」绕过本次限制。
// 返回 true = 用户选择仍要下载；false = 放弃。
// 服务端的手动下载接口不校验 download_types（只有自动下载才校验），
// 所以这里放行后确实能下下来。
async function askForceDownload(label) {
  return await askConfirm({
    title: "该类型已被禁止下载",
    message: `"${label}" 当前不在允许下载的类型里。`,
    foot: "选择「仍要下载」只对这一次生效；想永久启用请到「下载设置 → 下载类型」勾选。",
    okText: "仍要下载",
    danger: true,
  });
}

// 动态视频下载时，folder 命名模板的 dynType 取值（与 dy-type 显示一致）
function getFolderDynType(v) {
  const lbl = getDynTypeLabel(v);
  if (lbl === "转发") return "转发";
  if (lbl === "动态视频") return "动态视频";
  return "普通视频"; // 投稿视频动态 / 视频Tab 投稿视频
}

async function downloadVideo(bvid, title, username, silent, page, dynType, source = null, favName = "") {
  const inflightKey = "v:" + bvid + (page ? "#P" + page : "");
  if (dlInflightKeys.has(inflightKey)) {
    if (!silent) showToast("正在提交下载请求，请稍候…");
    return false;
  }
  dlInflightKeys.add(inflightKey);
  try {
    let isCharge = false;
    if (currentData && currentData.videos) {
      const v = currentData.videos.find(x => x.bvid === bvid);
      if (v) isCharge = v.charge_only;
    }
    if (!checkDownloadType("投稿视频", isCharge, silent)) {
      // 静默模式（批量/自动）直接拒绝；用户手动点下载时给「仍要下载」的机会
      if (silent) return false;
      if (!(await askForceDownload(isCharge ? "充电专属" : "投稿视频"))) return false;
    }
    username = username || (currentData ? currentData.user.name : "未知UP主");
    try {
      const payload = { bvid, title, username, cookie, uid: currentData ? currentData.user.uid : "", qn: getVideoQn(), self_name: (typeof selfInfo !== "undefined" && selfInfo.name) ? selfInfo.name : "" };
      if (dynType) payload.dynType = dynType;
      if (source) { payload.source = source; payload.self_name = selfInfo.name || "我"; }
      if (source === "favorites") { payload.fav_name = favName || ""; }
      if (page) payload.page = page;
      const resp = await fetch("/api/download/video", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (data.error) {
        await askNotice({ message: data.error });
        return false;
      }
      if (data.already_active) {
        // 后端已有同目标的进行中任务（重复提交/请求中断后重试）
        if (data.task_id) taskItemMap[data.task_id] = { type: "video", id: bvid, title };
        if (!silent) showToast("该内容正在下载中，已跳过重复提交");
        toggleDownloadPanel(true);
        startPolling();
        return false;
      }
      if (data.already_downloaded) {
        // 已下载过，标记并刷新列表
        markDownloaded("0", bvid);
        rerenderCurrentTab();
        return false;
      }
      // 记录任务ID→项目映射，下载成功后才标记
      if (data.task_id) {
        taskItemMap[data.task_id] = { type: "video", id: bvid, title };
      }
      toggleDownloadPanel(true);
      startPolling();
      return true;
    } catch (e) {
      await askNotice({ message: "下载请求失败: " + e.message });
      return false;
    }
  } finally {
    dlInflightKeys.delete(inflightKey);
  }
}

// 下载动态。第一个参数可以是动态对象（批量下载等内部调用），
// 也可以是动态 id 字符串（卡片 onclick 只传 id，避免把整包 JSON 塞进 HTML 属性）。
async function downloadDynamic(dynamic, silent, page) {
  if (typeof dynamic === "string") {
    const resolved = dynById[dynamic];
    if (!resolved) {
      await askNotice({ message: "动态数据已失效，请刷新后重试" });
      return false;
    }
    dynamic = resolved;
  }
  if (!dynamic || typeof dynamic !== "object") {
    await askNotice({ message: "动态数据已失效，请刷新后重试" });
    return false;
  }
  const inflightKey = "d:" + String(dynamic.id || dynamic.bvid || "") + (page ? "#P" + page : "");
  if (dlInflightKeys.has(inflightKey)) {
    if (!silent) showToast("正在提交下载请求，请稍候…");
    return false;
  }
  dlInflightKeys.add(inflightKey);
  try {
    // 映射到下载类型标签（联合投稿为独立下载分类，和 TAB 栏筛选胶囊一致）
    const label = getDynDownloadLabel(dynamic);
    if (!checkDownloadType(label, dynamic.charge_only, silent)) {
      if (silent) return false;
      if (!(await askForceDownload(dynamic.charge_only ? "充电专属" : label))) return false;
    }
    const username = currentData ? currentData.user.name : "未知UP主";
    try {
      const payload = { dynamic, username, cookie, uid: currentData ? currentData.user.uid : "", qn: getVideoQn(), self_name: (typeof selfInfo !== "undefined" && selfInfo.name) ? selfInfo.name : "" };
      if (page) payload.page = page;
      const resp = await fetch("/api/download/dynamic", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      if (data.error) {
        await askNotice({ message: data.error });
        return false;
      }
      if (data.already_active) {
        if (data.task_id) taskItemMap[data.task_id] = { type: "dynamic", id: dynamic.id, bvid: dynamic.bvid || "0", title: dynamic.title || dynamic.text?.slice(0, 30) };
        if (!silent) showToast("该内容正在下载中，已跳过重复提交");
        toggleDownloadPanel(true);
        startPolling();
        return false;
      }
      if (data.already_downloaded) {
        markDownloaded(dynamic.id, "0");
        rerenderCurrentTab();
        return false;
      }
      // 记录任务ID→项目映射，下载成功后才标记
      if (data.task_id) {
        taskItemMap[data.task_id] = { type: "dynamic", id: dynamic.id, bvid: dynamic.bvid || "0", title: dynamic.title || dynamic.text?.slice(0, 30) };
      }
      toggleDownloadPanel(true);
      startPolling();
      return true;
    } catch (e) {
      await askNotice({ message: "下载请求失败: " + e.message });
      return false;
    }
  } finally {
    dlInflightKeys.delete(inflightKey);
  }
}

// ==================== 多P（分P）弹窗 + 多P检测 ====================
// 卡片标题/动态对象的缓存，避免在 onclick 里传递含引号的字符串
const videoTitleById = {};
const dynById = {};
// 分P信息缓存：{bvid: {count, pages, title}}（来自 /api/video_page_counts 批量或 /api/video_pages 单条）
const pageDataCache = {};

// 打开分P弹窗：优先用缓存，否则拉取 /api/video_pages
async function openPagesModal(kind, key, bvid) {
  const overlay = document.getElementById("pagesModal");
  const body = document.getElementById("pagesModalBody");
  const titleEl = document.getElementById("pagesModalTitle");
  if (!overlay || !body) return;
  const cached = pageDataCache[bvid];
  if (cached && cached.pages && cached.pages.length > 1) {
    titleEl.textContent = "分P · " + (cached.title || bvid);
    renderPagesModal(body, kind, key, bvid, cached);
    overlay.classList.add("show");
    return;
  }
  body.innerHTML = '<div class="pages-loading">加载分P中…</div>';
  titleEl.textContent = "分P · " + (videoTitleById[bvid] || bvid);
  overlay.classList.add("show");
  try {
    const resp = await fetch("/api/video_pages?bvid=" + encodeURIComponent(bvid));
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    if (data.error) { body.innerHTML = '<div class="pages-err">' + escapeHtml(data.error) + "</div>"; return; }
    if (!data.pages || data.pages.length <= 1) {
      body.innerHTML = '<div class="pages-err">该视频为单P，无需展开</div>';
      return;
    }
    pageDataCache[bvid] = data;
    titleEl.textContent = "分P · " + (data.title || bvid);
    renderPagesModal(body, kind, key, bvid, data);
  } catch (e) {
    body.innerHTML = '<div class="pages-err">加载失败：' + escapeHtml(e.message) + "</div>";
  }
}

function closePagesModal() {
  const overlay = document.getElementById("pagesModal");
  if (overlay) overlay.classList.remove("show");
}

function renderPagesModal(body, kind, key, bvid, data) {
  const rows = data.pages.map((p) => {
    const pageNum = Number(p.page) || 0;
    const dur = p.duration ? formatDuration(p.duration) : "";
    const part = p.part || ("P" + pageNum);
    const dlOnclick = kind === "v"
      ? `downloadVideo(${jsAttr(bvid)}, videoTitleById[${jsAttr(bvid)}], undefined, false, ${pageNum})`
      : `downloadDynamicPage(${jsAttr(key)}, ${pageNum})`;
    return `<div class="pages-row">
      <span class="pages-idx">P${pageNum}</span>
      <span class="pages-name">${escapeHtml(part)}</span>
      <span class="pages-dur">${dur}</span>
      <button class="btn-download-sm" onclick='${dlOnclick}'>下载此集</button>
    </div>`;
  }).join("");
  const allOnclick = kind === "v"
    ? `downloadVideo(${jsAttr(bvid)}, videoTitleById[${jsAttr(bvid)}])`
    : `downloadDynamicPage(${jsAttr(key)}, 0)`;
  body.innerHTML =
    `<div class="pages-head">共 ${data.pages.length} 集 · <button class="btn-download-sm" onclick='${allOnclick}'>下载全部</button></div>` + rows;
}

// 渲染列表后调用：批量探测当前可见视频是否为多P，仅对多P显示 分P 按钮
async function revealMultiP() {
  const btns = Array.from(document.querySelectorAll(".btn-pages[data-bvid]"));
  if (btns.length === 0) return;
  const toFetch = [];
  for (const btn of btns) {
    const bvid = btn.getAttribute("data-bvid");
    const info = pageDataCache[bvid];
    if (info && info.count != null) {
      btn.style.display = info.count > 1 ? "" : "none";
    } else {
      btn.style.display = "none";
      if (bvid && toFetch.indexOf(bvid) === -1) toFetch.push(bvid);
    }
  }
  if (toFetch.length === 0) return;
  try {
    const resp = await fetch("/api/video_page_counts?bvids=" + encodeURIComponent(toFetch.join(",")));
    const data = await resp.json();
    const map = data.bvids || {};
    for (const btn of btns) {
      const bvid = btn.getAttribute("data-bvid");
      const info = map[bvid];
      if (info && info.count != null) {
        pageDataCache[bvid] = info;
        btn.style.display = info.count > 1 ? "" : "none";
      } else {
        // 单P 或 解析失败：缓存为单P，避免重复请求
        pageDataCache[bvid] = { count: 1, pages: [] };
        btn.style.display = "none";
      }
    }
  } catch (e) {
    // 请求失败：保持隐藏即可
  }
}

async function downloadDynamicPage(dynId, page) {
  const d = dynById[dynId];
  if (!d) { await askNotice({ message: "动态数据已失效，请刷新列表后再试" }); return; }
  await downloadDynamic(d, false, page || null);
}

// ==================== 复选框/全选 ====================

// 同步单卡的选中高亮：复选框状态变化时给 .card 加/去 selected 类。
// 复选框是用户唯一能看到的「选没选」信号，卡片一多就难以确认，
// 整卡描边能让当前选择范围一眼可见。
function onVideoCheck(bvid, checked) {
  if (checked) {
    selectedVideos.add(bvid);
  } else {
    selectedVideos.delete(bvid);
  }
  // 事件源不可靠（全选/程序化修改也会走到这），统一按当前集合刷新对应卡片
  document.querySelectorAll(`#content .video-card[data-bvid="${CSS.escape(bvid)}"]`)
    .forEach((c) => c.classList.toggle("selected", checked));
  updateSelectAllCheckbox();
  updateSelectedCount();
}

function onDynamicCheck(dyid, checked) {
  if (checked) {
    selectedDynamics.add(dyid);
  } else {
    selectedDynamics.delete(dyid);
  }
  document.querySelectorAll(`#content .dynamic-card[data-dyid="${CSS.escape(dyid)}"]`)
    .forEach((c) => c.classList.toggle("selected", checked));
  updateSelectedCount();
}

function toggleSelectAll(checked) {
  if (currentTab === "videos") {
    const videos = currentData.videos || [];
    if (checked) {
      // 全选未下载的视频。
      // 必须同时检查「下载类型开关」：以前只判 downloaded，于是「充电专属」这类
      // 在下载设置里被禁用的类型也会被全选上，用户再点「批量下载」才被静默跳过，
      // 表现为「勾上了却什么都没下」，且勾选框还留在界面上。
      // 这里用 silent=true 静默判断（不弹 alert），与 batchDownload 的预过滤口径一致。
      videos.forEach(v => {
        if (v.downloaded || isDownloadedCheck("0", v.bvid)) return;
        if (!checkDownloadType("投稿视频", !!v.charge_only, true)) return;
        selectedVideos.add(v.bvid);
      });
    } else {
      selectedVideos.clear();
    }
  } else {
    // 全选只作用于当前筛选类型下可见的动态（选了"充电专属"就只全选充电专属）
    let dynamics = currentData.dynamics || [];
    if (dynTypeFilter !== "全部") {
      dynamics = dynamics.filter(d => dynMatchesFilter(d, dynTypeFilter));
    }
    if (checked) {
      dynamics.forEach(d => {
        if (!["video", "image", "text", "article"].includes(d.type)) return;
        if (d.downloaded || isDownloadedCheck(d.id, d.bvid)) return;
        // 同上：按该条动态实际归属的下载类型判断是否允许
        // （getDynDownloadLabel 与卡片徽章、下载时的判定同源，充电专属优先级最高）
        if (!checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true)) return;
        selectedDynamics.add(d.id);
      });
    } else {
      selectedDynamics.clear();
    }
  }
  rerenderCurrentTab();
}

function updateSelectAllCheckbox() {
  const cb = document.getElementById("selectAllCheckbox");
  if (!cb) return;
  // downloadable 的口径必须与 toggleSelectAll 完全一致（都要排除「下载设置里被禁的类型」）。
  // 否则这里把充电专属算进 downloadable，而全选时又不勾它，
  // every() 恒为 false → 全选框永远显示未选中/半选，用户以为全选没生效。
  if (currentTab === "videos") {
    const downloadable = (currentData.videos || []).filter(v =>
      !v.downloaded && !isDownloadedCheck("0", v.bvid)
      && checkDownloadType("投稿视频", !!v.charge_only, true));
    cb.checked = downloadable.length > 0 && downloadable.every(v => selectedVideos.has(v.bvid));
    cb.indeterminate = !cb.checked && selectedVideos.size > 0;
  } else {
    let dyns = currentData.dynamics || [];
    if (dynTypeFilter !== "全部") {
      dyns = dyns.filter(d => dynMatchesFilter(d, dynTypeFilter));
    }
    const downloadable = dyns.filter(d =>
      ["video","image","text","article"].includes(d.type)
      && !d.downloaded && !isDownloadedCheck(d.id, d.bvid)
      && checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true));
    cb.checked = downloadable.length > 0 && downloadable.every(d => selectedDynamics.has(d.id));
    cb.indeterminate = !cb.checked && selectedDynamics.size > 0;
  }
}

function updateSelectedCount() {
  const el = document.getElementById("selectedCount");
  const n = (currentTab === "videos") ? selectedVideos.size : selectedDynamics.size;
  if (el) el.textContent = n > 0 ? `已选 ${n} 个` : "";
  // 「批量下载」按钮：没有任何勾选时置为禁用。
  // 以前按钮始终可点，点了才弹「请先勾选…」，是一种"先让用户犯错再纠正"的交互；
  // 直接从禁用态表达「现在没什么可批量的」，用户一眼就能看出还差一步勾选。
  // 这里同时是唯一的状态同步点：勾选/取消勾选、全选、切换 Tab、下载完成清除勾选
  // 都会走到本函数，因此不必在别处重复设置。
  const btn = document.getElementById("batchBtn");
  if (btn) {
    // 正在提交时 batchDownload 会把 btn.disabled 置 true 并改写文案，
    // 此时不要被勾选状态覆盖回去（否则提交过程中按钮会重新变为可点）。
    if (!btn.dataset.submitting) btn.disabled = n === 0;
  }
}

// ==================== 批量下载（仅勾选项）====================

async function batchDownload() {
  if (!currentData) return;
  const btn = document.getElementById("batchBtn");

  if (currentTab === "videos") {
    // 获取勾选的视频
    let videos = (currentData.videos || []).filter(v => selectedVideos.has(v.bvid));
    if (videos.length === 0) {
      await askNotice({ message: "请先勾选要下载的视频！" });
      return;
    }
    // 按下载设置预过滤，被禁止的静默跳过并计数（避免逐条弹窗）
    let skipped = 0;
    videos = videos.filter(v => {
      if (checkDownloadType("投稿视频", !!v.charge_only, true)) return true;
      skipped++; return false;
    });
    if (videos.length === 0) {
      await askNotice({ message: `勾选的视频均被下载设置禁止下载（共 ${skipped} 条，可在下载设置里修改）` });
      return;
    }
    btn.dataset.submitting = "1";   // 提交期间锁定，避免 updateSelectedCount 把它解禁
    btn.disabled = true;
    btn.textContent = "提交中...";
    toggleDownloadPanel(true);
    startPolling();
    // 并发提交：一次性全部提交到后端，真正下载并发由服务端 max_concurrent 控制（不再逐条 sleep 1s 串行）
    const BATCH = 10;
    for (let i = 0; i < videos.length; i += BATCH) {
      const chunk = videos.slice(i, i + BATCH);
      btn.textContent = `提交中... (${Math.min(i + BATCH, videos.length)}/${videos.length})`;
      await Promise.all(chunk.map(v => downloadVideo(v.bvid, v.title, undefined, true, undefined, getFolderDynType(v))));
      chunk.forEach(v => selectedVideos.delete(v.bvid));
    }
    if (skipped > 0) await askNotice({
      title: "部分内容已跳过",
      message: `已跳过 ${skipped} 条被禁止下载的视频。`,
      foot: "如需下载这些类型，可在「下载设置」里修改。",
    });
  } else {
    // 获取勾选的动态
    let dynamics = (currentData.dynamics || []).filter(d => selectedDynamics.has(d.id));
    if (dynamics.length === 0) {
      await askNotice({ message: "请先勾选要下载的动态！" });
      return;
    }
    // 按下载设置预过滤，被禁止的静默跳过并计数（避免逐条弹窗）
    let skipped = 0;
    dynamics = dynamics.filter(d => {
      const label = getDynDownloadLabel(d);
      if (checkDownloadType(label, !!d.charge_only, true)) return true;
      skipped++; return false;
    });
    if (dynamics.length === 0) {
      await askNotice({ message: `勾选的动态均被下载设置禁止下载（共 ${skipped} 条，可在下载设置里修改）` });
      return;
    }
    btn.dataset.submitting = "1";   // 提交期间锁定，避免 updateSelectedCount 把它解禁
    btn.disabled = true;
    btn.textContent = "提交中...";
    toggleDownloadPanel(true);
    startPolling();
    // 并发提交：一次性全部提交到后端，真正下载并发由服务端 max_concurrent 控制（不再逐条 sleep 1s 串行）
    const BATCH = 10;
    for (let i = 0; i < dynamics.length; i += BATCH) {
      const chunk = dynamics.slice(i, i + BATCH);
      btn.textContent = `提交中... (${Math.min(i + BATCH, dynamics.length)}/${dynamics.length})`;
      await Promise.all(chunk.map(d => downloadDynamic(d, true)));
      chunk.forEach(d => selectedDynamics.delete(d.id));
    }
    if (skipped > 0) await askNotice({
      title: "部分内容已跳过",
      message: `已跳过 ${skipped} 条被禁止下载的动态。`,
      foot: "如需下载这些类型，可在「下载设置」里修改。",
    });
  }

  // 提交结束：解除锁定，交回 updateSelectedCount 按「是否还有勾选」决定禁用态
  delete btn.dataset.submitting;
  btn.textContent = "批量下载";
  rerenderCurrentTab();     // 内部会调用 updateSelectedCount，勾选清空后按钮自动变灰
  updateSelectedCount();
}

// ==================== 下载 UP 全部（分批 100 条，逐次推进）====================
// 按钮文案固定为「下载 UP 全部」，点开弹窗让你选范围（全部 / 单一类型）。
// 这样按钮名不会与 Tab 名「全部动态」里的"全部"撞语义 ——
// 按钮上的"全部"指"这个 UP 的全部"，范围取舍交给弹窗，点之前一目了然。

// 打开范围选择弹窗：只列出「下载设置里允许的类型」+「全部」。
function downloadAllDynamics() {
  if (!currentUid) {
    askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  const group = document.getElementById("dlAllScopeGroup");
  if (!group) return;
  const types = _dlTypes();
  // 「全部」始终可选；单类型只展示下载设置允许的那些，
  // 避免用户选了某类型后才发现被禁用（那是"看起来能点、点了没用"）。
  const scopes = ["全部"].concat(DYN_CATEGORIES.filter(t => types.includes(t)));
  // 默认选中当前筛选胶囊对应的类型（用户多半想下正在看的那一类）
  const preset = (dynTypeFilter && dynTypeFilter !== "全部" && scopes.includes(dynTypeFilter))
    ? dynTypeFilter : "全部";
  group.innerHTML = scopes.map((s) => {
    const checked = s === preset ? " checked" : "";
    const active = s === preset ? " active" : "";
    const tip = s === "全部" ? "该 UP 的全部内容" : `仅「${s}」`;
    return `<label class="dyn-scope-item${active}">
      <input type="radio" name="dlAllScope" value="${escapeAttr(s)}"${checked}
             onchange="onDlAllScopeChange(this)">
      <span>${escapeHtml(tip)}</span>
    </label>`;
  }).join("");
  document.getElementById("dlAllModal").classList.add("show");
}

function onDlAllScopeChange(radio) {
  const group = document.getElementById("dlAllScopeGroup");
  if (!group) return;
  group.querySelectorAll(".dyn-scope-item").forEach((el) => el.classList.remove("active"));
  if (radio && radio.closest(".dyn-scope-item")) radio.closest(".dyn-scope-item").classList.add("active");
}

function closeDlAllModal() {
  const m = document.getElementById("dlAllModal");
  if (m) m.classList.remove("show");
}

function confirmDlAllScope() {
  const picked = document.querySelector('input[name="dlAllScope"]:checked');
  if (!picked) {
    showToast("请先选择下载范围");
    return;
  }
  const scope = picked.value || "全部";
  closeDlAllModal();
  downloadAllByScope(scope);
}

// 按指定范围执行：scope="全部" 表示不筛，否则只下该类型。
// 判定复用 dynMatchesFilter —— 与 TAB 筛选胶囊、服务端 dtype 过滤同一套逻辑。
async function downloadAllByScope(scope) {
  if (!currentUid) {
    await askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  const btn = document.getElementById("downloadAllBtn");
  if (!btn || btn.disabled) return;
  btn.dataset.busy = "1";
  btn.disabled = true;

  const scopeFilter = scope || "全部";
  const scopeText = scopeFilter === "全部" ? "全部内容" : `「${scopeFilter}」`;

  // 1) 从第 1 页开始汇总，直到凑满 100 条未下载的或翻完
  btn.textContent = "汇总中...";
  const todo = [];
  let skipped = 0;      // 被下载设置禁用的条数
  let outOfScope = 0;   // 不属于当前范围的条数（与 skipped 分开统计，避免提示数字混淆）
  let exhausted = false;
  let page = 1;
  try {
    while (todo.length < 100) {
      const url = `/api/dynamics?uid=${encodeURIComponent(currentUid)}&page=${page}`;
      const resp = await fetch(url);
      const data = await resp.json();
      if (data.error) throw new Error(data.error);
      const dyns = data.dynamics || [];
      if (dyns.length === 0) { exhausted = true; break; }
      for (const d of dyns) {
        if (todo.length >= 100) break;
        if (!["video", "image", "text", "article"].includes(d.type)) continue;
        if (scopeFilter !== "全部" && !dynMatchesFilter(d, scopeFilter)) { outOfScope++; continue; }
        if (d.downloaded || isDownloadedCheck(d.id, d.bvid)
           || (d.type === "video" && isDownloadedCheck("0", d.bvid))) continue;
        const label = getDynDownloadLabel(d);
        if (!checkDownloadType(label, !!d.charge_only, true)) { skipped++; continue; }
        todo.push(d);
      }
      if (!data.has_more) { exhausted = true; break; }
      if (page >= 60) break;
      page++;
    }
  } catch (e) {
    await askNotice({ message: "获取动态列表失败: " + e.message });
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载 UP 全部";
    return;
  }

  if (todo.length === 0) {
    const scopePrefix = scopeFilter === "全部" ? "该UP的全部内容" : `该UP的${scopeText}内容`;
    if (exhausted) {
      if (skipped > 0) await askNotice({ message: `${scopePrefix}均已被下载或被下载设置跳过（${skipped} 条）` });
      else if (outOfScope > 0 && scopeFilter !== "全部") await askNotice({ message: `该UP没有可下载的${scopeText}内容（其余 ${outOfScope} 条不在所选范围内）` });
      else await askNotice({ message: `${scopePrefix}均已下载` });
    } else {
      await askNotice({ message: `未找到未下载的${scopeText}（已搜 ${page} 页，${skipped} 条被跳过）` });
    }
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载 UP 全部";
    return;
  }
  const okStart = await askConfirm({
    title: "下载 UP 全部",
    message: `将下载该UP的${scopeText}共 ${todo.length} 条未下载内容，确认开始？`,
    lines: skipped > 0 ? [`其中 ${skipped} 条会按「下载设置」被跳过`] : [],
    foot: "这批任务会进入下载队列，可在右侧「下载任务」里查看进度。",
    okText: "开始下载",
  });
  if (!okStart) {
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载 UP 全部";
    return;
  }

  // 3) 逐条下载
  toggleDownloadPanel(true);
  startPolling();
  for (let i = 0; i < todo.length; i++) {
    const d = todo[i];
    btn.textContent = `下载中... (${i + 1}/${todo.length})`;
    await downloadDynamic(d, true);
    if (i < todo.length - 1) await sleep(1000);
  }
  btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载 UP 全部";
  rerenderCurrentTab();
  // 站内提示弹窗，替代原生 alert（主题一致、不阻塞渲染）
  await askNotice({
    title: "下载已提交",
    message: `已触发下载 ${todo.length} 条${scopeText}。`,
    lines: skipped > 0 ? [`另跳过 ${skipped} 条被禁止下载的（可在下载设置里修改）`] : [],
  });
}

// ==================== 已下载记录面板 ====================

let historyData = [];
let historyTotal = 0;
let historyOnlyCurrent = false;
let historyPage = 1;
let historyKeyword = "";
const HISTORY_PER_PAGE = 50;

// 服务端分页：历史涨到 4000+ 条后，一次全量拉 700KB 且每次开页面都拉一遍。
// 现在按页取，前端只持有当前页的 50 条，总条数由接口回传。
async function loadHistoryPage() {
  const uid = (historyOnlyCurrent && currentData && currentData.user)
    ? String(currentData.user.uid) : "";
  const qs = new URLSearchParams({
    page: String(historyPage),
    page_size: String(HISTORY_PER_PAGE),
  });
  if (uid) qs.set("uid", uid);
  if (historyKeyword) qs.set("keyword", historyKeyword);
  try {
    const resp = await fetch("/api/history?" + qs.toString());
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    if (Array.isArray(data)) {
      // 兼容旧后端（返回裸数组）
      historyData = data;
      historyTotal = data.length;
    } else {
      historyData = Array.isArray(data.items) ? data.items : [];
      historyTotal = Number(data.total || 0);
      // 删记录后当前页可能越界，往回收一页
      const pages = Math.max(1, Math.ceil(historyTotal / HISTORY_PER_PAGE));
      if (historyPage > pages) {
        historyPage = pages;
        return loadHistoryPage();
      }
    }
  } catch (e) {
    historyData = [];
    historyTotal = 0;
  }
  renderHistory();
}

// 只取 (data-dyid, bvid) 两列，重建「已下载」索引。
// 首屏标记卡片只需要这两个字段，没必要为此拉整份历史（含标题/UP名）。
// 「已下载」索引的增量游标：记住上次服务端返回的 next_id。
// 页面初始化时全量拉一次（after_id 为空），之后每次只需要「新增了哪些」。
let downloadedKeysCursor = null;   // null = 还没拉过全量

async function refreshDownloadedIndex(forceFull) {
  try {
    // 首次（或强制）拉全量，之后用 after_id 增量。增量常态返回 0 行，
    // 比每次重拉 5638 行（18ms + 300KB）省得多。
    const useIncremental = !forceFull && downloadedKeysCursor !== null;
    const url = useIncremental
      ? "/api/history/keys?after_id=" + encodeURIComponent(downloadedKeysCursor)
      : "/api/history/keys";
    const resp = await fetch(url);
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    // 新格式 {items, next_id, count}；兼容老格式（直接数组）
    const rows = Array.isArray(data) ? data : (data && Array.isArray(data.items) ? data.items : []);
    if (!useIncremental) downloadedItems.clear();
    rows.forEach(item => {
      if (item["data-dyid"] && item["data-dyid"] !== "0") downloadedItems.add("dy:" + item["data-dyid"]);
      if (item.bvid && item.bvid !== "0") downloadedItems.add("bv:" + item.bvid);
    });
    if (data && !Array.isArray(data) && data.next_id !== undefined) {
      downloadedKeysCursor = data.next_id;
    } else if (Array.isArray(data)) {
      downloadedKeysCursor = null;   // 老格式没有游标，下次仍走全量
    }
  } catch (e) {
    // 忽略：索引拿不到只是卡片上的「已下载」角标不准，不影响主流程
  }
}

async function openHistoryView() {
  historyPage = 1;
  historyKeyword = "";
  const searchEl = document.getElementById("historySearchInput");
  if (searchEl) searchEl.value = "";
  const view = document.getElementById("historyView");
  const body = document.getElementById("historyBody");
  body.innerHTML = '<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>加载中…</div></div>';
  view.style.display = "flex";
  // 当前 UP主筛选条：有当前搜索用户才显示
  const filterEl = document.getElementById("historyFilter");
  const nameEl = document.getElementById("historyFilterName");
  if (currentData && currentData.user && currentData.user.uid) {
    filterEl.style.display = "flex";
    nameEl.textContent = currentData.user.name || currentData.user.uid;
  } else {
    filterEl.style.display = "none";
    historyOnlyCurrent = false;
    const cb = document.getElementById("historyOnlyCurrent");
    if (cb) cb.checked = false;
  }
  try {
    await loadHistoryPage();
  } catch (e) {
    renderHistory();
  }
}

function closeHistoryView() {
  document.getElementById("historyView").style.display = "none";
}

function toggleHistoryFilter(checked) {
  historyOnlyCurrent = checked;
  historyPage = 1;
  loadHistoryPage();
}

// 下载记录搜索：标题 / UP名 / UID / BV号（服务端模糊匹配 + 分页）
function doHistorySearch() {
  const el = document.getElementById("historySearchInput");
  historyKeyword = (el ? el.value : "").trim().slice(0, 100);
  historyPage = 1;
  loadHistoryPage();
}

function clearHistorySearch() {
  const el = document.getElementById("historySearchInput");
  if (el) el.value = "";
  historyKeyword = "";
  historyPage = 1;
  loadHistoryPage();
}

function renderHistory() {
  const body = document.getElementById("historyBody");
  const uid = (historyOnlyCurrent && currentData && currentData.user) ? currentData.user.uid : null;
  // 服务端已完成筛选/排序/分页，这里只渲染当前页
  const pageItems = Array.isArray(historyData) ? historyData : [];
  const total = historyTotal || pageItems.length;
  const totalPages = Math.max(1, Math.ceil(total / HISTORY_PER_PAGE));
  document.getElementById("historyStat").textContent =
    total > 0 ? `共 ${total} 条` : (historyKeyword ? "没有匹配的记录" : "暂无下载记录");
  if (total === 0) {
    const tip = historyKeyword ? `没有找到与「${escapeHtml(historyKeyword)}」匹配的记录`
      : (uid ? "当前 UP主还没有下载记录" : "还没有下载记录");
    // 空态给一条下一步提示：搜索无结果时最需要的是"怎么回到全部记录"
    const hint = historyKeyword
      ? '换个关键词试试，或点上方「清除」恢复全部记录'
      : (uid ? '取消「仅看当前 UP主」可以查看全部记录' : '下载完成的视频与动态会自动记录在这里');
    const icon = historyKeyword ? "ic-search" : "ic-inbox";
    body.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#${icon}"/></svg></div>`
      + `<div>${tip}</div><div class="empty-hint">${hint}</div></div>`;
    document.getElementById("historyPagination").innerHTML = "";
    return;
  }
  let html = "";
  pageItems.forEach(item => {
    html += historyItemHtml(item);
  });
  body.innerHTML = html;
  // 分页导航
  const pgEl = document.getElementById("historyPagination");
  if (pgEl) {
    let phtml = "";
    if (historyPage > 1) phtml += `<button class="page-btn" onclick="historyPage=1;loadHistoryPage()">首页</button>
      <button class="page-btn" onclick="historyPage--;loadHistoryPage()">上一页</button>`;
    phtml += `<span class="page-info">${historyPage}/${totalPages}</span>`;
    if (historyPage < totalPages) phtml += `<button class="page-btn" onclick="historyPage++;loadHistoryPage()">下一页</button>
      <button class="page-btn" onclick="historyPage=${totalPages};loadHistoryPage()">末页</button>`;
    // 跳页框：80 多页时只能一路点「下一页」太蠢
    if (totalPages > 1) phtml += `<span class="page-jump">
      <input id="historyJumpInput" class="page-jump-input" type="number" inputmode="numeric"
             min="1" max="${totalPages}" value="${historyPage}" data-total="${totalPages}"
             aria-label="跳转到第几页"
             onkeydown="if(event.key==='Enter'){event.preventDefault();historyJumpTo()}">
      <button class="page-btn" onclick="historyJumpTo()">跳转</button>
    </span>`;
    pgEl.innerHTML = phtml;
  }
}

// 跳到指定页：输入越界就夹到 [1, total]，不合法就退回当前页
function historyJumpTo() {
  const el = document.getElementById("historyJumpInput");
  if (!el) return;
  const total = parseInt(el.dataset.total || "0", 10) || 1;
  let n = parseInt(el.value, 10);
  if (!isFinite(n)) n = historyPage;
  n = Math.max(1, Math.min(total, n));
  el.value = n;
  if (n === historyPage) return;
  historyPage = n;
  loadHistoryPage();
}

function historyItemHtml(item) {
  const dyid = String(item["data-dyid"] || "0");
  const bvid = String(item.bvid || "0");
  const titleRaw = String(item.title || "(无标题)");
  const title = escapeHtml(titleRaw);
  const upName = String(item.up_name || "");
  // UP 名放在第一行、标题左侧（与标题同行）
  const upHtml = upName
    ? `<b class="history-upname" title="${escapeAttr(upName)}">${escapeHtml(upName)}</b>`
    : "";
  // 动态号 / bv号 各自独立成项，值为 0 的不显示（无意义）
  const dyidHtml = (dyid && dyid !== "0")
    ? `<span class="history-ids">动态号 ${escapeHtml(dyid)}</span>` : "";
  const bvidHtml = (bvid && bvid !== "0")
    ? `<span class="history-ids">bv号 ${escapeHtml(bvid)}</span>` : "";

  // 类型徽章：.history-type 的样式早就定义了却从未用上。
  // 判定依据是历史行的去重键：
  //   bvid === "0"        → 动态（图文/文字/专栏按 data-dyid 存）
  //   bvid 含 "#P"        → 视频分P（单集记录形如 BVxxx#P2）
  //   其余有 bvid         → 整条视频
  // 类型徽章仍按原逻辑判定（bvid===0=动态 / 含 #P=分P / 其余=视频）
  let typeCls = "video", typeTxt = "视频";
  if (bvid === "0") {
    typeCls = "dynamic"; typeTxt = "动态";
  } else if (bvid.includes("#P")) {
    typeTxt = "分P";
  }
  const typeHtml = `<span class="history-type ${typeCls}">${typeTxt}</span>`;

  // 整行不再可点跳转原网址：下载记录只作查阅用，
  // 误点整行会跳走打断浏览（尤其手机上想选中/滚动时）。移除按钮独立保留。
  const delBtn = `<button class="history-del" onclick='event.stopPropagation();confirmRemoveHistory(${jsAttr(dyid)}, ${jsAttr(bvid)}, ${jsAttr(titleRaw)})'
      title="从记录中移除" aria-label="移除">
      <svg class="i"><use href="#ic-x"/></svg></button>`;

  // 版式（左右各一个垂直居中的元素，中间两行内容）：
  //   左：类型徽章（垂直居中）
  //   中-行1：UP名称 + 标题
  //   中-行2：动态号 + bv号 + 日期
  //   右：移除按钮（垂直居中）
  return `<div class="history-item" title="${escapeAttr(titleRaw)}">
    <div class="history-badge-col">
      ${typeHtml}
    </div>
    <div class="history-info">
      <div class="history-head">
        ${upHtml}
        <div class="history-name">${title}</div>
      </div>
      <div class="history-meta">
        ${dyidHtml}
        ${bvidHtml}
        <span class="history-time">${escapeHtml(String(item.time || ""))}</span>
      </div>
    </div>
    ${delBtn}
  </div>`;
}

async function confirmRemoveHistory(dyid, bvid, title) {
  const ok = await askConfirm({
    title: "从下载记录中移除",
    message: `确定要把这条记录从「下载记录」中移除吗？`,
    lines: title ? [`标题：${title}`] : [],
    foot: "已下载的文件不会被删除，只是从下载记录列表中移除这条记录。",
    okText: "移除",
    danger: true,
  });
  if (!ok) return;
  await removeHistoryItem(dyid, bvid);
}

async function removeHistoryItem(dyid, bvid) {
  try {
    await fetch("/api/history/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dyid, bvid })
    });
    unmarkDownloaded(dyid, bvid);
    // 当前页由服务端提供，删完重新取这一页（末页删空时 loadHistoryPage 会自动回退）
    await loadHistoryPage();
  } catch (e) {
    await askNotice({ message: "移除失败: " + e.message });
  }
}

async function confirmClearHistory() {
  // 勾选「仅看当前UP主」时，只清该 UP；否则清全部
  const uid = (historyOnlyCurrent && currentData && currentData.user && currentData.user.uid)
    ? String(currentData.user.uid) : "";
  const okClear = await askConfirm({
    title: "清空下载记录",
    message: uid
      ? `确定要清空「${currentData.user.name || currentData.user.uid}」的下载记录吗？`
      : "确定要清空所有下载记录吗？",
    lines: uid ? ["其它 UP 主的记录会保留"] : [],
    foot: "已下载的文件不会被删除，只是清除「已下载」标记。",
    okText: "清空",
    danger: true,
  });
  if (!okClear) return;
  try {
    await fetch("/api/history/clear", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(uid ? { uid } : {})
    });
    // 「已下载」标记是全局集合，清历史后必须**全量**重拉一遍，
    // 否则删掉的记录在本页仍显示为已下载（增量模式只会加不会减）。
    await refreshDownloadedIndex(true);
    selectedVideos.clear();
    selectedDynamics.clear();
    historyPage = 1;
    await loadHistoryPage();
    if (currentData) rerenderCurrentTab();
  } catch (e) {
    await askNotice({ message: "清除失败: " + e.message });
  }
}

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

const STATUS_FAST_MS = 3000;   // 有活动任务：高频（进度条 3 秒一步，人眼几乎无感，传输量减半）
const IDLE_POLL_MS = 10000;    // 空闲：低频兜底（仍可感知自动化下发的任务）
// 页面隐藏（切到后台标签页）时暂停轮询，显示时恢复；避免后台无谓请求。
let pageHidden = document.hidden;
document.addEventListener("visibilitychange", () => {
  pageHidden = document.hidden;
  if (!pageHidden) {
    // 回到前台：立即恢复下载状态轮询与自动化日志轮询
    kickStatusPoll();
    if (typeof kickAutoLogPoll === "function") kickAutoLogPoll();
    if (typeof kickSyncLogPoll === "function") kickSyncLogPoll();
  }
});


// 是否存在未结束（排队/下载中/合并中）的任务
function hasActiveTasks() {
  for (const t of Object.values(downloadTasks)) {
    if (t.status !== "done" && t.status !== "error" && t.status !== "cancelled") return true;
  }
  return false;
}
// 下载面板是否打开（无 collapsed 类即视为打开）
function isDownloadPanelOpen() {
  const p = document.getElementById("downloadPanel");
  return !!p && !p.classList.contains("collapsed");
}
// 按需：**只有真的有任务在跑**才高频。
// 原先是「面板打开 OR 有活动任务」，导致面板一展开就永久 1.5s 轮询 ——
// 哪怕一条任务都没有，也在空转打服务器。面板打开只是个视觉状态，不该驱动轮询。
function statusNeedsFast() {
  return hasActiveTasks();
}
// 自适应轮询：根据当前是否需要高频决定下次间隔
// pollGeneration 用来作废「在飞的那一轮」：kick 时自增，旧链在 finally 里发现
// 代号不匹配就停止续期，避免同时存在两条 setTimeout 链（任务面板越开越快的经典原因）。
let pollGeneration = 0;
function schedulePoll(gen) {
  if (gen === undefined) {
    gen = ++pollGeneration;
  } else if (gen !== pollGeneration) {
    return;   // 旧链，已被新一轮取代
  }
  pollStatus().finally(() => {
    if (gen !== pollGeneration) return;
    pollTimer = setTimeout(() => schedulePoll(gen), statusNeedsFast() ? STATUS_FAST_MS : IDLE_POLL_MS);
  });
}
function startPolling() {
  if (pollTimer) return;
  schedulePoll();
}
// 打开面板/刚提交任务时立即拉一次，避免最多等 IDLE_POLL_MS
function kickStatusPoll() {
  pollGeneration++;
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  schedulePoll();
}

async function pollStatus() {
  // 页面隐藏时不发请求；由调用方（schedulePoll）负责下一次续期
  if (pageHidden) return;
  try {
    // 增量轮询：带上本地已知的 {task_id: _v}，服务端只回变化的那些。
    // 150 个任务全量约 61KB/轮 → 增量通常几百字节，是「任务多了会卡」的主因。
    // 没有版本表时（首次）自动走全量。
    const hasVersions = dlTaskVersions && Object.keys(dlTaskVersions).length > 0;
    const url = hasVersions
      ? "/api/status?since=" + encodeURIComponent(JSON.stringify(dlTaskVersions))
      : "/api/status";
    const resp = await fetch(url);
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    if (data.changed !== undefined || data.versions !== undefined) {
      // 增量响应：把变化的合并进本地，删掉服务端已没有的，整体替换版本表
      const changed = data.changed || {};
      for (const tid of Object.keys(changed)) {
        downloadTasks[tid] = Object.assign({}, downloadTasks[tid] || {}, changed[tid]);
      }
      const removed = data.removed || [];
      for (const tid of removed) {
        delete downloadTasks[tid];
        delete taskItemMap[tid];
      }
      dlTaskVersions = data.versions || {};
    } else {
      // 全量响应（首次或游标失效）
      downloadTasks = data.tasks || {};
      const vs = {};
      for (const [tid, t] of Object.entries(downloadTasks)) {
        vs[tid] = (t && t._v) || 0;
      }
      dlTaskVersions = vs;
    }
    // 检查是否有任务完成，只有真正完成（status=done）才标记已下载
    let needRefresh = false;
    let needIndexSync = false;
    for (const [taskId, task] of Object.entries(downloadTasks)) {
      const mapping = taskItemMap[taskId];
      if (!mapping) {
        // 页面刷新/重载前提交的任务：本地没有 task_id → 项目映射。
        // 完成后（或终态）需要重新拉一次已下载索引，才能把卡片上的「下载」刷成「已下载」。
        if (task.status === "done" && task.type !== "live" && !doneTasksNoMappingHandled.has(taskId)) {
          doneTasksNoMappingHandled.add(taskId);
          needIndexSync = true;
        }
        continue;
      }
      if (task.status === "done" && !mapping.done) {
        // 下载成功，标记为已下载
        const mid = String(mapping.id);
        if (mapping.type === "video") {
          markDownloaded("0", mid);
          selectedVideos.delete(mid);
          // 直接回写当前列表项的 downloaded 标志，保证就地重渲染立即生效
          // （避免集合 key 与 d.id 因字符串/数字类型不一致导致 .has() 失效）
          if (currentData && currentData.videos) {
            const v = currentData.videos.find(x => String(x.bvid) === mid);
            if (v) v.downloaded = true;
          }
        } else {
          markDownloaded(mapping.id, mapping.bvid || "0");
          selectedDynamics.delete(mapping.id);
          if (currentData && currentData.dynamics) {
            const d = currentData.dynamics.find(x => String(x.id) === mid);
            if (d) d.downloaded = true;
          }
        }
        mapping.done = true;
        needRefresh = true;
      } else if (task.status === "error" && !mapping.done) {
        // 下载失败，不标记为已下载；仅标记已处理避免重复，无需触发列表重绘
        mapping.done = true;
      }
    }
    renderDownloadPanel();
    if (needIndexSync) {
      // 后端会先把任务标成 done（下载器内）再写下载历史，两者之间有短暂时间差。
      // 用增量方式多补拉几次新写入的已下载键（after_id 游标，常态只回新增行），
      // 命中后即可把卡片上的「下载」刷成「已下载」。
      [0, 1500, 5000].forEach((delay) => {
        setTimeout(() => {
          refreshDownloadedIndex().then(() => {
            if (currentTab === "videos") {
              refreshVideoDownloadedBadges();
            } else if (currentTab === "dynamics") {
              refreshDynDownloadedBadges();
            } else if (selfActive) {
              refreshSelfDownloadedBadges();
            }
          });
        }, delay);
      });
    }
    // 有任务状态变化时刷新列表（按当前所在视图：我的视图用 switchSelfTab，UP主视图用 switchTab）
    if (needRefresh) {
      // 轮询只做「卡片级已下载徽标就地更新」，绝不整页重绘，避免干扰翻页/滚动/筛选。
      // 各视图都有对应的局部刷新函数，替代原先的 rerenderCurrentTab / switchSelfTab（轮询耦合 BUG 统一修复）。
      if (currentTab === "videos") {
        refreshVideoDownloadedBadges();
      } else if (currentTab === "dynamics") {
        refreshDynDownloadedBadges();
      } else if (selfActive) {
        refreshSelfDownloadedBadges();
      }
      // history 等非列表视图无需刷新（本就不重绘）
    }
  } catch (e) {
    // 忽略网络错误
  }
}

// 下载任务的时间显示：固定时刻（HH:MM:SS），不用「X秒前」。
// 相对时间每秒都在变，逼着列表每秒重画一次 —— 用户想选中复制标题时会一直被打断，
// 视觉上也是一直闪。固定时刻只在任务真的更新时才变，列表可以彻底静止。
function formatClock(ts) {
  if (!ts) return "";
  try {
    const d = new Date(Number(ts) * 1000);
    const p = (n) => String(n).padStart(2, "0");
    return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  } catch (e) {
    return "";
  }
}


function statusText(t) {
  // 录播任务（type=live）：downloading 显示「录制中」
  if (t.type === "live" && t.status === "downloading") return "录制中";
  const map = {
    queued: "排队中", downloading: "下载中", merging: "合并中",
    cancelling: "取消中", done: "已完成", error: "失败", cancelled: "已取消",
  };
  return map[t.status] || t.status;
}

function renderDownloadPanel() {
  const list = document.getElementById("downloadList");
  const statsEl = document.getElementById("dlStats");
  const ids = Object.keys(downloadTasks);

  // 统计：进行中 / 排队 / 成功 / 失败 / 已取消
  let run = 0, queued = 0, ok = 0, err = 0, cancelled = 0;
  for (const t of Object.values(downloadTasks)) {
    if (t.status === "queued") queued++;
    else if (t.status === "done") ok++;
    else if (t.status === "error") err++;
    else if (t.status === "cancelled") cancelled++;
    else run++;
  }

  if (ids.length === 0) {
    statsEl.innerHTML = `<span class="idle">空闲</span>`;
    list.innerHTML = `<div style="text-align:center;color:#7d8590;padding:20px;">暂无下载任务</div>`;
    dlRenderedIds = [];
    return;
  }

  // 统计条：进行中 / 排队 / 成功 / 失败（含成功率）
  // 只在数值真变化时写 innerHTML —— 每轮无条件重写会让这块文字闪一下。
  const statsHtml =
    `<span class="run">进行 ${run}</span>` +
    (queued ? `<span class="que">排队 ${queued}</span>` : "") +
    `<span class="ok">成功 ${ok}</span>` +
    `<span class="err">失败 ${err}</span>`;
  if (statsEl.dataset.html !== statsHtml) {
    statsEl.dataset.html = statsHtml;
    statsEl.innerHTML = statsHtml;
  }

  // 排序：活跃(排队/下载/合并/取消中)置顶，已完成沉底；同组按「创建时间」倒序(新在上)。
  // 关键：必须用 created_at 而非 time。time 每次进度更新都会变，拿它排序会让
  // 同组任务的位置每轮轮询都重新排列 —— 那就是列表「闪烁/跳动」的根源。
  const rank = { queued: 0, retrying: 0, downloading: 1, merging: 2, cancelling: 3,
                 done: 4, error: 5, cancelled: 6 };
  ids.sort((a, b) => {
    const ta = downloadTasks[a], tb = downloadTasks[b];
    const ra = rank[ta.status] ?? 9, rb = rank[tb.status] ?? 9;
    if (ra !== rb) return ra - rb;
    return (tb.created_at || tb.time || 0) - (ta.created_at || ta.time || 0);
  });

  // ===== 增量渲染 =====
  // 轮询每 1.5 秒调一次本函数。原先每次 innerHTML 全量重建，导致：
  //   ① 用户选中文字想复制标题时，DOM 被换掉 → 选中消失、复制失败
  //   ② 列表整体闪烁
  //   ③ 滚动位置跳动
  // 现在按 task_id 复用节点，只在字段真变化时写 DOM；顺序变化才移动节点。
  const listEl = list;
  const existing = {};
  for (const node of Array.from(listEl.children)) {
    const tid = node.dataset.taskId;
    if (tid) existing[tid] = node;
  }

  // 新列表顺序：按 ids 逐条取（复用或新建）
  const wantedNodes = [];
  for (const id of ids) {
    const t = downloadTasks[id];
    let node = existing[id];
    if (!node) {
      node = document.createElement("div");
      node.dataset.taskId = id;
      node.innerHTML = `
        <div class="dl-row">
          <span class="dl-msg"></span>
          <span class="dl-qn-slot"></span>
          <span class="dl-action-slot"></span>
        </div>
        <div class="dl-meta"><span class="dl-up"></span><span class="dl-st"></span><span class="dl-time"></span></div>
        <div class="dl-err-slot"></div>
        <div class="dl-bar-slot"></div>`;
      // 一次性把子元素引用缓存到节点上。updateDlItem 每轮要访问 8 个子元素，
      // 原先每次都用 querySelector（实时 DOM 查询，很慢）—— 150 个任务 × 8
      // = 每轮 1200 次查询。缓存后只剩属性读写。
      node._refs = {
        msg: node.querySelector(".dl-msg"),
        qn: node.querySelector(".dl-qn-slot"),
        action: node.querySelector(".dl-action-slot"),
        up: node.querySelector(".dl-up"),
        st: node.querySelector(".dl-st"),
        time: node.querySelector(".dl-time"),
        err: node.querySelector(".dl-err-slot"),
        bar: node.querySelector(".dl-bar-slot"),
      };
    }
    updateDlItem(node, id, t);
    wantedNodes.push(node);
  }

  // 按目标顺序重排：只在顺序与现状不一致时才动 DOM（避免无谓的 appendChild）
  let same = listEl.children.length === wantedNodes.length;
  if (same) {
    for (let i = 0; i < wantedNodes.length; i++) {
      if (listEl.children[i] !== wantedNodes[i]) { same = false; break; }
    }
  }
  if (!same) {
    // 用 DocumentFragment 一次性重排，触发一次重排而非 N 次
    const frag = document.createDocumentFragment();
    for (const n of wantedNodes) frag.appendChild(n);
    listEl.appendChild(frag);
  }
  // 清掉已不存在的任务节点
  for (const tid in existing) {
    if (!(tid in downloadTasks)) {
      const n = existing[tid];
      if (n.parentNode) n.parentNode.removeChild(n);
    }
  }
  dlRenderedIds = ids.slice();

  // 全部结束：弹一次完成提示，但**不要停止轮询**。
  // 否则后端自动化下载（定时/立即检查）新下发的任务无法被前端感知，
  // 永远显示不到面板。空闲态已由 IDLE_POLL_MS 低频兜底（见 schedulePoll），
  // statusNeedsFast() 为 false 时每 10s 拉一次，足以感知自动化任务。
  const active = ids.filter((id) =>
    !["done", "error", "cancelled"].includes(downloadTasks[id].status)
  );
  if (active.length === 0) {
    if (prevActiveCount > 0 && (ok + err + cancelled) > 0) {
      showToast(`下载完成 · 成功 ${ok} · 失败 ${err}` + (cancelled ? ` · 取消 ${cancelled}` : ""));
    }
    // 不再调用 stopPolling()，保持常驻轮询以接收自动化下发的任务
  }
  prevActiveCount = active.length;
}

// 增量更新单条任务节点：只写真正变化的字段，保住文字选中/滚动状态。
// 取节点上缓存的子元素引用；万一缓存缺失（极老的节点/结构变更）兜底查一次并补存。
function _ref(node, key) {
  const refs = node._refs;
  if (refs && refs[key] !== undefined) return refs[key];
  const sel = { msg: ".dl-msg", qn: ".dl-qn-slot", action: ".dl-action-slot",
                up: ".dl-up", st: ".dl-st", time: ".dl-time",
                err: ".dl-err-slot", bar: ".dl-bar-slot" }[key];
  if (!sel) return null;
  const el = node.querySelector(sel);
  if (refs) refs[key] = el;
  return el;
}

function updateDlItem(node, id, t) {
  const pct = Number(t.progress) || 0;

  // ===== 静态字段：整个任务生命周期内不变，只写一次 =====
  // 标题 / UP 名 / 创建时间 / 画质 在任务创建后就不会再变，所以写一次就够。
  // 这不是「省性能」，而是为了「可选中复制」：只要不碰这些节点，浏览器的
  // 文本选区就不会被折叠——用户拖着选中的标题能一直保持。
  // 用 dataset 打标记：有标记就永久跳过，不再做任何比对/写入。
  if (node.dataset.staticDone !== "1") {
    const title = t.title || t.message || statusText(t);
    const msgEl = _ref(node, "msg");
    if (msgEl) {
      msgEl.textContent = title;
      msgEl.title = title;
    }
    const upEl = _ref(node, "up");
    if (upEl) {
      const up = t.upname || "";
      upEl.textContent = up;
      upEl.style.display = up ? "" : "none";
    }
    const timeEl = _ref(node, "time");
    if (timeEl) timeEl.textContent = formatClock(t.created_at || t.time || 0);
    const qSlot = _ref(node, "qn");
    if (qSlot) {
      const q = t.quality || "";
      qSlot.innerHTML = q ? `<span class="dl-qn">${escapeHtml(q)}</span>` : "";
    }
    node.dataset.staticDone = "1";
  }

  // ===== 动态字段：状态 / 进度 / 进度条 / 错误行 / 按钮 =====
  // 这些每轮都可能变，但只碰它们所在的节点（标题那几个早已写完不再动）。
  // 状态 class 影响整卡配色（左边框、进度条颜色），单独同步。
  const cls = "dl-item " + (t.status || "");
  if (node.className !== cls) node.className = cls;

  // 操作按钮（取消/重试）：只在按钮种类变化时重建
  const aSlot = _ref(node, "action");
  if (aSlot) {
    let want = "none";
    if (["queued", "downloading", "merging", "cancelling", "retrying"].includes(t.status)) want = "cancel";
    else if (t.status === "error" || t.status === "cancelled") want = "retry";
    if (aSlot.dataset.k !== want) {
      aSlot.dataset.k = want;
      if (want === "cancel") {
        aSlot.innerHTML = `<button class="dl-btn cancel" title="取消" onclick='cancelTask(${jsAttr(id)})'><svg class="i"><use href="#ic-x"/></svg></button>`;
      } else if (want === "retry") {
        aSlot.innerHTML = `<button class="dl-btn retry" title="重试" onclick='retryTask(${jsAttr(id)})'><svg class="i"><use href="#ic-refresh"/></svg></button>`;
      } else {
        aSlot.innerHTML = "";
      }
    }
  }

  // 状态文字（下载中 · 62%）—— 只有这个数字会变
  const stEl = _ref(node, "st");
  if (stEl) {
    const want = `${statusText(t)} · ${pct}%`;
    if (stEl.textContent !== want) stEl.textContent = want;
  }

  // 错误行
  const errSlot = _ref(node, "err");
  if (errSlot) {
    let want = "";
    let cls2 = "";
    if (t.status === "error") {
      want = (t.message || "").replace(/^下载失败[:：]\s*/, "");
      cls2 = "dl-err";
    } else if (t.status === "retrying") {
      want = t.message || "等待重试...";
      cls2 = "dl-err retrying";
    } else if (t.status === "cancelled") {
      want = "已被用户取消";
      cls2 = "dl-err cancelled";
    }
    // 不挂 title 悬浮提示：错误原因已直接显示在行内，tooltip 会多弹一个黑框挡住下方任务。
    const key = want + "|" + cls2;
    if (errSlot.dataset.k !== key) {
      errSlot.dataset.k = key;
      errSlot.innerHTML = want
        ? `<div class="${cls2}">${escapeHtml(want)}</div>`
        : "";
    }
  }

  // 进度条：只改进度条的宽度，不重建整个 dl-bar（重建会让那一条闪）
  const barSlot = _ref(node, "bar");
  if (barSlot) {
    let want = "none";
    let fillCls = "";
    let width = "0%";
    if (t.type === "live" && t.status === "downloading") {
      want = "bar"; fillCls = "live-recording"; width = "100%";
    } else if (["downloading", "merging", "cancelling", "retrying"].includes(t.status)) {
      want = "bar"; fillCls = t.status; width = pct + "%";
    }
    if (barSlot.dataset.k !== want) {
      // 形态切换（有/无进度条）才重建结构
      barSlot.dataset.k = want;
      barSlot.innerHTML = want === "bar"
        ? `<div class="dl-bar"><div class="dl-bar-fill" style="width:${width}"></div></div>`
        : "";
    } else if (want === "bar") {
      // 已有进度条：只改宽度和颜色类，DOM 结构完全不动
      const fill = barSlot.querySelector(".dl-bar-fill");
      if (fill) {
        if (fill.dataset.cls !== fillCls) {
          fill.dataset.cls = fillCls;
          fill.className = "dl-bar-fill " + fillCls;
        }
        if (fill.style.width !== width) fill.style.width = width;
      }
    }
  }
}

// 操作提示 toast：type 可选 ok（默认，绿）/ info（蓝）/ warn（橙）/ err（红）。
// 支持用 \n 分行；停留时间按文案长度自适应（最长 9 秒），避免长提示来不及看。
function showToast(msg, type) {
  let el = document.getElementById("dlToast");
  if (!el) {
    el = document.createElement("div");
    el.id = "dlToast";
    el.className = "dl-toast";
    document.body.appendChild(el);
  }
  const t = type === "ok" ? "" : (type || "");
  el.className = "dl-toast" + (t ? " " + t : "");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(el._timer);
  const dur = Math.min(9000, Math.max(4000, String(msg).length * 90));
  el._timer = setTimeout(() => el.classList.remove("show"), dur);
}

async function cancelTask(taskId) {
  try {
    await fetch("/api/download/cancel", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_id: taskId }),
    });
  } catch (e) { /* 忽略网络错误 */ }
}

async function retryTask(taskId) {
  try {
    const resp = await fetch("/api/download/retry", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_id: taskId }),
    });
    const d = await resp.json();
    if (d.ok && d.task_id) {
      // 继承旧的 任务→项目 映射，便于下载成功后标记
      taskItemMap[d.task_id] = taskItemMap[taskId] || { type: "?", id: "" };
      startPolling();
    } else if (d.reason === "active_exists") {
      // 已有同视频的进行中任务，跳过重发
      showToast(d.message || "该视频正在下载中，已跳过重复提交");
    }
  } catch (e) { /* 忽略网络错误 */ }
}

// 只清真正下载成功的（done）；失败(error)/取消(cancelled) 保留，以便重试或查看，避免误删。
async function clearTasks() {
  try {
    await fetch("/api/tasks/clear", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: "{}",
    });
  } catch (e) { /* 忽略网络错误 */ }
  // 同步本地缓存：后端内存已清，但视图渲染用的是本地 downloadTasks，
  // 不在这里同步删除的话，列表不会变化（「清空已完成」点了没反应）。
  // 规则与后端一致：只留真正在跑的活跃态，其余终态全部清掉。
  const ACTIVE = ["queued", "downloading", "merging", "cancelling", "retrying"];
  for (const tid of Object.keys(downloadTasks)) {
    if (!ACTIVE.includes(downloadTasks[tid].status)) {
      delete downloadTasks[tid];
      delete taskItemMap[tid];
      delete dlTaskVersions[tid];
    }
  }
  renderDownloadPanel();
}

// 用户是否手动收起了下载面板（记住选择：刷新页面后仍不自动弹出）
let downloadPanelCollapsedByUser = false;
try {
  downloadPanelCollapsedByUser = localStorage.getItem("bili_dl_panel_collapsed") === "1";
} catch (e) { /* 隐私模式下 localStorage 不可用，忽略 */ }

function toggleDownloadPanel(force) {
  const p = document.getElementById("downloadPanel");
  if (force === undefined) {
    // 用户手动点击面板标题栏：记住这次的展开/收起偏好
    p.classList.toggle("collapsed");
    downloadPanelCollapsedByUser = !isDownloadPanelOpen();
    try { localStorage.setItem("bili_dl_panel_collapsed", downloadPanelCollapsedByUser ? "1" : "0"); } catch (e) {}
  } else if (force) {
    // 新下载任务请求展开面板：用户主动收起过时尊重其选择，不再强行弹出
    if (!downloadPanelCollapsedByUser) p.classList.remove("collapsed");
  } else {
    p.classList.add("collapsed");
  }
  // 打开面板时立即拉一次状态；关闭时停止轮询，避免后台无谓请求
  if (isDownloadPanelOpen()) {
    startPolling();
    kickStatusPoll();
  } else if (typeof stopPolling === "function") {
    stopPolling();
  }
}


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
  dlPrefs = { types, qn };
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

// 下载类型：全选 / 全不选（对应「一个都不勾选就什么都不下载」这个坑）
function setAllDlTypes(checked) {
  const ac = document.getElementById("typeCheckGroup");
  if (!ac) return;
  ac.querySelectorAll("input[type=checkbox]").forEach(cb => { cb.checked = !!checked; });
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
  }).catch(() => {});
  document.getElementById("dlModal").classList.add("show");
}
function closeDlModal() {
  document.getElementById("dlModal").classList.remove("show");
  hideAllHelp();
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
  if (px) {
    const pv = px.value.trim();
    if (pv && !/^https?:\/\//i.test(pv)) { showToast("HTTP 代理需以 http:// 或 https:// 开头"); dlSaving = false; return; }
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
    if (!d.ok) { showToast("保存失败：" + (d.error || "请检查后重试")); return; }
    // 服务端保存成功后再更新本地权威；失败时本地从未改动，自然无需回滚
    dlPrefs = { types: savedTypes || getDownloadTypeCategories(), qn: payload.qn };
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
    showToast("保存失败：" + e.message);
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
      const v = (currentData.videos || []).find(x => String(x.bvid) === String(bvid));
      // 列表里找不到该条时不强删（可能已翻页离开当前数组），交给全选框状态兜底
      if (v && !checkDownloadType("投稿视频", !!v.charge_only, true)) {
        selectedVideos.delete(bvid);
        changed = true;
      }
    }
    for (const id of Array.from(selectedDynamics)) {
      const d = (currentData.dynamics || []).find(x => String(x.id) === String(id));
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
function openSyncModal() {
  const el = document.getElementById("syncModal");
  if (el) el.classList.add("show");
  loadSyncStatus(true);
  kickSyncLogPoll();   // 实时日志：打开弹窗立即拉一次并进入高频轮询
  // 已移除旧的 window._syncPoll setInterval：它与 scheduleSyncLog 重复拉取日志，
  // 状态轮询统一由 scheduleSyncLog 承载（含 generation 防重）。
}

function closeSyncModal() {
  const el = document.getElementById("syncModal");
  if (el) el.classList.remove("show");
  stopSyncLogPolling();
}

// ---- 网盘同步实时日志轮询（与自动化下载同一套机制；仅弹窗打开时高频）----
let syncLogLastId = 0;
let syncLogSession = "";   // 服务重启后 id 变化 -> 重置游标，避免日志断层
let syncLogTimer = null;
let syncLogGeneration = 0;
let syncRunning = false;   // 同步线程是否存活（只要启用就一直 true）
let syncBusy = false;      // 本轮是否真的在扫描/上传
const SYNC_FAST_MS = 2000;
function isSyncModalOpen() {
  const m = document.getElementById("syncModal");
  return !!m && m.classList.contains("show");
}
function scheduleSyncLog(gen) {
  if (gen === undefined) {
    gen = ++syncLogGeneration;
  } else if (gen !== syncLogGeneration) {
    return;
  }
  pollSyncLog().finally(() => {
    if (gen !== syncLogGeneration) return;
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
  // 页面隐藏时不发请求；由 scheduleSyncLog 负责下一次续期
  if (pageHidden) return;
  try {
    const r = await fetch("/api/sync/log?after=" + syncLogLastId);
    if (!r.ok) return;
    const d = await r.json();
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
  el.scrollTop = el.scrollHeight;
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
      return;
    }
    syncInfo = s;
    syncBusy = !!s.busy;
    const cfg = s.config || {};
    // 只在首次打开时回填表单；轮询刷新状态时绝不能覆盖用户正在编辑、尚未保存的值。
    if (fillForm) {
      if (g("syncEnabled")) g("syncEnabled").checked = !!cfg.enabled;
      if (g("syncRemoteDir")) g("syncRemoteDir").value = cfg.remote_dir || "bilibili";
      if (g("syncSettle")) g("syncSettle").value = cfg.settle_seconds || 300;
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
      if (g("syncRetention")) g("syncRetention").value = (cfg.local_retention_days === undefined || cfg.local_retention_days === null) ? 7 : cfg.local_retention_days;
      if (g("syncRecordRetention")) g("syncRecordRetention").value = (cfg.record_retention_days === undefined || cfg.record_retention_days === null) ? 7 : cfg.record_retention_days;
      if (typeof syncRetentionToggle === "function") syncRetentionToggle();
      if (g("syncOnDup")) g("syncOnDup").value = cfg.on_dup || "overwrite";
      if (g("syncRemoteHint")) g("syncRemoteHint").textContent = cfg.remote_dir || "bilibili";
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
      // 传输引擎：本项目自研的 blblbdy（已取代 bypy）。
      const engine = s.engine || "blblbdy";
      box.appendChild(pill(s.engine_ready ? `${engine} 已就绪` : `${engine} 未就绪`,
                           s.engine_ready ? "ok" : "bad"));
      box.appendChild(pill(s.authorized ? "网盘已连接" : "网盘未连接", s.authorized ? "ok" : "bad"));
      box.appendChild(pill(cfg.enabled ? "自动同步已开启" : "自动同步已关闭", cfg.enabled ? "ok" : ""));
      const c = s.counts || {};
      // 失败 / 待传 只有大于 0 才显示；已同步始终显示
      {
        const parts = [`已同步 ${c.done || 0}`];
        const failed = Number(c.failed || 0);
        const pending = Number(c.pending || 0);
        if (failed > 0) parts.push(`失败 ${failed}`);
        if (pending > 0) parts.push(`待传 ${pending}`);
        box.appendChild(pill(parts.join(" · ")));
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
        const statTxt = up > 0 ? `+${up} 个` : "无新文件";
        box.appendChild(pill(`上次扫描 ${timeTxt}：${statTxt}`, last.error ? "bad" : ""));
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
        const st = it.status === "done" ? "done" : (it.status === "failed" ? "failed" : "running");
        recent.appendChild(_syncLine(it.name + " · " + _fmtSize(it.size) + err,
          it.status === "failed" ? "sync-bad" : "", st));
      });
    }
  } catch (e) {
    if (box) box.textContent = "读取失败: " + e.message;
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
    if (!d.ok) { showToast(d.error || "重置失败"); return; }
    showToast("已重置 " + d.reset + " 条失败记录");
    loadSyncStatus();
  } catch (e) { showToast("重置失败: " + e.message); }
}

/* 「上传后删本地」勾选时才显示保留天数，未勾选时整行禁用并置灰 */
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
  const payload = {
    enabled: !!(g("syncEnabled") && g("syncEnabled").checked),
    remote_dir: g("syncRemoteDir") ? g("syncRemoteDir").value.trim() : "",
    settle_seconds: g("syncSettle") ? (parseInt(g("syncSettle").value, 10) || 300) : 300,
    interval_seconds: g("syncInterval") ? (parseInt(g("syncInterval").value, 10) || 60) : 60,
    upload_speed_limit: g("syncSpeedLimit") ? Math.max(0, Math.min(102400, parseInt(g("syncSpeedLimit").value, 10) || 0)) : 0,
    upload_window: _readSyncWindow(),
    delete_local: !!(g("syncDeleteLocal") && g("syncDeleteLocal").checked),
    local_retention_days: g("syncRetention") ? Math.max(0, Math.min(365, parseInt(g("syncRetention").value, 10) || 0)) : 7,
    record_retention_days: g("syncRecordRetention") ? Math.max(0, Math.min(365, parseInt(g("syncRecordRetention").value, 10) || 0)) : 7,
    on_dup: g("syncOnDup") ? g("syncOnDup").value : "overwrite",
  };
  try {
    const resp = await fetch("/api/sync/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "保存失败"); return; }
    showToast(d.config && d.config.enabled ? "已保存，自动同步已开启" : "已保存");
    closeSyncModal();
  } catch (e) {
    showToast("保存失败: " + e.message);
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
                  : (d.error || "扫描失败"));
    if (d.ok) setTimeout(loadSyncStatus, 4000);
  } catch (e) {
    showToast("扫描失败: " + e.message);
  }
}

async function syncAuthStart() {
  try {
    const resp = await fetch("/api/sync/auth_url");
    const d = await resp.json();
    if (!d.ok) { showToast(d.error || "获取授权链接失败"); return; }
    window.open(d.url, "_blank", "noopener");
    const codeEl = document.getElementById("syncAuthCode");
    if (codeEl) codeEl.focus();
    showToast("已打开授权页：登录后复制授权码，粘贴到输入框再提交");
  } catch (e) {
    showToast("获取授权链接失败: " + e.message);
  }
}

async function syncAuthSubmit() {
  const el = document.getElementById("syncAuthCode");
  const code = el ? el.value.trim() : "";
  if (!code) { showToast("请先粘贴授权码"); return; }
  try {
    const resp = await fetch("/api/sync/auth_code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    const d = await resp.json();
    showToast(d.ok ? (d.message || "授权成功") : (d.error || "授权失败"));
    if (d.ok) {
      if (el) el.value = "";
      loadSyncStatus();
    }
  } catch (e) {
    showToast("授权失败: " + e.message);
  }
}

async function syncAuthChange() {
  // 「更换账号」必须真的清掉旧凭据：只把 section 的 done 类去掉只是视觉上的，
  // 旧的 bypy.json 还在，新授权码写进去也不会覆盖（等于换不了账号）。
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
    if (!d.ok) { showToast(d.error || "清除授权失败"); return; }
    showToast(d.removed ? "已清除旧的授权凭据，请重新授权" : "当前没有已保存的授权凭据，请直接授权");
    const sec = document.getElementById("syncAuthSection");
    if (sec) sec.classList.remove("done");
    const code = document.getElementById("syncAuthCode");
    if (code) { code.value = ""; code.focus(); }
    loadSyncStatus();
  } catch (e) {
    showToast("清除授权失败: " + e.message);
  }
}

// ==================== 通用确认弹窗 ====================
// 替代浏览器原生 confirm()：样式随主题、不阻塞渲染、移动端表现一致。
// 用法：if (!(await askConfirm({...}))) return;
let _confirmResolver = null;

function askConfirm(opts) {
  const o = opts || {};
  const modal = document.getElementById("confirmModal");
  if (!modal) {
    // 兜底：弹窗节点缺失时退回原生 confirm，避免功能直接失效
    return Promise.resolve(window.confirm(o.message || "确认操作？"));
  }
  // 前一个确认还开着：先按"取消"收掉，避免 Promise 悬挂
  if (_confirmResolver) {
    const r = _confirmResolver;
    _confirmResolver = null;
    try { r(false); } catch (e) {}
  }
  const setText = (id, txt) => {
    const el = document.getElementById(id);
    if (el) el.textContent = txt || "";
  };
  setText("confirmTitle", o.title || "确认");
  setText("confirmMessage", o.message || "");
  const linesEl = document.getElementById("confirmLines");
  if (linesEl) {
    linesEl.innerHTML = (o.lines || [])
      .filter(Boolean)
      .map((t) => `<li>${escapeHtml(t)}</li>`)
      .join("");
  }
  setText("confirmFoot", o.foot || "");
  const okBtn = document.getElementById("confirmOkBtn");
  if (okBtn) {
    okBtn.textContent = o.okText || "确定";
    // 危险操作（删除/清空）用红色按钮，视觉上区别于普通确认
    okBtn.classList.toggle("danger", !!o.danger);
  }
  modal.classList.add("show");
  // 让「取消」先获得焦点：危险操作时回车不应直接触发"确定"
  const cancelBtn = modal.querySelector(".btn-secondary");
  if (cancelBtn) { try { cancelBtn.focus(); } catch (e) {} }
  return new Promise((resolve) => { _confirmResolver = resolve; });
}

function resolveConfirm(ok) {
  const modal = document.getElementById("confirmModal");
  if (modal) modal.classList.remove("show");
  const r = _confirmResolver;
  _confirmResolver = null;
  if (r) { try { r(!!ok); } catch (e) {} }
}

// 站内提示弹窗：复用 confirmModal，但隐藏「取消」、只留一个「知道了」。
// 替代浏览器原生 alert() —— 样式随主题、不阻塞渲染、移动端表现一致。
// 与 askConfirm 的区别：只有一个出口，不需要用户做选择。
function askNotice(opts) {
  const o = opts || {};
  const modal = document.getElementById("confirmModal");
  if (!modal) {
    // 兜底：节点缺失时退回原生 alert
    window.alert(o.message || "");
    return Promise.resolve();
  }
  if (_confirmResolver) {
    const r = _confirmResolver;
    _confirmResolver = null;
    try { r(false); } catch (e) {}
  }
  const setText = (id, txt) => {
    const el = document.getElementById(id);
    if (el) el.textContent = txt || "";
  };
  setText("confirmTitle", o.title || "提示");
  setText("confirmMessage", o.message || "");
  const linesEl = document.getElementById("confirmLines");
  if (linesEl) {
    linesEl.innerHTML = (o.lines || []).filter(Boolean)
      .map((t) => `<li>${escapeHtml(t)}</li>`).join("");
  }
  setText("confirmFoot", o.foot || "");
  const okBtn = document.getElementById("confirmOkBtn");
  const cancelBtn = document.getElementById("confirmCancelBtn");
  if (okBtn) {
    okBtn.textContent = o.okText || "知道了";
    okBtn.classList.remove("danger");
    try { okBtn.focus(); } catch (e) {}
  }
  if (cancelBtn) cancelBtn.style.display = "none";   // 提示模式：隐藏取消
  modal.classList.add("show");
  return new Promise((resolve) => {
    // 包一层，关闭后恢复「取消」按钮，避免影响后续 askConfirm
    _confirmResolver = (v) => {
      if (cancelBtn) cancelBtn.style.display = "";
      resolve(v);
    };
  });
}

// ==================== 直播录制 ====================
let liveStatusInfo = null;        // /api/live/status 的最新结果
let liveSessionByMid = {};        // mid -> 会话（供监控列表显示「录制中」）
let livePollTimer = null;
let livePollGen = 0;
let liveLogLastId = 0;

const LIVE_FAST_MS = 3000;        // 有录制任务时快轮询
const LIVE_IDLE_MS = 30000;       // 空闲慢轮询（无录制时没必要 15 秒问一次）

function hasActiveLiveRecord() {
  return Object.values(liveSessionByMid).some(
    (x) => x && (x.status === "recording" || x.status === "reconnecting"));
}

function scheduleLivePoll(gen) {
  if (gen === undefined) gen = ++livePollGen;
  else if (gen !== livePollGen) return;
  pollLiveStatus().finally(() => {
    if (gen !== livePollGen) return;
    livePollTimer = setTimeout(() => scheduleLivePoll(gen),
      hasActiveLiveRecord() ? LIVE_FAST_MS : LIVE_IDLE_MS);
  });
}

function startLivePoll() {
  if (livePollTimer) return;
  scheduleLivePoll();
}

function kickLivePoll() {
  livePollGen++;
  if (livePollTimer) { clearTimeout(livePollTimer); livePollTimer = null; }
  scheduleLivePoll();
}

async function pollLiveStatus() {
  if (pageHidden) return;
  try {
    const r = await fetch("/api/live/status");
    if (!r.ok) return;
    const d = await r.json();
    if (!d.ok) return;
    liveStatusInfo = d;
    const map = {};
    for (const sess of (d.sessions || [])) map[String(sess.mid)] = sess;
    const changed = Object.keys(map).length !== Object.keys(liveSessionByMid).length
      || Object.keys(map).some((k) => {
           const a = map[k], b = liveSessionByMid[k];
           return !b || a.status !== b.status || (a.segments || []).length !== (b.segments || []).length;
         });
    liveSessionByMid = map;
    renderLivePanel();
    if (changed) renderAutoList();   // 录制状态变化时刷新监控列表上的按钮文案
    if (isLivePanelOpen()) await pollLiveLog();
  } catch (e) { /* 轮询失败忽略 */ }
}

async function pollLiveLog() {
  try {
    const r = await fetch("/api/live/log?after=" + liveLogLastId);
    if (!r.ok) return;
    const d = await r.json();
    if (typeof d.last_id === "number") liveLogLastId = d.last_id;
    if (d.logs && d.logs.length) appendLiveLogs(d.logs);
  } catch (e) {}
}

function appendLiveLogs(logs) {
  const el = document.getElementById("liveLog");
  if (!el) return;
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
  while (el.childNodes.length > 200) el.removeChild(el.firstChild);
  el.scrollTop = el.scrollHeight;
}

function isLivePanelOpen() {
  const m = document.getElementById("liveModal");
  return !!m && m.classList.contains("show");
}

// 开启/关闭某 UP 的自动录播标记（存在 auto_uids 项里，随监控列表一起持久化）
async function toggleLiveRecord(uid) {
  const u = autoUpList.find((x) => String(x.uid) === String(uid));
  if (!u) return;
  const sess = liveSessionByMid[String(uid)];
  if (sess && (sess.status === "recording" || sess.status === "reconnecting")) {
    // 正在录制：这个按钮显示「录制中」，点击就是停止当前录制（与悬停提示一致）
    await liveStop(uid);
    return;
  }
  const turningOn = !u.live_record;
  if (!turningOn) {
    u.live_record = false;
    markAutoUidsDirty();
    renderAutoList();
    showToast("已关闭自动录播");
    return;
  }
  // 逐 UP 的「录播」标记：直接开启，不弹总开关提示（总开关是否开启由「直播录制」面板单独管理）
  u.live_record = true;
  markAutoUidsDirty();
  renderAutoList();
  // 打开后立刻试一次：若他此刻正在直播，马上开录，不用等下一次定时检查
  try {
    const r = await fetch("/api/live/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid: String(uid), uname: u.name || "" }),
    });
    const d = await r.json();
    if (d.ok) {
      if (d.already) showToast("该 UP 正在录制中", "info");
      else showToast(`开始录制\n${u.name || uid}`, "ok");
      kickLivePoll();
    } else if (d.need_enable) {
      // 总开关未开启：录播标记已保留，但不再弹提示（总开关由「直播录制」面板单独管理）
      kickLivePoll();
    } else if (d.error && d.error !== "当前未开播") {
      showToast(`已开启自动录播\n${d.error}`, "warn");
    } else {
      showToast(`已开启自动录播\n${u.name || uid} 开播后会自动录制`, "ok");
    }
  } catch (e) {
    showToast(`已开启自动录播\n${u.name || uid} 开播后会自动录制`, "ok");
  }
}

// 手动开始/停止录制（录制面板里用，不限于监控列表）
async function liveStartManual() {
  const midEl = document.getElementById("liveManualMid");
  if (!(liveStatusInfo && liveStatusInfo.config && liveStatusInfo.config.live_record_enabled)) {
    // 总开关关闭时手动录制按钮是禁用的；这里兜底直接返回，不弹任何提示
    return;
  }
  const mid = (midEl ? midEl.value : "").trim();
  if (!/^\d+$/.test(mid)) { showToast("请输入有效的 UP 主 UID（纯数字）"); return; }
  const u = autoUpList.find((x) => String(x.uid) === mid);
  try {
    const r = await fetch("/api/live/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid, uname: u ? (u.name || "") : "" }),
    });
    const d = await r.json();
    if (d.ok) {
      if (d.already) showToast("该 UP 正在录制中", "info");
      else showToast(`开始录制\n${u ? (u.name || mid) : mid}`, "ok");
      if (midEl) midEl.value = "";
      kickLivePoll();
    } else {
      showToast(`无法开始录制\n${d.error || "开始录制失败"}`, "warn");
    }
  } catch (e) { showToast(`无法开始录制\n${e.message}`, "err"); }
}

async function liveStop(mid) {
  try {
    const r = await fetch("/api/live/stop", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid: String(mid) }),
    });
    const d = await r.json();
    if (d.ok) showToast("已停止录制", "ok");
    else showToast(`停止失败\n${d.error || "该 UP 没有进行中的录制"}`, "warn");
    kickLivePoll();
  } catch (e) { showToast(`停止失败\n${e.message}`, "err"); }
}

// 渲染录制面板：会话列表 + 配置
function renderLivePanel() {
  const listEl = document.getElementById("liveSessions");
  const cfgEl = document.getElementById("liveCfgState");
  if (!listEl) return;
  const d = liveStatusInfo;
  if (!d) { listEl.innerHTML = '<div class="live-empty">加载中…</div>'; return; }
  renderLiveStatusBox(d);
  const sessions = d.sessions || [];
  if (!sessions.length) {
    // 空态给出可操作的三步指引，而不是一句「暂无」
    const autoOn = d.config && d.config.live_record_enabled;
    listEl.innerHTML = `<div class="live-empty">
      <div class="live-empty-title">暂无录制任务</div>
      <ol class="live-empty-steps">
        <li>${autoOn ? "录播总开关已开启 ✓" : "先在「录制设置」勾选「开启录播总开关」并保存"}</li>
        <li>到「自动下载」的监控列表里，点某个 UP 的「录播」按钮</li>
        <li>该 UP 开播后会自动开始录制；也可在「手动录制」输入 UID 立即开录</li>
      </ol>
    </div>`;
  } else {
    listEl.innerHTML = sessions.map((s) => {
      const segs = s.segments || [];
      const sizeTxt = fmtBytes(s.total_size || 0);
      // active 必须先算：下面「已录时长」和状态样式都要用它。
      // （上一版误把它放在使用之后，触发 TDZ 的 ReferenceError，整个面板渲染中断。）
      const active = s.status === "recording" || s.status === "reconnecting";
      const started = s.started_at ? new Date(s.started_at * 1000).toLocaleString("zh-CN") : "";
      // 录制中显示「已录时长」，比只给开始时间更有用（长直播时尤其明显）。
      // 进行中按"此刻"算，已结束则用结束时间。
      let endedAt = s.ended_at || 0;
      if (!endedAt && active) endedAt = Math.floor(Date.now() / 1000);
      const durTxt = (s.started_at && endedAt > s.started_at)
        ? ` · 已录 ${fmtDuration(endedAt - s.started_at)}` : "";
      const stTxt = { recording: "录制中", reconnecting: "断流重连中", stopped: "已停止", cancelled: "已停止", error: "异常结束" }[s.status] || s.status;
      const stCls = active ? "running" : (s.status === "error" ? "err" : "off");
      const stopBtn = active
        ? `<button class="btn-text" onclick='liveStop(${jsAttr(s.mid)})'>停止</button>` : "";

      const errLine = s.error ? `<div class="live-err">${escapeHtml(s.error)}</div>` : "";
      // 分段多时只列最近 5 个，其余折叠 —— 一场 6 小时直播按 30 分钟分段有 12 个文件，
      // 全铺开会把面板撑得很长，反而看不清关键状态。
      let segList = "";
      if (segs.length) {
        const shown = segs.slice(-5);
        const more = segs.length - shown.length;
        segList = `<div class="live-segs">`
          + (more > 0 ? `<span class="live-segs-more">另有 ${more} 个较早文件…</span>` : "")
          + shown.map((g) => `<span title="${escapeAttr(g.path || g.name)}">${escapeHtml(g.name)} · ${fmtBytes(g.size || 0)}</span>`).join("")
          + `</div>`;
      }
      return `<div class="live-session">
        <div class="live-session-head">
          <span class="status-pill ${stCls}"><i class="dot"></i>${stTxt}</span>
          <span class="live-uname">${escapeHtml(s.uname || ("UID:" + s.mid))}</span>
          ${s.uname ? `<span class="live-uid">UID ${escapeHtml(String(s.mid))}</span>` : ""}
          <span class="live-meta">${sizeTxt}${s.retry ? ` · 重连 ${s.retry} 次` : ""}</span>
          <span class="live-actions">${stopBtn}</span>
        </div>
        <div class="live-title-line" title="${escapeAttr(s.title || "")}">${escapeHtml(s.title || "（无标题）")}</div>
        <div class="live-sub">${started}${durTxt}${segs.length ? ` · ${segs.length} 个文件` : ""}</div>
        ${segList}
        ${errLine}
      </div>`;
    }).join("");
  }
  if (cfgEl && d.config) {
    // 只显示「开 / 关」：画质、分段等值就在下方表单里，再复述一遍是重复信息。
    const on = !!d.config.live_record_enabled;
    cfgEl.textContent = on ? "已开启" : "已关闭";
    cfgEl.classList.toggle("on", on);
    // 手动录制按钮跟着总开关状态禁用/启用，避免点了才弹失败提示
    updateLiveManualState(on);
  }
}

// 手动录制区域随录播总开关状态联动：关闭时输入框与按钮置灰，不弹提示。
function updateLiveManualState(enabled) {
  const btn = document.getElementById("liveManualBtn");
  const inp = document.getElementById("liveManualMid");
  if (btn) {
    btn.disabled = !enabled;
    btn.title = enabled ? "" : "录播总开关已关闭：请先在「录制设置」勾选「开启录播总开关」并保存";
  }
  if (inp) {
    inp.disabled = !enabled;
    inp.placeholder = enabled ? "输入 UP 主 UID（纯数字）" : "请先开启录播总开关";
  }
}

// 秒 → 「1 小时 23 分」/「23 分 45 秒」/「45 秒」
function fmtDuration(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  // 录制时长按分钟显示（秒级抖动没必要）。
  // 两个边界必须处理：
  //   不足 1 分钟 → 显示「<1 分钟」，而不是「0 分钟」
  //   超过 1 小时 → 仍用「X 小时 Y 分」，否则 2 小时会变成「120 分钟」
  if (h > 0) return `${h} 小时 ${m} 分`;
  if (m > 0) return `${m} 分钟`;
  return "<1 分钟";
}

// 顶部状态栏：与「网盘同步」的 syncStatusBox 同一套 status-pill 样式。
// 只放「需要一眼看到」的汇总信息，详细字段在下方卡片里。
function renderLiveStatusBox(d) {
  const box = document.getElementById("liveStatusBox");
  if (!box) return;
  const cfg = d.config || {};
  const sessions = d.sessions || [];
  const running = sessions.filter((x) => x.status === "recording" || x.status === "reconnecting").length;
  const totalSize = sessions.reduce((a, x) => a + (x.total_size || 0), 0);
  const pill = (text, cls) => `<span class="status-pill${cls ? " " + cls : ""}"><i class="dot"></i>${escapeHtml(text)}</span>`;
  box.innerHTML = [
    pill(cfg.live_record_enabled ? "录播总开关已开启" : "录播总开关已关闭", cfg.live_record_enabled ? "ok" : ""),
    running ? pill(`录制中 ${running}`, "ok") : pill("空闲"),
    sessions.length ? pill(`共 ${sessions.length} 个会话 · ${fmtBytes(totalSize)}`) : "",
  ].filter(Boolean).join("");
}

// 清空日志显示（只清 DOM，不影响服务端缓冲区）
function clearLiveLog() {
  const el = document.getElementById("liveLog");
  if (el) el.innerHTML = "";
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + " GB";
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

function openLiveModal() {
  const el = document.getElementById("liveModal");
  if (el) el.classList.add("show");
  loadLiveConfigForm();
  renderLivePanel();
  liveLogLastId = 0;
  const logEl = document.getElementById("liveLog");
  if (logEl) logEl.innerHTML = "";
  kickLivePoll();
}

function closeLiveModal() {
  const el = document.getElementById("liveModal");
  if (el) el.classList.remove("show");
}

function loadLiveConfigForm() {
  const d = liveStatusInfo;
  if (!d || !d.config) return;
  const c = d.config;
  const g = (id) => document.getElementById(id);
  if (g("liveEnabled")) g("liveEnabled").checked = !!c.live_record_enabled;
  if (g("liveQn")) g("liveQn").value = String(c.live_qn || 10000);
  if (g("liveSegment")) g("liveSegment").value = String(c.live_segment_minutes ?? 30);
  if (g("liveDelay")) g("liveDelay").value = String(c.live_reconnect_delay ?? 30);
  if (g("liveMaxRetry")) g("liveMaxRetry").value = String(c.live_max_retry ?? 10);
  updateLiveManualState(!!c.live_record_enabled);
}


async function saveLiveConfig() {
  const g = (id) => document.getElementById(id);
  const payload = {
    live_record_enabled: !!(g("liveEnabled") && g("liveEnabled").checked),
    live_qn: parseInt((g("liveQn") || {}).value, 10) || 10000,
    live_segment_minutes: Math.max(0, Math.min(360, parseInt((g("liveSegment") || {}).value, 10) || 0)),
    live_reconnect_delay: Math.max(5, Math.min(600, parseInt((g("liveDelay") || {}).value, 10) || 30)),
    live_max_retry: Math.max(0, Math.min(100, parseInt((g("liveMaxRetry") || {}).value, 10) || 10)),
  };
  try {
    const r = await fetch("/api/live/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!d.ok) { showToast(d.error || "保存失败", "err"); return; }
    showToast(d.stopped ? `直播设置已保存\n总开关已关闭，已停止 ${d.stopped} 个录制中的任务` : "直播设置已保存", d.stopped ? "warn" : "ok");
    kickLivePoll();
  } catch (e) { showToast(`保存失败\n${e.message}`, "err"); }
}

// ==================== Cookie 管理 ====================

// ==================== 自动化下载弹窗 ====================
let autoStatus = {}; // uid → {has_new, count}
let autoStatusAt = 0; // 上次拉取 autoStatus 的时间戳（客户端 5 分钟节流用）
let autoLogLastId = 0;   // 实时日志轮询游标
let autoLogTimer = null; // 轮询定时器
let autoRunning = false; // 自动化是否在运行

function openAutoModal() {
  document.getElementById("autoModal").classList.add("show");
  loadAutoData();
  kickAutoLogPoll();
}
async function loadAutoData() {
  try {
    const r = await fetch("/api/config");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const cfg = await r.json();
    // 每次都从服务器重新读取监控列表：未保存的改动在关闭弹窗时即作废，
    // 再次打开看到的就是服务器上的真实状态（所见即已保存）。
    autoUpList = cfg.auto_uids || [];
    clearAutoUidsDirty();
    // 同步起始日期
    const di = document.getElementById("autoCutoffDate");
    if (di) di.value = cfg.auto_cutoff_date || "";
    // 同步定时检查开关和间隔
    const toggle = document.getElementById("autoScheduleToggle");
    const sel = document.getElementById("autoIntervalSel");
    if (toggle) toggle.checked = cfg.auto_schedule_enabled || false;
    if (sel) {
      sel.disabled = !(cfg.auto_schedule_enabled || false);
      sel.value = String(cfg.auto_interval || 1800);
    }
    // 同步高级设置：风控冷却 / 完成通知（分P集数上限已统一到下载设置）
    const cd = document.getElementById("autoCooldown");
    if (cd) cd.value = cfg.auto_cooldown_minutes && String(cfg.auto_cooldown_minutes) !== "0" ? cfg.auto_cooldown_minutes : "";
    const nu = document.getElementById("autoNotifyUrls");
    if (nu) nu.value = cfg.wecom_webhook || "";
    // 查询最新状态（未下载数量角标）。
    // 关键节流：这个接口会为**每个监控 UP 各打一次 B站接口**（首次，之后走 5 分钟
    // 服务端缓冲）。用户反复开关弹窗时不该每次都触发一遍 —— 这里在客户端也做
    // 一次 5 分钟节流，窗口期内直接复用上次结果，不再发请求。
    const _AUTO_STATUS_TTL = 5 * 60 * 1000;
    const nowTs = Date.now();
    if (autoUpList.length) {
      if (!autoStatus || !autoStatusAt || (nowTs - autoStatusAt) > _AUTO_STATUS_TTL) {
        const sr = await fetch("/api/auto/status", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uids: autoUpList }),
        });
        autoStatus = await sr.json();
        autoStatusAt = Date.now();
      }
    } else {
      autoStatus = {};
      autoStatusAt = 0;
    }
  } catch (e) {
    autoStatus = {};
  }
  renderAutoList();
  syncMonitorBtn();
  refillAutoFaces();
}
async function addAutoUpManually() {
  const inp = document.getElementById("autoUidInput");
  if (!inp) return;
  const raw = inp.value.trim();
  if (!raw) return;
  const m = raw.match(/space\.bilibili\.com\/(\d+)/) || raw.match(/^(\d+)$/);
  if (!m) { await askNotice({ message: "请输入有效的UID或UP主主页链接" }); return; }
  const uid = m[1];
  if (autoUpList.some(u => String(u.uid) === uid)) { await askNotice({ message: "该UP主已在列表中" }); return; }
  inp.value = "";
  inp.placeholder = "正在获取UP主名...";
  let name = "";
  let face = "";
  try {
    const resp = await fetch(`/api/search?query=${encodeURIComponent(uid)}`);
    const d = await resp.json();
    name = (d.user && d.user.name) || "";
    face = (d.user && d.user.face) || "";
  } catch (e) { /* 忽略 */ }
  autoUpList.push({ uid, name: name || "UID:" + uid, face: face || "", enabled: true });
  inp.placeholder = "输入UID或主页链接手动添加";
  // 不即时落库：等用户点「保存设置」，避免误加就永久写进配置
  markAutoUidsDirty();
  renderAutoList();
}
function closeAutoModal() {
  document.getElementById("autoModal").classList.remove("show");
  stopAutoLogPolling();
  // 关闭即丢弃未保存改动：下次打开 loadAutoData() 会从服务器重新读，
  // 界面回到真实状态。不额外弹提示（用户已明确不要这个打扰）。
  clearAutoUidsDirty();
}

// ---- 自动化实时日志轮询（按需：自动化运行或弹窗打开才高频）----
const AUTO_FAST_MS = 2000;     // 弹窗打开：高频
const AUTO_IDLE_MS = 30000;    // 弹窗关闭：低频兜底（只为了右下角「自动监控中」提示）
function isAutoModalOpen() {
  const m = document.getElementById("autoModal");
  return !!m && m.classList.contains("show");
}
// 弹窗打开才高频；关着时降到 30 秒。
// 原先是 autoRunning || 弹窗打开 → 只要自动化在跑，哪怕弹窗关着也每 2 秒拉一次日志，
// 用户根本看不到那些日志，纯属空转打服务器。
function autoLogInterval() {
  return isAutoModalOpen() ? AUTO_FAST_MS : AUTO_IDLE_MS;
}
let autoLogGeneration = 0;   // 与 pollGeneration 同理：防止 kick 后出现两条并行的日志轮询链
function scheduleAutoLog(gen) {
  if (gen === undefined) {
    gen = ++autoLogGeneration;
  } else if (gen !== autoLogGeneration) {
    return;
  }
  pollAutoLog().finally(() => {
    if (gen !== autoLogGeneration) return;
    autoLogTimer = setTimeout(() => scheduleAutoLog(gen), autoLogInterval());
  });
}
function startAutoLogPolling() {
  if (autoLogTimer) return;
  scheduleAutoLog();
}
// 打开弹窗时立即拉一次，避免最多等 IDLE_POLL_MS
function kickAutoLogPoll() {
  autoLogGeneration++;
  if (autoLogTimer) { clearTimeout(autoLogTimer); autoLogTimer = null; }
  scheduleAutoLog();
}
function stopAutoLogPolling() {
  autoLogGeneration++;   // 让在飞的一轮不再续期
  if (autoLogTimer) { clearTimeout(autoLogTimer); autoLogTimer = null; }
}
async function pollAutoLog() {
  // 页面隐藏时不发请求；由 scheduleAutoLog 负责下一次续期
  if (pageHidden) return;
  try {
    const r = await fetch("/api/auto/log?after=" + autoLogLastId);
    if (!r.ok) return;
    const d = await r.json();
    if (typeof d.last_id === "number") autoLogLastId = d.last_id;
    autoRunning = !!d.running;
    updateAutoRunIndicator();
    updateAutoFloat();
    if (d.logs && d.logs.length) appendAutoLogs(d.logs);
  } catch (e) { /* 轮询失败忽略 */ }
}
function appendAutoLogs(logs) {
  const el = document.getElementById("autoLog");
  if (!el) return;
  const frag = document.createDocumentFragment();
  for (const l of logs) {
    const div = document.createElement("div");
    div.style.color = l.level === "error" ? "#ff7b72" : l.level === "warn" ? "#d29922" : "#9da7b3";
    div.textContent = `[${l.ts}] ${l.msg}`;
    frag.appendChild(div);
  }
  el.appendChild(frag);
  // 限制 DOM 数量，避免长时运行后卡顿
  while (el.childNodes.length > 300) el.removeChild(el.firstChild);
  el.scrollTop = el.scrollHeight;
}
function updateAutoRunIndicator() {
  const pill = document.getElementById("autoRunPill");
  const txt = document.getElementById("autoRunText");
  if (pill) pill.classList.toggle("running", autoRunning);
  if (txt) txt.textContent = autoRunning ? "运行中" : "空闲";
}
function updateAutoFloat() {
  const f = document.getElementById("autoFloat");
  if (!f) return;
  f.style.display = autoRunning ? "flex" : "none";
  const dot = document.getElementById("autoFloatDot");
  if (dot) dot.classList.toggle("running", autoRunning);
}
function clearAutoLog() {
  const el = document.getElementById("autoLog");
  if (el) el.innerHTML = "";
  showToast("已清空当前显示；完整历史请通过「导出」下载日志文件");
}
async function exportAutoLog() {
  // 通过 fetch 下载服务端日志文件，确保走 fetch 包装器注入 token
  try {
    const resp = await fetch("/api/logs/download");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const blob = new Blob([await resp.text()], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "auto_log.txt";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast("已导出自动下载日志", "ok");
  } catch (e) {
    showToast("导出失败: " + (e.message || e), "err");
  }
}
// 监控UP主头像兜底：老数据没有 face 字段时用免登录的 /api/up_card 补，
// 与常用UP主列表同一接口；每轮最多 6 个，失败冷却 24 小时。
let _autoFaceRetryAt = {};
async function refillAutoFaces() {
  const now = Date.now();
  const missing = autoUpList.filter((u) => {
    if (u.face) return false;
    return now >= (_autoFaceRetryAt[u.uid] || 0);
  }).slice(0, 6);
  if (!missing.length) return;
  let changed = false;
  for (const u of missing) {
    try {
      const resp = await fetch("/api/up_card?mid=" + encodeURIComponent(u.uid));
      if (!resp.ok) { _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000; continue; }
      const d = await resp.json();
      if (d.ok && d.face && /^https?:\/\//i.test(d.face)) {
        u.face = d.face;
        if (!u.name && d.name) u.name = d.name;
        changed = true;
      } else {
        _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
      }
    } catch (e) {
      _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
    }
  }
  if (changed) { renderAutoList(); markAutoUidsDirty(); }
}

// 自动下载顶部状态胶囊：与网盘同步/直播录制同一套 status-pill 规格。
function renderAutoStatusBox(upCount, newTotal) {
  const box = document.getElementById("autoStatusBox");
  if (!box) return;
  const cfg = (typeof dlPrefs === "object" && dlPrefs) ? dlPrefs : null;
  const pill = (text, cls) => `<span class="status-pill${cls ? " " + cls : ""}"><i class="dot"></i>${escapeHtml(text)}</span>`;
  const autoOn = !!document.getElementById("autoScheduleToggle")?.checked;
  box.innerHTML = [
    pill(`监控 ${upCount} 个`, "idle"),
    autoOn ? pill("定时检查已开启", "ok") : pill("定时检查已关闭"),
    newTotal > 0 ? pill(`${newTotal} 个待下载`, "ok") : pill("暂无新内容"),
  ].join("");
}

function renderAutoList() {
  const el = document.getElementById("autoUpList");
  if (!el) return;
  if (!autoUpList.length) {
    el.innerHTML = `<div class="live-empty">暂无监控 UP 主。在上方输入 UID 或主页链接添加。</div>`;
    renderAutoStatusBox(0, 0);
    return;
  }
  let newTotal = 0;
  el.innerHTML = autoUpList.map(u => {
    const uid = String(u.uid);
    const enabled = u.enabled !== false;
    const st = autoStatus[uid] || {};
    if (st.has_new && enabled) newTotal += st.count;
    const badge = st.has_new && enabled ? `<span class="fav-up-badge new">${st.count}</span>` : "";
    const checkIcon = enabled
      ? `<span style="width:12px;height:12px;border-radius:50%;background:#fb7299;flex-shrink:0;"></span>`
      : `<span style="width:12px;height:12px;border-radius:50%;border:1.5px solid #30363d;flex-shrink:0;"></span>`;
    const init = escapeHtml((u.name || "?").slice(0, 1));
    const avatar = u.face
      ? `<img class="au-avatar" src="${escapeAttr(u.face)}" onerror="var p=this.nextElementSibling;if(p){this.style.display='none';p.style.display='flex';}else{this.style.visibility='hidden';}"><span class="au-avatar" style="display:none;align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:11px;">${init}</span>`
      : `<span class="au-avatar" style="display:flex;align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:11px;">${init}</span>`;
    // 「录直播」开关：仅当该 UP 在这轮直播状态里正在录制或用户勾选时点亮。
    // 用独立按钮而不是整行点击 —— 整行点击已用于开关「监控」，
    // 两者语义完全不同，混在一起会误触。
    const _sess = liveSessionByMid[uid];
    const recording = !!(_sess && (_sess.status === "recording" || _sess.status === "reconnecting"));
    const liveOn = !!(u.live_record);
    const liveBtn = liveOn
      ? `<button class="au-live on" onclick="event.stopPropagation(); toggleLiveRecord('${escapeAttr(uid)}')"
                 title="${recording ? "正在录制，点击停止" : "已开启自动录播，点击关闭"}">
           <svg class="i"><use href="#ic-live"/></svg>${recording ? "录制中" : "录播"}
         </button>`
      : `<button class="au-live" onclick="event.stopPropagation(); toggleLiveRecord('${escapeAttr(uid)}')"
                 title="开启后该 UP 开播会自动录制">
           <svg class="i"><use href="#ic-live"/></svg>录播
         </button>`;
    // 只显示头像：昵称文字去掉，胶囊宽度省下来给头像/徽章/按钮。
    // 身份信息仍在 title 里（悬停可见 昵称 + UID），不会认不出是谁。
    const titleText = (u.name ? (u.name + " ") : "") + "UID:" + uid;
    return `<div class="auto-up-item${enabled ? " checked" : ""}" onclick="toggleAutoUp('${escapeAttr(uid)}')" title="${escapeAttr(titleText)}">
      ${checkIcon}
      ${avatar}
      ${badge}
      ${liveBtn}
      <button class="au-remove" onclick="event.stopPropagation(); removeAutoUp('${escapeAttr(uid)}')" title="移出列表">&times;</button>
    </div>`;
  }).join("");
  // 汇总信息统一放到顶部 sync-status 胶囊区（与网盘同步/直播录制同一个展示位置）
  renderAutoStatusBox(autoUpList.length, newTotal);
  // 折叠/展开：判断是否超过两行，决定「更多」按钮显隐
  const moreBtn = document.getElementById("autoUpMore");
  if (moreBtn) {
    if (el.classList.contains("expanded")) {
      moreBtn.classList.add("visible");
      moreBtn.textContent = "收起";
    } else {
      const overflow = el.scrollHeight > el.clientHeight + 1;
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.textContent = "更多";
    }
  }
}

function toggleAutoUpExpand() {
  const el = document.getElementById("autoUpList");
  if (!el) return;
  el.classList.toggle("expanded");
  const moreBtn = document.getElementById("autoUpMore");
  if (!moreBtn) return;
  if (el.classList.contains("expanded")) {
    moreBtn.classList.add("visible");
    moreBtn.textContent = "收起";
  } else {
    const overflow = el.scrollHeight > el.clientHeight + 1;
    moreBtn.classList.toggle("visible", overflow);
    moreBtn.textContent = "更多";
  }
}
// 监控列表是否有未保存改动。
// 勾选/取消/移除/全选反选/加录播 都只改内存，必须点「保存设置」才落库 ——
// 这样误点可以取消，不会一碰就永久改了服务器配置。
let autoUidsDirty = false;

// 标记有未保存改动，并在弹窗里提示（同时把保存按钮高亮，让用户知道要点它）
function markAutoUidsDirty() {
  autoUidsDirty = true;
  const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
  if (btn && !btn.dataset.dirty) {
    btn.dataset.dirty = "1";
    btn.dataset.origText = btn.textContent;
    btn.textContent = "保存设置 ●";
  }
}

// 清掉脏标记（保存成功后调用）
function clearAutoUidsDirty() {
  autoUidsDirty = false;
  const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
  if (btn && btn.dataset.dirty) {
    btn.textContent = btn.dataset.origText || "保存设置";
    delete btn.dataset.dirty;
    delete btn.dataset.origText;
  }
}

async function saveAutoCutoffDate() {
  const input = document.getElementById("autoCutoffDate");
  const val = input ? input.value : "";
  try {
    await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_cutoff_date: val }),
    });
  } catch (e) { /* 忽略 */ }
}
async function toggleAutoSchedule() {
  const toggle = document.getElementById("autoScheduleToggle");
  const sel = document.getElementById("autoIntervalSel");
  const enabled = toggle ? toggle.checked : false;
  if (sel) sel.disabled = !enabled;
  // 顶部胶囊要立刻反映"已开启/已关闭"，否则要点开弹窗才更新
  renderAutoStatusBox(autoUpList.length, 0);
  try {
    await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_schedule_enabled: enabled }),
    });
  } catch (e) { /* 忽略 */ }
}
async function saveAutoInterval() {
  const sel = document.getElementById("autoIntervalSel");
  const val = sel ? parseInt(sel.value, 10) : 1800;
  try {
    await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_interval: val }),
    });
  } catch (e) { /* 忽略 */ }
}
// 保存自动化高级设置：风控冷却 / 完成通知 企业微信 webhook（分P集数上限已统一到下载设置）
async function saveAutoAdvanced() {
  const cdEl = document.getElementById("autoCooldown");
  const nuEl = document.getElementById("autoNotifyUrls");
  const cooldown = cdEl && cdEl.value ? Math.max(0, parseInt(cdEl.value, 10) || 0) : 0;
  const wecom_webhook = nuEl ? (nuEl.value || "").trim() : "";
  try {
    // 监控列表（auto_uids）也在这里一并提交：勾选/反选/移除/加录播 都只改内存，
    // 由这一次保存统一落库。原先各操作各存一次，误点即永久生效、且无法撤销。
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        auto_cooldown_minutes: cooldown,
        wecom_webhook,
        auto_uids: autoUpList,
      }),
    });
    if (r.ok) {
      clearAutoUidsDirty();
      const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
      if (btn) {
        const old = btn.dataset.origText || "保存设置";
        btn.textContent = "已保存";
        setTimeout(() => { btn.textContent = old; }, 1500);
      }
      // 保存后让自动化状态与勾选一致（取消监控的 UP 不该再显示「未下载 N」）
      if (typeof autoStatus === "object") autoStatus = {};
    }
  } catch (e) { /* 忽略 */ }
}
async function toggleAutoUp(uid) {
  const u = autoUpList.find(u => String(u.uid) === String(uid));
  if (u) {
    u.enabled = u.enabled === false ? true : false;
  }
  markAutoUidsDirty();
  renderAutoList();
}
async function removeAutoUp(uid) {
  const idx = autoUpList.findIndex(u => String(u.uid) === String(uid));
  if (idx < 0) return;
  const u = autoUpList[idx] || {};
  const label = u.name || ("UID:" + uid);
  // 二次确认（用站内弹窗，不走浏览器原生 confirm）：移出监控列表会同时丢掉
  // 这条的两项设置 ——「enabled」（是否参与自动下载）与「live_record」
  // （是否开播自动录），且没有撤销入口。逐条列出会失去什么，避免误以为
  // 只是从列表里"隐藏"一行。
  const lines = [];
  if (u.enabled !== false) lines.push("不再自动检查 / 下载他的新投稿与动态");
  if (u.live_record) lines.push("不再自动录制他的直播");
  const ok = await askConfirm({
    title: "移出监控列表",
    message: `确定把 ${label} 移出监控列表吗？`,
    lines,
    foot: "已下载的文件不受影响。",
    okText: "移出",
    danger: true,
  });
  if (!ok) return;
  autoUpList.splice(idx, 1);
  markAutoUidsDirty();
  renderAutoList();
}
async function enableAllAutoUp() {
  const allEnabled = autoUpList.every(u => u.enabled !== false);
  autoUpList.forEach(u => u.enabled = !allEnabled);
  markAutoUidsDirty();
  renderAutoList();
}
async function manualAutoCheck() {
  const btn = document.getElementById("autoCheckBtn");
  if (btn) { btn.textContent = "检查中..."; btn.disabled = true; }
  try {
    const resp = await fetch("/api/auto/check", { method: "POST" });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok || d.ok === false) {
      showToast(d.error || ("检查失败（HTTP " + resp.status + "）"));
      if (btn) { btn.textContent = "立即检查"; btn.disabled = false; }
      return;
    }
    if (btn) { btn.textContent = "已触发"; setTimeout(() => { if (btn) { btn.textContent = "立即检查"; btn.disabled = false; } }, 2000); }
  } catch (e) {
    showToast("检查失败：" + e.message);
    if (btn) { btn.textContent = "立即检查"; btn.disabled = false; }
  }
}

// 账号设置弹窗：B站 Cookie/扫码登录 与 面板登录账号密码 合并在同一弹窗内。
function openAccountModal() {
  const input = document.getElementById("cookieInput");
  if (input) input.value = cookie;
  clearPwdForm();
  document.getElementById("accountModal").classList.add("show");
}
// cookie 真正失效（expired）时提示用户设置 Cookie；带去重，避免每 5 分钟复检反复打扰。
// 仅处理 expired（登录态失效）；blocked/error 是风控或网络问题，重设 cookie 无效，不提示。
function autoOpenCookieOnProblem() {
  if (window.__cookieExpiredPrompted) return;
  window.__cookieExpiredPrompted = true;
  showToast("SESSDATA 已过期，请在「设置 → 账号设置」重新填写");
}
async function verifyCookieModal() {
  const val = document.getElementById("cookieInput").value.trim();
  if (!val) { await askNotice({ message: "请先填入 SESSDATA" }); return; }
  const btn = document.getElementById("cookieVerifyBtn");
  if (btn) { btn.textContent = "验证中..."; btn.disabled = true; }
  try {
    const resp = await fetch("/api/check_cookie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cookie: val }),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const d = await resp.json();
    if (d.login) {
      if (btn) { btn.textContent = "有效"; btn.style.background = "#3fb950"; btn.style.border = "none"; }
    } else if (d.reason === "expired") {
      if (btn) { btn.textContent = "已过期"; btn.style.background = "#f0883e"; btn.style.border = "none"; }
    } else {
      if (btn) { btn.textContent = "无效"; btn.style.background = "#f85149"; btn.style.border = "none"; }
    }
    setTimeout(() => { if (btn) { btn.textContent = "验证"; btn.style.background = ""; btn.style.border = ""; btn.disabled = false; } }, 3000);
  } catch (e) {
    if (btn) { btn.textContent = "验证"; btn.disabled = false; }
  }
}
function closeAccountModal() {
  const m = document.getElementById("accountModal");
  if (m) m.classList.remove("show");
}

/* ===== 备份 / 导入 =====
   导出：GET /api/backup/export?include_history=1 → 下载成 .json 文件
   导入：读本地文件 → POST /api/backup/import → 展示 applied/skipped */
async function exportBackup() {
  const statusEl = document.getElementById("backupStatus");
  const includeHistory = !!(document.getElementById("backupIncludeHistory") || {}).checked;
  if (statusEl) statusEl.textContent = "正在导出…";
  try {
    const q = includeHistory ? "?include_history=1" : "";
    const resp = await fetch("/api/backup/export" + q);
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      if (statusEl) statusEl.textContent = "导出失败：" + (e.error || ("HTTP " + resp.status));
      return;
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const ts = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    a.href = url;
    a.download = `bili-backup-${ts}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    if (statusEl) statusEl.textContent = "已导出：" + a.download;
  } catch (e) {
    if (statusEl) statusEl.textContent = "导出出错：" + (e.message || e);
  }
}

async function importBackup(input) {
  const statusEl = document.getElementById("backupStatus");
  const file = input && input.files && input.files[0];
  if (!file) return;
  try {
    const text = await file.text();
    let payload;
    try {
      payload = JSON.parse(text);
    } catch (e) {
      if (statusEl) statusEl.textContent = "文件不是合法 JSON";
      input.value = "";
      return;
    }
    if (!payload || payload.kind !== "bili-downloader-backup") {
      if (statusEl) statusEl.textContent = "不是本应用的备份文件";
      input.value = "";
      return;
    }
    const ok = await askConfirm({
      title: "导入备份",
      message: "确定导入这份备份吗？",
      lines: [
        "导出时间：" + (payload.exported_at || "未知"),
        "下载记录：" + (payload.history_count ? (payload.history_count + " 条") : "不含"),
        "设置项：" + Object.keys(payload.app_config || {}).length + " 项",
      ],
      foot: "设置会被覆盖为备份里的值；下载记录按 BV号/动态号去重追加，不会删除现有记录。",
      okText: "导入",
      danger: false,
    });
    if (!ok) { input.value = ""; return; }
    if (statusEl) statusEl.textContent = "正在导入…";
    const resp = await fetch("/api/backup/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ backup: payload }),
    });
    const d = await resp.json().catch(() => ({}));
    if (d.ok) {
      const parts = [];
      if (d.applied && d.applied.length) parts.push("已应用：" + d.applied.join("、"));
      if (d.skipped && d.skipped.length) parts.push("跳过：" + d.skipped.join("、"));
      if (statusEl) statusEl.textContent = parts.join("；") || "导入完成";
      await askNotice({ message: "导入完成，建议重启服务让全部设置生效。" });
    } else {
      if (statusEl) statusEl.textContent = "导入失败：" + (d.error || ("HTTP " + resp.status));
    }
  } catch (e) {
    if (statusEl) statusEl.textContent = "导入出错：" + (e.message || e);
  } finally {
    input.value = "";
  }
}

async function saveCookie() {
  cookie = document.getElementById("cookieInput").value.trim();
  const remember = document.getElementById("rememberCookie").checked;
  updateCookieStatus();

  // 命名模板由「命名方式」弹窗单独管理，这里只处理 SESSDATA
  const payload = {};
  if (remember) {
    if (cookie) {
      // 保存到localStorage（前端持久化）
      _lsSet("bilibili_sessdata", cookie);
      payload.sessdata = cookie;
    }
    // 勾选但不填 cookie：不动 SESSDATA
  } else {
    // 不记住会同时清掉服务端 SESSDATA（自动下载随之失效），需二次确认
    const hadServer = typeof serverHasCookie !== "undefined" && serverHasCookie;
    const hadLocal = !!_lsGet("bilibili_sessdata");
    if (hadServer || hadLocal) {
      const okClearCk = await askConfirm({
        title: "清除 SESSDATA",
        message: "取消勾选「记住 SESSDATA」会同时清除服务端保存的 B站 Cookie。",
        lines: ["自动下载将无法使用", "需要重新设置 Cookie 或扫码登录"],
        okText: "继续清除",
        danger: true,
      });
      if (!okClearCk) { closeAccountModal(); return; }
    }
    _lsDel("bilibili_sessdata");
    payload.sessdata = "";
  }
  // 同步「服务端是否已保存」标记（前端不再持有明文）
  if (payload.sessdata) serverHasCookie = true;
  else if (payload.sessdata === "") serverHasCookie = false;

  // 同时保存到服务器配置文件（跨设备持久化）
  fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }).catch(() => {});

  closeAccountModal();
  // 保存后立即验证 SESSDATA 是否有效
  await verifyCookie();
  // 同步加载导航栏用户信息（头像+用户名），无需整页刷新
  if (cookie) {
    loadSelfChip();
  } else {
    // 清除了 cookie：隐藏导航栏用户头像
    const chip = document.getElementById("selfChip");
    if (chip) chip.style.display = "none";
  }
}

function updateCookieStatus() {
  const statusEl = document.getElementById("cookieStatus");
  const txt = document.getElementById("cookieStatusText");
  if (cookie) {
    // 已有 cookie 但尚未验证：先显示蓝色"验证中"，等 verifyCookie 给结论
    if (statusEl.dataset.state === "empty" || !statusEl.dataset.state) {
      statusEl.dataset.state = "checking";
      txt.textContent = "Cookie已设置·验证中";
    }
  } else if (serverHasCookie) {
    // 服务端有 SESSDATA，但前端不持有明文（安全改造）
    if (statusEl.dataset.state === "empty" || !statusEl.dataset.state) {
      statusEl.dataset.state = "checking";
      txt.textContent = "Cookie已设置·验证中";
    }
  } else {
    statusEl.dataset.state = "empty";
    txt.textContent = "未设置Cookie";
  }
}

async function verifyCookie() {
  const statusEl = document.getElementById("cookieStatus");
  const txt = document.getElementById("cookieStatusText");
  statusEl.dataset.state = "checking";
  txt.textContent = "验证中...";
  try {
    const resp = await fetch("/api/check_cookie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // 不传 body cookie：后端统一使用「当前登录用户」配置中的 SESSDATA 校验，
      // 保证多用户下状态灯反映的是本账号的登录态，而非前端旧缓存。
      body: JSON.stringify({}),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const d = await resp.json();
    if (d.login) {
      statusEl.dataset.state = "ok";
      txt.textContent = "已登录";
      // cookie 重新有效后，重置"已因失效弹过窗"标记，允许下次过期再自动弹
      window.__cookieExpiredPrompted = false;
      window.__biliExpired = false;  // 解除前端 B站接口门禁
      // 服务端已保存 SESSDATA：前端不再同步明文（安全改造），后续请求留空由后端兜底
      if (!cookie && d.has_sessdata) {
        serverHasCookie = true;
      }
    } else if (d.reason === "empty") {
      statusEl.dataset.state = "empty";
      txt.textContent = "未设置Cookie";
    } else if (d.reason === "expired") {
      // 真正登录态失效（cookie 存在但 B站返回未登录）→ 拦截 B站接口 + 提示
      statusEl.dataset.state = "warn";
      txt.textContent = "SESSDATA 已过期，请重新设置";
      window.__biliExpired = true;
      autoOpenCookieOnProblem();
    } else if (d.reason === "blocked") {
      // 风控/网络受限，并非 cookie 过期 —— 放行 + 警告，绝不设 __biliExpired
      statusEl.dataset.state = "warn";
      txt.textContent = "验证受限（风控/网络），功能仍可用，稍后重试";
    } else {
      // reason === "error" 等请求异常：放行 + 警告，不误报过期、不拦接口
      statusEl.dataset.state = "checking";
      txt.textContent = "Cookie已设置（验证受限，功能仍可用）";
    }
  } catch (e) {
    // 网络异常时退回"已设置但未验证"的提示，不误报过期
    if (cookie) {
      statusEl.dataset.state = "checking";
      txt.textContent = "Cookie已设置（验证失败）";
    } else {
      statusEl.dataset.state = "empty";
      txt.textContent = "未设置Cookie";
    }
  }
}

// ==================== 扫码登录（二维码）====================

let qrTimer = null;       // 轮询定时器
let qrCountdownTimer = null; // 倒计时定时器
let qrKey = "";            // 当前票据 key
// 轮询间隔（秒）：未扫/已扫均 2 秒，避免过频触发风控
const QR_POLL_INTERVAL = 2000;

function openQrModal() {
  // 先关闭 Cookie 弹窗，避免两个弹窗叠加 / 关 Cookie 弹窗时连带隐藏扫码弹窗
  closeAccountModal();
  document.getElementById("qrModal").classList.add("show");
  refreshQr();
}

function closeQrModal() {
  document.getElementById("qrModal").classList.remove("show");
  stopQrPolling();
}

function stopQrPolling() {
  if (qrTimer) { clearInterval(qrTimer); qrTimer = null; }
  if (qrCountdownTimer) { clearInterval(qrCountdownTimer); qrCountdownTimer = null; }
}

// 生成新二维码：调后端 /api/qr/generate，拿到 base64 PNG + key，启动轮询
async function refreshQr() {
  stopQrPolling();
  const loading = document.getElementById("qrLoading");
  const img = document.getElementById("qrImg");
  const expiredTip = document.getElementById("qrExpiredTip");
  const statusEl = document.getElementById("qrStatus");
  const cdEl = document.getElementById("qrCountdown");
  loading.style.display = "block";
  img.style.display = "none";
  expiredTip.style.display = "none";
  statusEl.textContent = "正在生成二维码…";
  cdEl.textContent = "";
  try {
    const resp = await fetch("/api/qr/generate", { method: "POST" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const d = await resp.json();
    if (d.qr_unavailable) {
      statusEl.textContent = d.error || "二维码不可用";
      loading.style.display = "none";
      return;
    }
    if (!d.ok) {
      statusEl.textContent = d.error || "生成失败";
      loading.style.display = "none";
      return;
    }
    qrKey = d.qrcode_key;
    img.src = "data:image/png;base64," + d.image;
    img.style.display = "block";
    loading.style.display = "none";
    statusEl.textContent = "等待扫码…";
    startQrPolling();
    startQrCountdown(d.expires_in || 180);
  } catch (e) {
    loading.style.display = "none";
    statusEl.textContent = "生成失败: " + e.message;
  }
}

function startQrPolling() {
  stopQrPolling();
  qrTimer = setInterval(pollQr, QR_POLL_INTERVAL);
}

// 倒计时显示（从 /api/qr/status 取剩余秒数，保证与服务端一致）
async function startQrCountdown(initial) {
  let remain = initial;
  const cdEl = document.getElementById("qrCountdown");
  if (cdEl) cdEl.textContent = `二维码有效剩余 ${remain}s`;
  try {
    const r = await fetch("/api/qr/status");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const s = await r.json();
    if (typeof s.expires_in === "number" && s.expires_in > 0) remain = s.expires_in;
  } catch (e) { /* 取不到则用 initial */ }
  if (qrCountdownTimer) clearInterval(qrCountdownTimer);
  qrCountdownTimer = setInterval(() => {
    remain--;
    if (remain <= 0) {
      if (cdEl) cdEl.textContent = "二维码已失效";
      stopQrPolling();
      const expiredTip = document.getElementById("qrExpiredTip");
      const img = document.getElementById("qrImg");
      if (img) img.style.display = "none";
      if (expiredTip) expiredTip.style.display = "block";
      const statusEl = document.getElementById("qrStatus");
      if (statusEl) statusEl.textContent = "二维码已失效，请刷新";
      return;
    }
    if (cdEl) cdEl.textContent = `二维码有效剩余 ${remain}s`;
  }, 1000);
}

async function pollQr() {
  const statusEl = document.getElementById("qrStatus");
  try {
    const resp = await fetch("/api/qr/poll", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qrcode_key: qrKey }),
    });
    const d = await resp.json();
    if (!d.ok && d.error) {
      statusEl.textContent = d.error;
      stopQrPolling();
      return;
    }
    const status = d.status;
    if (status === "scanning") {
      statusEl.textContent = "等待扫码…";
    } else if (status === "confirming") {
      statusEl.textContent = "已扫码，请在手机上确认登录";
    } else if (status === "expired") {
      statusEl.textContent = "二维码已失效，请刷新";
      stopQrPolling();
      const expiredTip = document.getElementById("qrExpiredTip");
      const img = document.getElementById("qrImg");
      if (img) img.style.display = "none";
      if (expiredTip) expiredTip.style.display = "block";
    } else if (status === "success") {
      // 登录成功：后端已把 SESSDATA 写入数据库，**不再回传明文**。
      // 前端不保存 cookie，后续请求由后端兜底；这里只刷新状态与用户信息。
      stopQrPolling();
      cookie = "";
      serverHasCookie = d.has_sessdata !== false;
      _lsDel("bilibili_sessdata");
      // 先提示用户“登录成功”，延迟再关弹窗，避免成功提示一闪而过
      statusEl.textContent = "登录成功，正在刷新…";
      setTimeout(async () => {
        closeQrModal();
        updateCookieStatus();
        verifyCookie();
        await loadSelfChip();
        if (d.self && d.self.name) {
          const chip = document.getElementById("selfChip");
          if (chip) chip.style.display = "flex";
        }
      }, 1200);
    }
  } catch (e) {
    // 轮询失败（网络抖动）忽略，下一轮继续
  }
}

// ==================== 图片预览 ====================

function previewImage(url) {
  // 预览用的是原图 URL（不经 thumbUrl 的缩放后缀），所以协议升级要单独做一次：
  // 调用方传的是后端原样透传的 cover/images，B站 常给 http://，HTTPS 页面下
  // 会被 Mixed Content 拦成空白大图。
  const safe = normalizeImageUrl(url);
  document.getElementById("imgPreviewImg").src = safe || "";
  document.getElementById("imgPreview").classList.add("show");
}

// ==================== 工具函数 ====================

// 把文字里的 [表情名] 占位符替换成真正的表情图片（emoji_map 由后端从 rich_text_nodes 提取）
function renderTextWithEmoji(text, emojiMap) {
  let html = escapeHtml(text);
  if (!emojiMap || typeof emojiMap !== "object") return html;
  for (const [name, url] of Object.entries(emojiMap)) {
    if (!name || !url) continue;
    // 表情 icon_url 由后端原样透传，B站 可能给 http:// —— HTTPS 页面下会被
    // Mixed Content 拦成破图，这里与封面统一升到 https。
    const safeUrl = normalizeImageUrl(url);
    if (!safeUrl) continue;
    // 文字已被 escapeHtml，占位符里的特殊字符（如 &）也要转义后再匹配
    const escapedName = escapeHtml(name);
    const imgTag = `<img class="dy-emoji" src="${escapeAttr(safeUrl)}" alt="${escapeAttr(name)}" title="${escapeAttr(name)}" loading="lazy">`;
    html = html.split(escapedName).join(imgTag);
  }
  return html;
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str || "";
  // textContent→innerHTML 已转义 &<>；这里补转义引号，使其可安全用于属性位。
  // 先转 & 产生的 &amp; 里的 & 不受影响；只把字面引号转成实体，不会重复转义。
  return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function escapeAttr(str) {
  // 场景：`onclick="fn('${escapeAttr(val)}')"`——双引号属性里的单引号 JS 字符串。
  // 必须同时满足两层：JS 层（\ 和 ' 要转义）+ HTML 属性层（" 和 & 要转义）。
  // 以前漏了反斜杠：标题以 \ 结尾时会把结尾的 ' 吃掉，轻则语法错误点不动，重则可注入。
  const s = (str == null) ? "" : String(str);
  return s.replace(/&/g, "&amp;")     // 必须最先，否则会二次转义后面前面产生的实体
          .replace(/\\/g, "\\\\")
          .replace(/'/g, "\\'")
          .replace(/"/g, "&quot;")
          .replace(/\r?\n/g, " ");
}

// 安全地把值编码为「单引号 HTML 属性内的 JS 字符串字面量」：
// 先用 JSON.stringify 得到双引号包裹的 JS 字符串（自动转义 " \ 等），
// 再做一轮 HTML 属性转义（先 & 后引号，顺序不能反）。
// 关键点：JSON.stringify 不转义 & 和 "，而浏览器会「先解 HTML 实体、再交给 JS 引擎」，
// 所以只把 ' 换成 &#39; 是不够的——攻击者用标题 x&quot;});evil()// 就能闭合字符串并执行。
// 必须像 escapeAttr 那样把 & " ' < > 全部转成实体，让解码后仍是等价的字符串内容。
function jsAttr(s) {
  return JSON.stringify(s == null ? "" : s)
    .replace(/&/g, "&amp;")   // 必须最先
    .replace(/'/g, "&#39;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// 视频时长格式化：支持秒数（数字或纯数字字符串）或已格式化的 "MM:SS" / "H:MM:SS"
function formatDuration(dur) {
  if (dur == null || dur === "") return "";
  // 已是 MM:SS / H:MM:SS 形式，直接用
  if (typeof dur === "string" && /^\d{1,2}(:\d{2}){1,2}$/.test(dur.trim())) return dur.trim();
  const sec = parseInt(dur, 10);
  if (isNaN(sec) || sec <= 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const pad = (x) => String(x).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

// ==================== 我的：登录用户 / 稍后再看 / 收藏夹 ====================
let selfInfo = { login: false, uid: 0, name: "", face: "", level: 0 };
let selfActive = false;
let selfStab = "watchlater";
let wlItems = [];
let favFolders = [];
const selfLoaded = { watchlater: false, favorites: false };
let wlPage = 1;          // 稍后再看当前页
let favPage = 1;         // 收藏夹当前页
const SELF_PER_PAGE = 12; // 我的视图每页条数（与 UP 页视觉同步）
let favFolderId = "";     // 当前选中的收藏夹子 TAB（"" = 全部收藏夹汇总）

// 打开页面时填充 navbar 头像（若已登录）——用户名 + 头像
async function loadSelfChip() {
  try {
    const resp = await fetch(`/api/self`);
    const data = await resp.json();
    selfInfo = data;
    if (data.login) {
      const chip = document.getElementById("selfChip");
      const av = document.getElementById("selfChipAvatar");
      const fb = document.getElementById("selfChipFallback");
      const nameEl = document.getElementById("selfChipName");
      if (av) { av.onerror = selfChipAvatarError; av.src = data.face || ""; av.style.display = data.face ? "block" : "none"; }
      if (fb) {
        fb.textContent = (data.name || "?").charAt(0);
        fb.style.display = data.face ? "none" : "flex";
      }
      if (nameEl) nameEl.textContent = data.name || "";
      if (chip) chip.style.display = "flex";
    }
  } catch (e) { /* 忽略 */ }
}

// 头像加载失败时回退为用户名首字符
function selfChipAvatarError() {
  const av = document.getElementById("selfChipAvatar");
  const fb = document.getElementById("selfChipFallback");
  if (av) av.style.display = "none";
  if (fb) {
    fb.textContent = (selfInfo && selfInfo.name) ? selfInfo.name.charAt(0) : "?";
    fb.style.display = "flex";
  }
}

function openSelfView() {
  // 服务端有 SESSDATA（cookie 留空）也应允许进入，请求由后端兜底
  if (!cookie && !serverHasCookie) {
    askNotice({ message: "请先在右上角「设置 → 账号设置」中填入 SESSDATA 或扫码登录后再查看「我的」" });
    openAccountModal();
    return;
  }
  if (!selfInfo.login) {
    // cookie 可能刚设置，重新取一次
    loadSelfChip();
  }
  selfActive = true;
  const view = document.getElementById("selfView");
  if (view) view.style.display = "block";
  renderSelfHeader();
  switchSelfTab("watchlater");
}

function closeSelfView() {
  selfActive = false;
  const view = document.getElementById("selfView");
  if (view) view.style.display = "none";
}

function renderSelfHeader() {
  const av = document.getElementById("selfAvatar");
  const fb = document.getElementById("selfAvatarFallback");
  const nm = document.getElementById("selfName");
  const uid = document.getElementById("selfUid");
  if (selfInfo.face) {
    if (av) { av.src = selfInfo.face; av.style.display = "block"; }
    if (fb) fb.style.display = "none";
  } else {
    if (av) av.style.display = "none";
    if (fb) { fb.textContent = (selfInfo.name || "?").charAt(0); fb.style.display = "flex"; }
  }
  if (nm) nm.textContent = selfInfo.name || "未登录";
  if (uid) uid.textContent = selfInfo.uid ? ("UID: " + selfInfo.uid) : "";
}

function switchSelfTab(tab) {
  selfStab = tab;
  document.querySelectorAll("#selfTabs .self-tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.stab === tab);
  });
  const ft = document.getElementById("favFolderTabs");
  if (ft) ft.style.display = (tab === "favorites") ? "flex" : "none";
  if (tab === "watchlater") {
    if (!selfLoaded.watchlater) loadWatchLater();
    else renderWatchLater();
  } else if (tab === "favorites") {
    if (!selfLoaded.favorites) loadFavorites();
    else { renderFavFolderTabs(); renderFavorites(); }
  }
}

async function loadWatchLater() {
  const box = document.getElementById("selfContent");
  if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i i-spin"><use href="#ic-loading"/></svg></div><div>正在加载稍后再看…</div></div>`;
  try {
    const resp = await fetch(`/api/watchlater`);
    const data = await resp.json();
    if (data.error) {
      if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    wlItems = data.items || [];
    selfLoaded.watchlater = true;
    wlPage = 1;
    renderWatchLater();
  } catch (e) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

function renderWatchLater() {
  const box = document.getElementById("selfContent");
  const wlCount = document.getElementById("wlCount");
  if (wlCount) wlCount.textContent = wlItems.length;
  if (!wlItems.length) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>稍后再看列表为空</div></div>`;
    return;
  }
  const totalPages = Math.ceil(wlItems.length / SELF_PER_PAGE);
  if (wlPage > totalPages) wlPage = totalPages;
  if (wlPage < 1) wlPage = 1;
  const start = (wlPage - 1) * SELF_PER_PAGE;
  const pageItems = wlItems.slice(start, start + SELF_PER_PAGE);
  const grid = `<div class="self-grid">${pageItems.map(selfVideoCard).join("")}</div>`;
  const pagination = renderPagination(wlPage, totalPages, "loadWatchLaterPage");
  if (box) box.innerHTML = grid + pagination;
  // 分P按钮默认隐藏，这里异步探测本页哪些视频是多P再显示
  queueMicrotask(revealMultiP);
}

function loadWatchLaterPage(page) {
  wlPage = page;
  renderWatchLater();
  const sv = document.getElementById("selfView");
  if (sv) sv.scrollTop = 0;
}

async function loadFavorites() {
  const box = document.getElementById("selfContent");
  if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i i-spin"><use href="#ic-loading"/></svg></div><div>正在加载收藏夹…</div></div>`;
  try {
    const resp = await fetch(`/api/favorites`);
    const data = await resp.json();
    if (data.error) {
      if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    favFolders = data.folders || [];
    selfLoaded.favorites = true;
    favPage = 1;
    // 去掉「全部」汇总 TAB 后，默认选中第一个收藏夹
    favFolderId = favFolders.length ? String(favFolders[0].id) : "";
    renderFavFolderTabs();
    renderFavorites();
  } catch (e) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

function renderFavorites() {
  const box = document.getElementById("selfContent");
  const favCount = document.getElementById("favCount");
  // 按当前选中的收藏夹子 TAB 过滤（favFolderId 为空表示没有任何收藏夹）
  let all = [];
  let f = null;
  if (favFolderId) {
    f = favFolders.find((x) => String(x.id) === String(favFolderId));
    if (f) all = (f.items || []).slice();
  }
  const totalVideos = favFolders.reduce((s, f) => s + (f.items ? f.items.length : 0), 0);
  if (favCount) favCount.textContent = totalVideos;
  if (!favFolders.length) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>还没有创建收藏夹</div></div>`;
    return;
  }
  if (!all.length) {
    const msg = favFolderId ? "该收藏夹暂无内容" : "收藏夹暂无内容";
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>${msg}</div></div>`;
    return;
  }
  const totalPages = Math.ceil(all.length / SELF_PER_PAGE);
  if (favPage > totalPages) favPage = totalPages;
  if (favPage < 1) favPage = 1;
  const start = (favPage - 1) * SELF_PER_PAGE;
  const pageItems = all.slice(start, start + SELF_PER_PAGE);
  const grid = `<div class="self-grid">${pageItems.map(v => selfVideoCard(v, f ? f.title : "")).join("")}</div>`;
  const pagination = renderPagination(favPage, totalPages, "loadFavoritesPage");
  if (box) box.innerHTML = grid + pagination;
  queueMicrotask(revealMultiP);
}

// 渲染收藏夹子 TAB 栏（仅各收藏夹分类，不含「全部」汇总），点击切换对应收藏夹
function renderFavFolderTabs() {
  const bar = document.getElementById("favFolderTabs");
  if (!bar) return;
  let html = "";
  for (const f of favFolders) {
    const cnt = (f.items || []).length;
    const active = String(f.id) === String(favFolderId) ? "active" : "";
    html += `<div class="fav-sub-tab ${active}" onclick='switchFavFolder(${jsAttr(f.id)})' title="${escapeAttr(f.title)}">${escapeHtml(f.title)} <span>${cnt}</span></div>`;
  }
  bar.innerHTML = html;
}

function switchFavFolder(id) {
  favFolderId = id;
  favPage = 1;
  renderFavFolderTabs();
  renderFavorites();
}

function loadFavoritesPage(page) {
  favPage = page;
  renderFavorites();
  const sv = document.getElementById("selfView");
  if (sv) sv.scrollTop = 0;
}

// 渲染一个视频卡片（稍后再看 / 收藏夹 共用）
// favName：收藏夹名字（仅 favorites 来源用，用于二级子目录；watchlater 传空）
function selfVideoCard(v, favName = "") {
  const dur = formatDuration(v.duration);
  const durHtml = dur ? `<span class="sc-duration">${dur}</span>` : "";
  const cover = v.cover
    ? `<div class="sc-cover-wrap"><img class="sc-cover" src="${escapeAttr(thumbUrl(v.cover, 320))}" loading="lazy" onerror="this.style.display='none'">${durHtml}</div>`
    : "";
  const owner = v.owner_name ? `<div class="sc-owner">UP: ${escapeHtml(v.owner_name)}</div>` : "";
  const direct = v.bvid
    ? `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`
    : "";
  // 分P按钮：与视频卡/动态卡同一套机制 —— 先隐藏，等 revealMultiP() 探测到
  // 「这条视频确实是多P」后才显示。单P视频不该出现这个按钮。
  const pagesBtn = v.bvid
    ? `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`
    : "";
  const isDl = v.bvid && (v.downloaded || isDownloadedCheck("0", v.bvid));
  const dl = v.bvid
    ? `<button class="btn-download${isDl ? " downloaded" : ""}" ${isDl ? "disabled" : ""} onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, ${jsAttr(v.owner_name || "未知UP主")}, false, null, "", ${jsAttr(selfStab)}, ${jsAttr(favName)})'>${isDl ? "已下载" : "下载"}</button>`
    : "";
  return `<div class="self-card" data-bvid="${escapeAttr(v.bvid || '')}">
    ${cover}
    <div class="sc-body">
      <div class="sc-title">${escapeHtml(v.title)}</div>
      ${owner}
      <div class="dy-actions">${pagesBtn}${direct}${dl}</div>
    </div>
  </div>`;
}

// ==================== 登录门（非回环部署，单用户固定账号）====================
// 账号/密码在数据库 app_config 表（默认 admin/admin）。登录成功后把令牌存 localStorage，
// fetch 包装器在每次 /api/ 请求上注入 X-Access-Token。
async function boot() {
  document.getElementById("loginOverlay").classList.remove("show");
  try {
    const resp = await fetch("/api/me");
    const d = await resp.json();
    // 以「本次请求是否已通过鉴权」为准，而不是「服务端有没有开鉴权」。
    // 旧字段 needs_login 曾被误当作后者使用，导致登录后刷新仍被弹窗。
    if (d.authenticated === true || d.needs_login === false) {
      await syncDownloadPrefs();
      initApp();
      return;
    }
  } catch (e) {
    // /api/me 免鉴权，正常不会到这里；保守起见继续弹登录框
  }
  document.getElementById("loginOverlay").classList.add("show");
}

async function submitLogin() {
  const u = document.getElementById("authUser");
  const p = document.getElementById("authPass");
  const err = document.getElementById("authErr");
  const username = (u.value || "").trim();
  const password = p.value || "";
  if (!username || !password) { err.textContent = "请输入账号和密码"; return; }
  err.textContent = "";
  try {
    const resp = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username, password: password })
    });
    const d = await resp.json().catch(() => ({}));
    if (resp.ok && d.ok && d.token) {
      try { localStorage.setItem("bili_token_input", d.token); } catch (e) {}
      document.getElementById("loginOverlay").classList.remove("show");
      await syncDownloadPrefs();
      initApp();
      return;
    }
    err.textContent = d.error || "账号或密码错误";
  } catch (e) {
    err.textContent = "网络错误，请重试";
  }
}

// 登出：通知服务端（带 token），无论结果都清本地凭证并显示登录门。
async function logout() {
  try {
    await fetch("/api/logout", { method: "POST" });
  } catch (e) { /* 网络失败也要清本地凭证 */ }
  try { localStorage.removeItem("bili_token_input"); } catch (e) {}
  try { localStorage.removeItem("bilibili_sessdata"); } catch (e) {}
  cookie = "";
  serverHasCookie = false;
  const loginOverlay = document.getElementById("loginOverlay");
  if (loginOverlay) loginOverlay.classList.add("show");
}

// ==================== 修改密码 ====================
// 改密由后端校验原密码并写库，成功后返回新令牌（令牌按库内账号密码现算，
// 改完旧令牌立刻失效），这里换掉 localStorage 里的值即可继续使用。
// 打开账号设置时清空密码输入，避免上次残留（账号默认填当前登录名）。
function clearPwdForm() {
  const u = document.getElementById("pwdUser");
  const o = document.getElementById("pwdOld");
  const n = document.getElementById("pwdNew");
  const err = document.getElementById("pwdErr");
  if (u) u.value = (document.getElementById("authUser") || {}).value || "admin";
  for (const el of [o, n]) if (el) el.value = "";
  if (err) err.textContent = "";
}

let pwdSaving = false;
async function submitPwd() {
  if (pwdSaving) return;
  const u = (document.getElementById("pwdUser") || {}).value || "";
  const oldP = (document.getElementById("pwdOld") || {}).value || "";
  const newP = (document.getElementById("pwdNew") || {}).value || "";
  const err = document.getElementById("pwdErr");
  const btn = document.getElementById("pwdSubmitBtn");
  const setErr = (t) => { if (err) err.textContent = t; };
  if (!u.trim()) { setErr("账号不能为空"); return; }
  if (!oldP) { setErr("请输入原密码"); return; }
  // 新密码留空 = 只改账号、密码不动；但「填了却全是空格」是真的错误，
  // 后端会拒绝（空密码等于不设防），这里提前提示，省一次往返。
  if (newP && !newP.trim()) {
    setErr("新密码不能全为空格；只想改账号请把新密码留空");
    return;
  }
  if (newP.length > 256) { setErr("新密码过长（最多 256 个字符）"); return; }
  if (u.trim().length > 128) { setErr("账号过长（最多 128 个字符）"); return; }
  setErr("");
  pwdSaving = true;
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch("/api/change_password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: u.trim(), old_password: oldP, new_password: newP })
    });
    const d = await resp.json().catch(() => ({}));
    if (resp.ok && d.ok && d.token) {
      try { localStorage.setItem("bili_token_input", d.token); } catch (e) {}
      showToast("账号密码已保存，本次登录继续有效");
      clearPwdForm();
      return;
    }
    setErr(d.error || ("修改失败（HTTP " + resp.status + "）"));
  } catch (e) {
    setErr("网络错误，请重试");
  } finally {
    pwdSaving = false;
    if (btn) btn.disabled = false;
  }
}

// ==================== 启动初始化 ====================

// Esc 关闭可关闭的弹窗（登录门不可用 Esc 绕过）
document.addEventListener("keydown", function (e) {
  if (e.key !== "Escape" && e.key !== "Esc") return;
  // 焦点在「下载记录」搜索框且有内容时，Esc 先清空关键词而不是直接关面板，
  // 避免用户想清空搜索却误关整个面板；再按一次才关闭。
  const ae = document.activeElement;
  if (ae && ae.id === "historySearchInput" && ae.value) {
    e.preventDefault();
    clearHistorySearch();
    return;
  }
  const closers = [
    ["accountModal", closeAccountModal], ["dlModal", closeDlModal],
    ["syncModal", closeSyncModal], ["autoModal", closeAutoModal],
    ["qrModal", closeQrModal], ["pagesModal", closePagesModal],
    ["dlAllModal", closeDlAllModal], ["liveModal", closeLiveModal],
    ["confirmModal", () => resolveConfirm(false)],
    ["historyView", closeHistoryView]
  ];
  // 判断弹层是否打开：多数弹层用 .show 类，但 #historyView 是用内联
  // style.display 控制的（.hidden 只是初始态），只认 .show 会导致 Esc 对它失效。
  const isOpen = (el) => {
    if (!el) return false;
    if (el.classList.contains("show")) return true;
    // display 为空串（没设过内联样式）也算关闭
    const d = el.style.display;
    return !!d && d !== "none";
  };
  for (const [id, fn] of closers) {
    if (isOpen(document.getElementById(id))) { fn(); break; }
  }
});

// 弹窗开合时同步 body 状态（锁背景滚动 / 提示条挪顶部，样式见 index.html）。
// 用 MutationObserver 而不是在每个 open/close 里手动改，以后新增弹窗就不会漏。
// 注意 #historyView 是用内联 style.display 控制的，不是 .show，所以要连 style 一起观察。
(function watchModalState() {
  const sync = () => {
    const modalOpen = !!document.querySelector('.modal-overlay.show');
    const hv = document.getElementById('historyView');
    const historyOpen = !!hv && getComputedStyle(hv).display !== 'none';
    document.body.classList.toggle('modal-open', modalOpen || historyOpen);
    // 未登录时登录框盖住整页，底栏和右上角设置按钮会从框边上露出来，很难看，直接藏掉。
    document.body.classList.toggle('logged-out', !!document.querySelector('#loginOverlay.show'));
  };
  const obs = new MutationObserver(sync);
  document.querySelectorAll('.modal-overlay').forEach((el) => {
    obs.observe(el, { attributes: true, attributeFilter: ['class'] });
  });
  const hv = document.getElementById('historyView');
  if (hv) obs.observe(hv, { attributes: true, attributeFilter: ['class', 'style'] });
  sync();
})();

/* ===== 手机系统返回键 / 浏览器后退：关弹窗而不是退出网页 =====
   原先没有接管 history，手机上按返回手势会直接离开整个页面（看起来像"退不回去"）。
   做法：有弹层打开时往 history 压一条守卫状态；用户按返回触发 popstate 时，
   关掉最顶层弹层并留在原页面。用户主动点关闭按钮时，把守卫状态回收掉，
   避免下次返回"空转"一次。

   用「守卫层数」而不是布尔值：嵌套弹层（如确认框盖在设置弹窗上）需要多层守卫，
   每关一层消费一条。back() 触发的 popstate 用 _selfPopping 标记区分，
   避免与"用户主动关闭 → 回收守卫"互相触发成死循环。 */
(function handleBackButton() {
  // 与 ESC 处理共用同一份关闭器与开合判断，避免两处逻辑漂移
  const closers = () => ([
    ["accountModal", closeAccountModal], ["dlModal", closeDlModal],
    ["syncModal", closeSyncModal], ["autoModal", closeAutoModal],
    ["qrModal", closeQrModal], ["pagesModal", closePagesModal],
    ["dlAllModal", closeDlAllModal], ["liveModal", closeLiveModal],
    ["confirmModal", () => resolveConfirm(false)],
    ["historyView", closeHistoryView],
    // 「我的」页面（稍后再看 / 收藏夹）也是全屏层，返回键同样要先关它回主页
    ["selfView", closeSelfView]
  ]);
  const isOpen = (el) => {
    if (!el) return false;
    if (el.classList.contains("show")) return true;
    const d = el.style.display;
    return !!d && d !== "none";
  };
  // 记录每个弹层"变成打开"的时刻，用于判断谁在最上层（后开的先关）。
  // 只靠 closers 的固定顺序会错：selfView 排在 historyView 后面，
  // 用户在「我的」里打开下载记录后按返回，会先关掉「我的」而不是下载记录。
  const openedAt = new Map();
  const openList = () => {
    const now = Date.now();
    const opened = [];
    for (const [id, fn] of closers()) {
      const el = document.getElementById(id);
      const open = isOpen(el);
      if (open) {
        if (!openedAt.has(id)) openedAt.set(id, now);   // 首次观测到打开，记时刻
        opened.push([id, fn, openedAt.get(id)]);
      } else if (openedAt.has(id)) {
        openedAt.delete(id);                            // 已关闭，清记录
      }
    }
    // 按打开时刻升序：越晚打开越靠后 → 返回时取最后一个 = 最上层
    opened.sort((a, b) => a[2] - b[2]);
    return opened;
  };

  let guardDepth = 0;      // 已压入的守卫层数
  let selfPopping = false; // true = 本次 popstate 由我们主动 back() 触发

  // 弹层数量变化时，补齐/回收守卫层
  const syncGuard = () => {
    const want = openList().length;
    if (want > guardDepth) {
      // 新开弹层：补压守卫
      for (let k = guardDepth; k < want; k++) {
        try { history.pushState({ __modalGuard: 1 }, ""); } catch (e) {}
        guardDepth++;
      }
    } else if (want < guardDepth) {
      // 弹层被主动关闭：回收多余的守卫（标记为自身触发，popstate 里不再处理）
      const drop = guardDepth - want;
      guardDepth = want;
      selfPopping = true;
      try { history.go(-drop); } catch (e) { selfPopping = false; }
    }
  };

  window.addEventListener("popstate", () => {
    if (selfPopping) {
      // 这是我们自己 back()/go() 造成的，守卫已同步，忽略
      selfPopping = false;
      return;
    }
    const opened = openList();
    if (!opened.length) return;   // 无弹层：正常后退，不干预
    // 有关闭中的弹层：关掉最顶层，并消费一层守卫
    const [, fn] = opened[opened.length - 1];
    guardDepth = Math.max(0, guardDepth - 1);
    try { fn(); } catch (err) {}
    // 若还有其它弹层，补回守卫，保证下一次返回继续关下一个
    if (openList().length > guardDepth) {
      try { history.pushState({ __modalGuard: 1 }, ""); } catch (err) {}
      guardDepth++;
    }
  });

  // 监听弹层开合，自动维护守卫
  const obs = new MutationObserver(syncGuard);
  document.querySelectorAll('.modal-overlay').forEach((el) => {
    obs.observe(el, { attributes: true, attributeFilter: ['class'] });
  });
  ['historyView', 'selfView'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) obs.observe(el, { attributes: true, attributeFilter: ['class', 'style'] });
  });
  syncGuard();
})();

boot();
