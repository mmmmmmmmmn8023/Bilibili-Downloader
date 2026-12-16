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
