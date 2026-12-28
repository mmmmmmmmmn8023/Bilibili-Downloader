// ==================== 通用确认弹窗 ====================
// 替代浏览器原生 confirm()：样式随主题、不阻塞渲染、移动端表现一致。
// 用法：if (!(await askConfirm({...}))) return;
let _confirmResolver = null;
let _confirmReturnFocus = null;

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
  if (!modal.classList.contains("show")) _confirmReturnFocus = document.activeElement;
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
  const back = _confirmReturnFocus;
  _confirmReturnFocus = null;
  const r = _confirmResolver;
  _confirmResolver = null;
  if (back && back.isConnected && typeof back.focus === "function") {
    try { back.focus(); } catch (e) {}
  }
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
  if (!modal.classList.contains("show")) _confirmReturnFocus = document.activeElement;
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
  }
  if (cancelBtn) cancelBtn.style.display = "none";   // 提示模式：隐藏取消
  modal.classList.add("show");
  // 必须在弹窗显示后再聚焦；隐藏元素无法获得焦点
  if (okBtn) { try { okBtn.focus(); } catch (e) {} }
  return new Promise((resolve) => {
    // 包一层，关闭后恢复「取消」按钮，避免影响后续 askConfirm
    _confirmResolver = (v) => {
      if (cancelBtn) cancelBtn.style.display = "";
      resolve(v);
    };
  });
}
