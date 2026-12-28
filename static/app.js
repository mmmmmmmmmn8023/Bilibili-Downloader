/**
 * app.js - 前端交互逻辑
 * =====================
 * 负责：搜索UP主、展示视频/动态列表、触发下载、轮询进度
 */

// 全局状态
let currentData = null;   // 当前搜索结果
let currentTab = "dynamics"; // 当前选中的标签（视频标签已移除，默认「全部」）
window.__imgAuthEnabled = false;
window.__imgProxyKey = "";
let serverHasCookie = false; // 服务端是否已保存 B站登录态（仅扫码登录写入，前端不持有明文）
let downloadTasks = {};    // 下载任务进度
let dlRenderedIds = [];    // 上一轮渲染的任务 id 顺序（增量渲染用，避免整表重绘）
let dlTaskVersions = {};   // {task_id: _v} 本地已知版本表，供 /api/status 增量拉取
let prevActiveCount = 0;   // 上一轮"进行中"任务数（用于完成提示判定）
let pollTimer = null;      // 轮询定时器
let _bldAuthLost = false;  // 面板登录失效后停止后台轮询，重新登录由 initApp 重置
let downloadedItems = new Set();  // 已下载记录：{data-dyid}|{bvid} 键集合
let autoUpList = [];              // 监控UP主列表 [{uid, name, enabled}]（自动化下载弹窗共用）
const dlInflightKeys = new Set(); // 提交下载请求中的目标，防双击/请求中断后重复提交
const dlSubmitFailedKeys = new Set(); // 静默提交失败的目标键（批量下载据此保留勾选）
const doneTasksNoMappingHandled = new Set(); // 已处理过的「无本地映射」终态任务（重载前提交的任务）

function stopBackgroundPolls() {
  try { if (typeof stopPolling === "function") stopPolling(); } catch (e) {}
  try { if (typeof stopAutoLogPolling === "function") stopAutoLogPolling(); } catch (e) {}
  try { if (typeof stopLivePoll === "function") stopLivePoll(); } catch (e) {}
  try { if (typeof stopSyncLogPolling === "function") stopSyncLogPolling(); } catch (e) {}
  if (window.__cookieWatchTimer) {
    try { clearInterval(window.__cookieWatchTimer); } catch (e) {}
    window.__cookieWatchTimer = null;
  }
}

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
// 后端只判「是否已扫码登录」，未登录直接 412；前端这里补上「已登录但确认失效」的拦截。
// 关键约束（用户确认）：只有 verifyCookie() 明确得到 reason=expired 才设 __biliExpired=true；
// 风控 blocked / 网络 error 一律放行+警告，绝不误判成登录失效。
// /api/up_card 是免登录的头像兜底接口，故意不放进拦截名单。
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
  try { showToast(msg || "请先扫码登录 B站", "warn"); } catch (e) {}
  try { openAccountModal(); } catch (e) {}
}
const _nativeFetch = window.fetch.bind(window);

// localStorage 安全封装：Safari 隐私模式 / 禁用 Cookie / 配额满时，访问
// localStorage 会直接抛异常（SecurityError / QuotaExceededError）。
// 此前有 7 处裸调用，任意一处抛出都会让初始化/交互静默中断（表现为页面卡在登录门或白屏）。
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
  let opts = options;
  let sentToken = "";
  if (path.indexOf("/api/") === 0) {
    const tok = _apiToken();
    sentToken = tok;
    if (tok) {
      opts = opts || {};
      const h = new Headers(opts.headers || {});
      if (!h.has("X-Access-Token")) h.set("X-Access-Token", tok);
      opts = Object.assign({}, opts, { headers: h });
    }
  }
  const gated = _isBiliGateUrl(url);
  if (gated && window.__biliExpired === true) {
    _biliGatePrompt("B站登录已失效，请重新扫码登录");
    return new Response(JSON.stringify({
      error: "B站登录已失效，请重新扫码登录",
      code: -101,
      need_bili_login: true,
    }), { status: 412, headers: { "Content-Type": "application/json" } });
  }
  const method = String((opts && opts.method) || "GET").toUpperCase();
  const isApiGet = path.indexOf("/api/") === 0 && (method === "GET" || method === "HEAD");
  // 后端重启/部署期间 nginx 会返回 502/503/504（HTML 错误页）或连接被拒。GET 请求短暂重试，
  // 避免正在翻页/「下载全部」时直接中断；POST 不自动重试以免重复提交。
  const retryDelays = isApiGet ? [600, 1200, 1800, 2400, 3000] : [];
  let resp = null;
  for (let attempt = 0; attempt <= retryDelays.length; attempt++) {
    try {
      const r = await _nativeFetch(url, opts);
      if (isApiGet && (r.status === 502 || r.status === 503 || r.status === 504) && attempt < retryDelays.length) {
        try { if (r.body && r.body.cancel) r.body.cancel(); } catch (e) {}
        await new Promise((res) => setTimeout(res, retryDelays[attempt]));
        continue;
      }
      resp = r;
      break;
    } catch (e) {
      if (isApiGet && attempt < retryDelays.length) {
        await new Promise((res) => setTimeout(res, retryDelays[attempt]));
        continue;
      }
      if (isApiGet) {
        return new Response(JSON.stringify({
          error: "服务暂时不可用（无法连接后端），可能正在重启，请稍后重试",
          __http_html: true, __status: 0,
        }), { status: 503, headers: { "Content-Type": "application/json; charset=utf-8" } });
      }
      throw e;
    }
  }
  if (!resp) {
    return new Response(JSON.stringify({
      error: "服务暂时不可用，可能正在重启，请稍后重试",
      __http_html: true, __status: 503,
    }), { status: 503, headers: { "Content-Type": "application/json; charset=utf-8" } });
  }
  // token 失效/未登录：清 token 并弹登录门，避免把 401 响应当正常数据处理。
  // /api/login 自身的 401 是「账号或密码错误」，由 submitLogin 显示错误，不弹登录门。
  if (resp.status === 401 && path.indexOf("/api/login") === -1
      && path.indexOf("/api/change_password") === -1) {
    const curToken = _apiToken();
    // 若请求发出时用的旧 token，期间已经改密/重新登录换了新 token，不要把新 token 清掉。
    if (!curToken || curToken === sentToken) {
      try { localStorage.removeItem("bili_token_input"); } catch (e) {}
      _bldAuthLost = true;
      try { stopBackgroundPolls(); } catch (e) {}
      try { document.getElementById("loginOverlay").classList.add("show"); } catch (e) {}
      return new Response(JSON.stringify({ error: "登录已失效，请重新登录" }), {
        status: 401, headers: { "Content-Type": "application/json" }
      });
    }
  }
  if (gated && resp.status === 412) {
    try {
      const d = await resp.clone().json();
      if (d && d.need_bili_login) _biliGatePrompt();
    } catch (e) {}
  }
  // API 返回非 JSON 的错误页（nginx 502/504 HTML 等）：转成 JSON 错误，
  // 避免调用方 resp.json() 抛 "Unexpected token '<' ... is not valid JSON"。
  if (!resp.ok && path.indexOf("/api/") === 0 && path !== "/api/logs/download") {
    const ct = (resp.headers.get("content-type") || "").toLowerCase();
    if (!ct.includes("json")) {
      let msg;
      if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
        msg = "服务暂时不可用（HTTP " + resp.status + "），可能正在重启，请稍后重试";
      } else if (resp.status === 413) {
        msg = "请求内容过大（HTTP 413）";
      } else {
        msg = "服务返回异常（HTTP " + resp.status + "），请稍后重试";
      }
      return new Response(JSON.stringify({ error: msg, __http_html: true, __status: resp.status }), {
        status: resp.status, headers: { "Content-Type": "application/json; charset=utf-8" }
      });
    }
  }
  return resp;
};

// ==================== 初始化（页面加载时读取服务端登录态）====================

async function initApp() {
  _bldAuthLost = false;
  // 先同步服务端下载偏好（唯一权威），确保 _dlTypes 读到的是服务端值
  await syncDownloadPrefs();
  // 同步自动下载监控列表：用户卡片的「监控」按钮需要与服务端一致，不能等打开弹窗才加载
  if (typeof refreshAutoUids === "function") await refreshAutoUids();
  // 1. 查服务端是否已保存 B站登录态（仅扫码登录写入；前端不持有明文）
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
  // 3. 加载「已下载」索引（只取 id 两列，不再整份拉历史）
  await refreshDownloadedIndex();
  // 4. 验证 B站登录态是否有效（让用户一打开就知道状态）
  verifyCookie();
  // 5. 填充 navbar 上的登录用户头像（『我的』入口）
  loadSelfChip();
  // 6. 加载常用UP主列表（localStorage 持久化）
  loadFavUps();
  // 7. 每 5 分钟自动复检一次，登录过期时能实时反映到状态灯
  renderDownloadPanel(); // 初始化下载面板（空闲态统计）
  renderDownloadTypeCheckboxes(); // 预渲染下载类型复选框（与 TAB 栏同步，默认全选；打开设置时再用服务端配置覆盖）
  if (!window.__cookieWatchTimer) {
    window.__cookieWatchTimer = setInterval(function () {
      if (!document.hidden) verifyCookie();
    }, 5 * 60 * 1000);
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
  // 10. 首次打开且尚未扫码登录 → 直接弹出扫码登录弹窗
  if (!serverHasCookie) openQrModal();
}

// 其余模块按职责拆分，由 index.html 依次加载：
// app-search.js / app-download.js / app-history.js / app-settings.js / app-common.js
// app-live.js / app-auto.js / app-account.js / app-self.js / app-init.js
