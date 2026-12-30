// ==================== 扫码登录（二维码）====================

let qrTimer = null;       // 轮询定时器
let qrCountdownTimer = null; // 倒计时定时器
let qrKey = "";            // 当前票据 key
let qrGenSeq = 0;          // 二维码刷新代次：旧 generate/status/poll 响应不能影响新码
// 轮询间隔（秒）：未扫/已扫均 2 秒，避免过频触发风控
const QR_POLL_INTERVAL = 2000;

function openQrModal() {
  // 先关闭账号设置弹窗，避免两个弹窗叠加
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
  const genSeq = ++qrGenSeq;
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
    if (genSeq !== qrGenSeq || !document.getElementById("qrModal").classList.contains("show")) return;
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
    startQrCountdown(d.expires_in || 180, genSeq);
  } catch (e) {
    if (genSeq !== qrGenSeq) return;
    loading.style.display = "none";
    statusEl.textContent = "生成失败: " + e.message;
  }
}

function startQrPolling() {
  stopQrPolling();
  qrTimer = setInterval(pollQr, QR_POLL_INTERVAL);
}

// 倒计时显示（从 /api/qr/status 取剩余秒数，保证与服务端一致）
async function startQrCountdown(initial, genSeq) {
  let remain = initial;
  const cdEl = document.getElementById("qrCountdown");
  if (cdEl) cdEl.textContent = `二维码有效剩余 ${remain}s`;
  try {
    const r = await fetch("/api/qr/status");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const s = await r.json();
    if (genSeq !== qrGenSeq || !document.getElementById("qrModal").classList.contains("show")) return;
    if (typeof s.expires_in === "number" && s.expires_in > 0) remain = s.expires_in;
  } catch (e) { /* 取不到则用 initial */ }
  if (genSeq !== qrGenSeq || !document.getElementById("qrModal").classList.contains("show")) return;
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
  const genSeq = qrGenSeq;
  const key = qrKey;
  try {
    const resp = await fetch("/api/qr/poll", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qrcode_key: key }),
    });
    const d = await resp.json();
    // 刷新二维码/关闭弹窗后，旧 poll 响应不能停掉新轮询或改写状态。
    if (genSeq !== qrGenSeq || key !== qrKey || !document.getElementById("qrModal").classList.contains("show")) return;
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
      // 登录成功：后端已把登录态（SESSDATA + bili_jct）写入数据库，前端不持有明文。
      stopQrPolling();
      serverHasCookie = d.has_sessdata !== false;
      // 先提示用户“登录成功”，延迟再关弹窗，避免成功提示一闪而过
      statusEl.textContent = "登录成功，正在刷新…";
      setTimeout(async () => {
        closeQrModal();
        updateCookieStatus();
        await verifyCookie();
        // 换账号登录成功后清掉「我的」里上一个账号的稍后再看/收藏夹缓存
        if (typeof invalidateSelfData === "function") invalidateSelfData();
        await loadSelfChip();
        if (typeof selfActive !== "undefined" && selfActive) renderSelfHeader();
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
    const _emojiSrc = (typeof thumbUrl === "function" ? thumbUrl(safeUrl, 64) : "") || safeUrl;
    const imgTag = `<img class="dy-emoji" src="${escapeAttr(_emojiSrc)}" alt="${escapeAttr(name)}" title="${escapeAttr(name)}" loading="lazy">`;
    html = html.split(escapedName).join(imgTag);
  }
  return html;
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
