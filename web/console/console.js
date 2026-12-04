"use strict";
const el = id => document.getElementById(id);
const MODES = {live: "直播中", safe_stop: "已暂停", emergency_stop: "紧急停止"};
const REASONS = {
  takeover: "真人接管", focus_lost: "游戏失焦", emergency_stop: "紧急停止",
  input_stop: "停止输入", lease_expired: "许可过期", lease_revoked: "手动收回",
  operator_disarm: "手动收回", hook_lost: "底层钩子断开", injection_blocked: "输入被拦截",
  max_steps_exceeded: "步数用尽", vlm_error: "视觉模型异常", proposal_error: "动作解析异常",
  no_visual_change: "画面连续无变化", no_new_frame: "未采集到新画面",
  dead_point_loop: "反复点击无效区域", no_visual_progress: "画面未推进", state_loop: "界面来回循环",
  action_loop: "重复执行相同动作循环", wait_limit: "等待超时未见状态变化",
  rejected: "输入被实时核拒绝", cancelled: "已手动取消", goal_timeout: "目标超时",
  safe_stop: "请先点击「开始直播」", busy: "当前已有任务运行，请先点「停止任务」",
  rate_limited: "操作过于频繁，请稍后再试", no_pending_decision: "当前没有待处理的决策点",
  unresolved_unknown_intents: "存在未结案的中断意图，请先人工结案",
  realtime_core_fault_restart_required: "实时核输入已故障锁死，请重启实时核",
  store_unavailable: "本地意图日志不可用",
  primary_model_in_use: "请先为使用此主模型的槽位选择其他模型",
  primary_voice_in_use: "请先更换或取消主音色",
  invalid_tts_config: "语音配置无效，请检查字段与凭据名",
  tts_unavailable: "语音管理器未连接",
  unknown_voice: "找不到指定音色",
  unknown_provider: "找不到指定供应商",
  cred_store_error: "无法更新凭据管理器",
  invalid_llm_config: "模型配置无效，请检查字段与凭据名",
  memory_unavailable: "公开记忆服务未连接",
  llm_unavailable: "模型管理器未连接",
  reset_requires_not_live: "请先暂停直播后再清空历史记录",
};

let csrf = "";
let sessionEnded = false;
let renderedUnknownKey = "";
let lastStatus = null;
let pollTimer = 0;
const busyButtons = new Set();
const statusListeners = new Set();
const sessionListeners = new Set();
const tabListeners = new Set();

const tReason = code => {
  if (!code) return "";
  const head = String(code).split(":", 1)[0];
  return REASONS[code] || REASONS[head] || String(code);
};

function setFeedback(text, tone = "info") {
  const node = el("feedback");
  node.textContent = text;
  node.dataset.tone = tone;
}

function setPill(id, text, state) {
  const node = el(id);
  node.textContent = text;
  node.dataset.state = state;
}

function renderPreflight(report) {
  const failures = report.items.filter(item => !item.ok);
  const warnings = report.warnings || [];
  const hasGame = report.items.some(item => item.scope === "game");
  for (const [scope, label] of [["live", "直播"], ["game", "代打"]]) {
    const ok = report[scope + "_ok"];
    const enabled = scope === "live" || hasGame;
    const degraded = warnings.some(item => item.scope === scope);
    const result = !enabled ? "未配置" : !ok ? "未通过" : degraded ? "通过（备用）" : "通过";
    setPill("preflight-" + scope, label + " · " + result,
      !enabled ? "off" : !ok ? "err" : degraded ? "warn" : "ok");
  }
  const message = item => {
    const li = document.createElement("li");
    li.textContent = (item.scope === "live" ? "直播" : "代打") + " · " + item.detail;
    return li;
  };
  el("preflight-failures").replaceChildren(...failures.map(message));
  el("preflight-warnings").replaceChildren(...warnings.map(message));
  el("unmute-stage").hidden = !failures.some(item => item.code === "obs_stage_muted");
}

let preflightRequest = 0;
let lastReadinessSignature = null;
async function refreshPreflight() {
  const seq = ++preflightRequest;
  const report = await api("preflight");
  if (seq === preflightRequest && !sessionEnded) renderPreflight(report);
}

function setDisabled(id, disabled) {
  const node = el(id);
  if (node) node.disabled = sessionEnded || busyButtons.has(id) || disabled;
}

async function api(path, data, timeoutMs = 8000) {
  const ctrl = new AbortController();
  const timer = window.setTimeout(() => ctrl.abort(), timeoutMs);
  const headers = {};
  const options = {credentials: "same-origin", cache: "no-store", headers, signal: ctrl.signal};
  if (data !== undefined) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    if (csrf) headers["X-Bellis-Csrf"] = csrf;
    options.body = JSON.stringify(data);
  }
  try {
    const response = await fetch("/api/" + path, options);
    if (response.status === 401) endSession();
    if (!response.ok) {
      let detail = "";
      try {
        const errBody = await response.json();
        if (response.status === 409 && errBody.reason === "preflight_failed") {
          const report = errBody.preflight;
          renderPreflight(report);
          const reasons = report.items.filter(item => !item.ok && (path === "game/arm"
            ? item.scope === "game" || item.name === "unknown_intents" : item.scope === "live"));
          detail = "（" + reasons.map(item => item.detail).join("；") + "）";
          void refreshPreflight().catch(() => {}); // Keep the rejection report if refresh fails.
        } else if (errBody.reason) detail = "（" + tReason(errBody.reason) + "）";
      } catch (_) {}
      if (!detail && response.status === 409) detail = "（当前状态不允许此操作）";
      if (!detail && response.status === 503) detail = "（目标进程尚未连接）";
      throw new Error("请求失败 HTTP " + response.status + detail);
    }
    csrf = response.headers.get("X-Bellis-Csrf") || csrf;
    const result = await response.json();
    if (path.startsWith("control/") || path === "intents/resolve" || path === "obs/unmute-stage") {
      void refreshPreflight().catch(error => setFeedback("预检刷新失败：" + error.message, "warn"));
    }
    return result;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("请求超时（" + Math.round(timeoutMs / 1000) + "s），请检查服务状态");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

function endSession() {
  if (pollTimer) window.clearTimeout(pollTimer);
  pollTimer = 0;
  csrf = "";
  sessionEnded = true;
  document.querySelectorAll("button, input, textarea, select").forEach(node => { node.disabled = true; });
  sessionListeners.forEach(listener => listener());
  el("mode").textContent = "会话已失效，请使用终端新链接登录";
  setFeedback(el("mode").textContent, "warn");
  el("lamp").dataset.mode = "";
}

function renderUnknownIntents(items) {
  const box = el("unknown-intents-box"), list = el("unknown-intents-list");
  if (!items || !items.length) {
    box.hidden = true; renderedUnknownKey = ""; list.replaceChildren(); return;
  }
  box.hidden = false;
  const sig = items.map(item => item.id + ":" + item.updated_at_ms).join(",");
  if (sig === renderedUnknownKey) return;
  renderedUnknownKey = sig;
  list.replaceChildren(...items.map(item => {
    const li = node("li", undefined, "intent-item"), head = node("div", undefined, "intent-head");
    const stamp = item.updated_at_ms ? new Date(item.updated_at_ms).toLocaleTimeString() : "";
    head.append(
      node("strong", "#" + item.id + " " + item.intent_type + " → " + item.target),
      node("span", [item.source, item.error, stamp].filter(Boolean).join(" · "), "muted"),
    );
    const actions = node("div", undefined, "controls");
    for (const [outcome, label, cls] of [["succeeded", "确认已生效（结案）", "primary"], ["failed", "确认未生效（标记失败）", ""]]) {
      const btn = button(label, () => runAction(btn, () => api("intents/resolve", {intent_id: item.id, outcome}), "意图 #" + item.id + " 已结案"));
      if (cls) btn.className = cls;
      btn.disabled = sessionEnded;
      actions.append(btn);
    }
    li.append(head, actions);
    return li;
  }));
}

let memoryRequest = 0;
async function refreshMemories() {
  const request = ++memoryRequest;
  const {memories} = await api("memories");
  if (sessionEnded || request !== memoryRequest) return;
  const list = el("memory-list");
  list.replaceChildren(...memories.map(item => {
    const row = node("li");
    const label = [item.viewer_name, item.content].filter(Boolean).join(" · ");
    const remove = button("删除", async () => {
      remove.disabled = true;
      try {
        await api("memories/delete", {id: item.id});
        row.remove();
        await refreshMemories();
      } catch (error) { setFeedback(error.message, "err"); }
      finally { remove.disabled = sessionEnded; }
    });
    remove.setAttribute("aria-label", "删除记忆 · " + label);
    row.append(node("span", label), remove);
    return row;
  }));
  if (!memories.length) list.append(node("li", "暂无公开记忆", "muted"));
}

function loadMemories() {
  if (!sessionEnded) refreshMemories().catch(error => setFeedback(error.message, "err"));
}
el("refresh-memories").addEventListener("click", loadMemories);
el("btn-reset-history").addEventListener("click", () => {
  const clearKnowledge = Boolean(el("reset-include-knowledge")?.checked);
  const msg = clearKnowledge
    ? "确定清空全部公开记忆与游戏长期经验吗？（审计日志和租约记录保留）"
    : "确定清空全部公开记忆吗？（游戏长期经验与审计日志保留）";
  if (!window.confirm(msg)) return;
  runAction(el("btn-reset-history"), async () => {
    const res = await api("control/reset-history", {clear_knowledge: clearKnowledge});
    await refreshMemories();
    if (clearKnowledge) el("refresh-game-knowledge")?.click();
    return res;
  }, res => {
    const c = res?.cleared || {};
    return `已清空 ${c.public_memories || 0} 条公开记忆` + (clearKnowledge ? `、${c.game_knowledge || 0} 条长期经验` : "");
  });
});
sessionListeners.add(() => el("memory-list").replaceChildren());

function shortRef(ref) {
  if (!ref) return "";
  const idx = ref.indexOf("/");
  return idx >= 0 ? ref.slice(idx + 1) : ref;
}

function renderRoutePills(s) {
  const llm = s.llm_status || {};
  for (const [slotId, pillId, label] of [
    ["slow_director", "pill-llm-slow", "主播 LLM"],
    ["fast_vlm", "pill-llm-fast", "游戏 VLM"],
  ]) {
    const st = llm[slotId];
    const name = shortRef(st?.active_ref || st?.primary_ref) || "未选";
    const text = !st ? "未配置" : (st.degraded ? "备用 " + name : name);
    setPill(pillId, label + " · " + text, !st ? "off" : st.degraded ? "warn" : st.primary_ref ? "ok" : "off");
  }
  const tts = s.tts_status;
  const tName = shortRef(tts?.active_ref || tts?.primary_ref) || "未选";
  const tWarn = Boolean(tts && (tts.degraded || (tts.primary_ref && tts.primary_issue)));
  setPill("pill-tts", "语音 TTS · " + (!tts ? "未配置" : tWarn ? "备用 " + tName : tName),
    !tts ? "off" : tWarn ? "warn" : tts.primary_ref ? "ok" : "off");
}

function renderStatus(s) {
  lastStatus = s;
  statusListeners.forEach(listener => listener(s));
  const live = s.mode === "live";
  const permit = s.game_permit || {};
  const game = s.game_link || {};
  const unknown = s.unknown_intents || [];
  const signature = JSON.stringify([
    s.mode, s.obs_connected, s.stage_connected, permit.connected, permit.capture, game.connected, unknown.length,
    s.bilibili?.connected, s.bilibili?.enabled, s.vts?.ready, s.vts?.enabled,
    s.tts_status?.primary_ref, s.tts_status?.primary_issue, s.tts_status?.active_ref,
    s.tts_status?.degraded, Object.keys(s.tts_status?.cooldowns || {}).sort(),
    ...Object.values(s.llm_status || {}).map(slot => [slot.primary_ref, slot.degraded, slot.cooldown_remaining_s > 0]),
  ]);
  if (lastReadinessSignature !== null && signature !== lastReadinessSignature) {
    void refreshPreflight().catch(() => {});
  }
  lastReadinessSignature = signature;

  renderUnknownIntents(unknown);

  el("mode").textContent = MODES[s.mode] || s.mode;
  el("lamp").dataset.mode = s.mode;
  el("reason").textContent = [
    s.emergency_reason && "原因：" + tReason(s.emergency_reason),
    s.watchdog_acted && "看门狗已接管保护",
    unknown.length && "存在 " + unknown.length + " 条未结案中断意图，结案前禁止开播与代打",
  ].filter(Boolean).join(" · ");

  setDisabled("logout", false);
  setDisabled("refresh-preflight", false);
  setDisabled("unmute-stage", s.mode === "emergency_stop");
  setDisabled("btn-live", s.mode !== "safe_stop" || unknown.length > 0);
  setDisabled("btn-pause", s.mode !== "live");
  setDisabled("btn-clear", s.mode !== "emergency_stop");
  setDisabled("btn-emergency", false);
  setDisabled("btn-reset-history", live);

  setPill("pill-stage", "OBS Stage · " + (s.stage_connected ? "已连接" : "未连接"), s.stage_connected ? "ok" : "warn");
  el("pill-vts").hidden = !s.vts?.enabled;
  if (s.vts?.enabled) {
    setPill("pill-vts", "VTS 形象 · " + (s.vts.ready ? "就绪" : "未就绪"), s.vts.ready ? "ok" : "warn");
  }
  el("pill-bilibili").hidden = !s.bilibili?.enabled;
  if (s.bilibili?.enabled) {
    const connected = s.bilibili.connected;
    setPill("pill-bilibili", "B站弹幕 · " + (connected ? "已连接" : "重连中"), connected ? "ok" : "warn");
  }
  renderRoutePills(s);

  setDisabled("btn-say", !live || !s.stage_connected);
  setDisabled("btn-interrupt", !live);
  const heard = s.recent_heard && s.recent_heard.length ? s.recent_heard.slice().reverse() : ["暂无播出记录"];
  el("heard").replaceChildren(...heard.map(line => {
    const li = document.createElement("li");
    li.textContent = line;
    if (line === "暂无播出记录") li.className = "muted";
    return li;
  }));

  const vote = s.active_vote;
  el("vote-status").textContent = vote
    ? vote.question + " · 剩余 " + Math.ceil(vote.remaining_s) + " 秒"
    : "暂无进行中的投票";
  el("counts").replaceChildren(...(vote ? vote.options.map((opt, i) => {
    const li = document.createElement("li");
    li.textContent = opt + " · " + vote.counts[i] + " 票";
    return li;
  }) : []));
  setDisabled("btn-vote-start", !live || Boolean(vote));
  setDisabled("btn-vote-close", !vote);

  el("queue").textContent = "待处理 " + s.pending_danmaku + " 条";
  setDisabled("btn-danmaku", !live);
}

async function refresh() {
  const status = await api("status");
  if (!sessionEnded) renderStatus(status);
}

async function poll() {
  try { await refresh(); }
  catch (error) {
    if (!sessionEnded) setFeedback("状态刷新异常：" + error.message, "warn");
  }
  if (!sessionEnded) pollTimer = window.setTimeout(poll, 1000);
}

async function runAction(button, fn, okText) {
  const id = button?.id || "";
  if (id) busyButtons.add(id);
  if (button) button.disabled = true;
  try {
    const res = await fn();
    if (res && res.ok === false) {
      setFeedback("操作未执行：" + (tReason(res.reason) || "请检查当前状态"), "warn");
    } else if (okText) {
      const msg = typeof okText === "function" ? okText(res) : okText;
      if (msg) setFeedback(msg, "info");
    }
    if (!sessionEnded) await refresh();
    return res;
  } catch (error) {
    setFeedback(error.message, "err");
    return null;
  } finally {
    if (id) busyButtons.delete(id);
    if (lastStatus && !sessionEnded) renderStatus(lastStatus);
    else if (button) button.disabled = sessionEnded;
  }
}

el("refresh-preflight").addEventListener("click", event =>
  runAction(event.currentTarget, refreshPreflight, "预检已刷新"));
el("unmute-stage").addEventListener("click", event =>
  runAction(event.currentTarget, () => api("obs/unmute-stage", {}), "已取消 Stage 静音"));

document.querySelectorAll("[data-control]").forEach(btn => {
  btn.addEventListener("click", () => {
    const path = btn.dataset.control;
    const labels = {
      "control/live": "已进入直播状态",
      "control/pause": "已暂停直播并释放活跃控制",
      "control/clear-emergency": "已解除急停（当前为已暂停，可按需重新开始直播）",
      "control/emergency": "已触发紧急停止！",
      "speech/interrupt": "已打断当前发声",
      "vote/close": "已结束当前投票",
    };
    runAction(btn, () => api(path, {}), labels[path] || "操作已完成");
  });
});

el("say").addEventListener("submit", event => {
  event.preventDefault();
  const text = event.target.elements.text.value;
  runAction(el("btn-say"), () => api("speech/say", {text}, 60000), res => ({
    completed: "口播已完成", interrupted: "口播已打断", denied: "口播未获授权", failed: "口播失败",
  }[res.status] || "口播请求完成"));
});

el("vote").addEventListener("submit", event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  data.options = data.options.split("\n").map(s => s.trim()).filter(Boolean);
  data.duration_s = Number(data.duration_s);
  runAction(el("btn-vote-start"), () => api("vote/start", data), "已开启观众投票");
});

el("danmaku").addEventListener("submit", event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target));
  runAction(el("btn-danmaku"), () => api("danmaku", data), res => (res.ok ? "测试弹幕已入队" : "测试弹幕被过滤"));
});

el("logout").addEventListener("click", () => {
  runAction(el("logout"), async () => {
    const res = await api("logout", {});
    endSession();
    return res;
  }, "已退出登录");
});

async function connect() {
  const token = new URLSearchParams(location.hash.slice(1)).get("token");
  history.replaceState(null, "", location.pathname);
  try {
    if (token) csrf = (await api("login", {token})).csrf;
    await refresh();
    pollTimer = window.setTimeout(poll, 1000);
    refreshPreflight().catch(error => setFeedback(error.message, "warn"));
  } catch (error) {
    endSession();
    setFeedback(error.message, "err");
  }
}

const tabs = [...document.querySelectorAll('[role="tab"]')];
function showTab(id) {
  for (const tab of tabs) {
    const active = tab.id === id;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    el(tab.getAttribute("aria-controls")).hidden = !active;
    if (active) tab.focus();
  }
  if (id === "tab-data") loadMemories();
  tabListeners.forEach(listener => listener(id));
}
tabs.forEach((tab, i) => {
  tab.addEventListener("click", () => showTab(tab.id));
  tab.addEventListener("keydown", event => {
    const index = {Home: 0, End: tabs.length - 1, ArrowLeft: i - 1, ArrowRight: i + 1}[event.key];
    if (index === undefined) return;
    event.preventDefault();
    showTab(tabs[(index + tabs.length) % tabs.length].id);
  });
});
el("pill-llm-slow").addEventListener("click", () => showTab("tab-settings"));
el("pill-llm-fast").addEventListener("click", () => showTab("tab-settings"));
el("pill-tts").addEventListener("click", () => showTab("tab-tts"));

const field = (form, name) => form.elements.namedItem(name);
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function button(text, click) {
  const element = node("button", text);
  element.type = "button";
  element.addEventListener("click", click);
  return element;
}
function badge(text, state = "off") {
  const element = node("span", text, "badge");
  element.dataset.state = state;
  return element;
}
function fill(form, values) {
  for (const [name, value] of Object.entries(values)) {
    const input = field(form, name);
    if (!input || name === "api_key") continue;
    if (input.type === "checkbox") input.checked = value;
    else input.value = value ?? "";
  }
}
window.BellisConsole = {
  el, showTab, node, button, badge, fill, field,
  api, runAction, setFeedback, setPill, setDisabled, tReason, refreshPreflight,
  getStatus: () => lastStatus,
  onStatus(listener) {
    statusListeners.add(listener);
    if (lastStatus && !sessionEnded) listener(lastStatus);
  },
  onSessionEnded(listener) {
    sessionListeners.add(listener);
    if (sessionEnded) listener();
  },
  onTabChange(listener) { tabListeners.add(listener); },
  isSessionEnded: () => sessionEnded,
};
connect();
