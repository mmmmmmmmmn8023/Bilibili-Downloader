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
