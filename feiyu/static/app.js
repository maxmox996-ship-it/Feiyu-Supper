const element = (id) => document.getElementById(id);
const sources = { onebot: "OneBot", model: "模型", system: "系统", web: "网页" };
const levels = { info: "信息", warning: "警告", error: "错误" };

let snapshot = null;
let polling = null;
let refreshing = false;
let savedSettings = null;
let authEpoch = 0;
let chatLoaded = false;
let chatLoading = false;
let chatBusy = false;

async function api(path, { method = "GET", body } = {}) {
  const headers = method === "GET" ? {} : { "X-Feiyu-Request": "1" };
  const options = { method, headers, cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(result.detail || "请求失败，请稍后重试");
    error.status = response.status;
    throw error;
  }
  return result;
}

function feedback(id, message = "", error = false) {
  const output = element(id);
  output.textContent = message;
  output.hidden = !message;
  output.dataset.error = error;
}

function showLogin(focus = false) {
  authEpoch += 1;
  clearInterval(polling);
  polling = null;
  snapshot = null;
  savedSettings = null;
  element("shell").hidden = true;
  element("auth").hidden = false;
  element("login-form").reset();
  element("settings-form").reset();
  element("trial-form").reset();
  element("trial-result").hidden = true;
  element("trial-empty").hidden = false;
  for (const id of ["trial-question", "trial-reply", "trial-meta"]) element(id).textContent = "";
  element("chat-log").replaceChildren(element("chat-empty"));
  element("chat-empty").hidden = false;
  element("chat-form").reset();
  chatLoaded = false;
  chatLoading = false;
  chatBusy = false;
  for (const id of ["sync-feedback", "save-feedback", "trial-feedback", "copy-feedback", "chat-feedback"]) feedback(id);
  if (focus) element("login-token").focus();
}

function showDashboard() {
  element("auth").hidden = true;
  element("shell").hidden = false;
  if (!chatLoaded && !chatLoading) loadChatHistory();
  if (!polling) polling = setInterval(() => {
    if (!document.hidden) refresh();
  }, 4000);
}

function setStep(name, label, detail, state = "") {
  element(`${name}-state`).textContent = label;
  element(`${name}-detail`).textContent = detail;
  element(`${name}-dot`).dataset.state = state;
}

function renderPersona(persona) {
  if (!persona) return;
  const { mood, memory, activity } = persona;
  const face = element("persona-face");
  face.dataset.mood = mood.score >= 80 ? "bright" : mood.score >= 60 ? "calm" : mood.score >= 40 ? "quiet" : "tired";
  element("persona-mood-label").textContent = `${mood.label} · 情绪 ${mood.score}/${mood.max}`;
  const fill = element("mood-fill");
  fill.style.width = `${Math.max(0, Math.min(100, mood.score))}%`;
  fill.dataset.state = mood.score < 40 ? "low" : "";
  element("mood-meter").setAttribute("aria-valuenow", String(mood.score));
  element("mood-value").textContent = String(mood.score);
  element("memory-value").textContent = `${memory.turns} 轮`;
  element("today-value").textContent = `${memory.today} 次`;
  element("sessions-value").textContent = `${memory.sessions} 个`;
  const badge = element("persona-activity");
  badge.textContent = activity.state;
  badge.dataset.state = activity.state === "正在聊天" ? "active" : "";
}

function chatBubble(role, text, { pending = false, error = false } = {}) {
  const node = document.createElement("p");
  node.className = pending ? "bubble pending" : "bubble";
  node.dataset.role = role;
  if (error) node.dataset.error = "true";
  node.textContent = text;
  return node;
}

function appendChat(role, text, options) {
  const log = element("chat-log");
  element("chat-empty").hidden = true;
  const node = chatBubble(role, text, options);
  log.append(node);
  log.scrollTop = log.scrollHeight;
  return node;
}

async function loadChatHistory() {
  chatLoading = true;
  try {
    const data = await api("/api/chat");
    const log = element("chat-log");
    for (const turn of data.turns) {
      log.append(chatBubble("user", turn.question), chatBubble("bot", turn.reply));
    }
    element("chat-empty").hidden = data.turns.length > 0;
    log.scrollTop = log.scrollHeight;
    chatLoaded = true;
  } catch (error) {
    if (error.status !== 401) feedback("chat-feedback", "读取历史对话失败，可以直接开始聊天。", true);
  } finally {
    chatLoading = false;
  }
}

function renderStatus(data) {
  const { connection, settings, trial } = data;
  const hasModel = Boolean(settings.model_base_url && settings.model_name);
  const ready = connection.connected && hasModel;
  element("service-state").textContent = "服务运行中";
  element("service-dot").dataset.state = "good";
  element("summary").textContent = ready
    ? "QQ 已接入，模型已配置。可在 QQ 验证回复。"
    : connection.connected
      ? "QQ 已接入。保存模型配置后即可验证 AI 回复。"
      : "等待 NapCat 接入。配置完成后可在 QQ 私聊发送 /ping。";

  const qqDetail = connection.bot_id ? `机器人 QQ ${connection.bot_id}` : "反向 WebSocket";
  setStep("qq", connection.connected ? "已连接" : "未连接", qqDetail, connection.connected ? "good" : "");
  if (trial?.ok) setStep("model", "试聊通过", `${trial.elapsed_ms} ms · ${settings.model_name}`, "good");
  else if (trial) setStep("model", "试聊失败", trial.detail, "bad");
  else setStep("model", hasModel ? "待试聊" : "待配置", settings.model_name || "Chat Completions", "");

  const delivery = connection.last_delivery;
  if (delivery?.ok) {
    const at = new Date(delivery.at * 1000);
    setStep("reply", "已确认", `最近发送 ${at.toLocaleTimeString("zh-CN", { hour12: false })}`, "good");
  } else if (delivery) {
    setStep("reply", "发送失败", delivery.detail, "bad");
  } else {
    setStep("reply", "待验证", "等待发送回执");
  }
  element("key-state").textContent = data.model_key_set ? "API Key 已通过环境变量设置" : "API Key 未设置";
  element("trial-send").disabled = !hasModel || element("trial-form").dataset.busy === "true";
  element("chat-send").disabled = !hasModel || chatBusy;
  renderPersona(data.persona);
  element("version").textContent = `v${data.version}`;
  element("version").hidden = false;
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  element("ws-url").textContent = `${protocol}//${location.host}${data.ws_path}`;
  element("connect-hint").hidden = settings.private_enabled === false;
}

function renderSettings(settings) {
  element("model-base").value = settings.model_base_url;
  element("model-name").value = settings.model_name;
  element("system-prompt").value = settings.system_prompt;
  element("groups").value = settings.group_ids.join(", ");
  element("history-turns").value = settings.history_turns;
  element("private-enabled").checked = settings.private_enabled;
  savedSettings = settings;
}

function renderLogs() {
  if (!snapshot) return;
  const selected = element("activity-filter").value;
  const events = snapshot.events.filter((event) => !selected || event.level === selected);
  const rows = events.map((event) => {
    const row = document.createElement("tr");
    const at = new Date(event.at);
    const time = document.createElement("time");
    time.dateTime = event.at;
    time.textContent = at.toLocaleString("zh-CN", {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
      hour12: false,
    });
    row.insertCell().append(time);
    row.insertCell().textContent = sources[event.source] || event.source;
    const level = row.insertCell();
    level.className = "level";
    level.dataset.level = event.level;
    level.textContent = levels[event.level] || event.level;
    row.insertCell().textContent = event.detail;
    return row;
  });
  element("events").replaceChildren(...rows);
  element("empty-log").hidden = Boolean(rows.length);
  element("empty-log").textContent = selected ? "暂无此级别的日志。" : "暂无运行日志。";
}

async function refresh({ authenticate = false } = {}) {
  if (refreshing) return;
  refreshing = true;
  const epoch = authEpoch;
  element("refresh").disabled = true;
  try {
    const data = await api("/api/overview");
    if (epoch !== authEpoch) return;
    snapshot = data;
    if (!savedSettings) renderSettings(snapshot.settings);
    renderStatus(snapshot);
    renderLogs();
    feedback("sync-feedback");
    showDashboard();
  } catch (error) {
    if (epoch !== authEpoch) return;
    if (error.status === 401) {
      if (authenticate) showLogin();
      else {
        showLogin(true);
        feedback("login-feedback", "登录已过期，请重新登录。");
      }
    } else if (authenticate) {
      feedback("login-feedback", "暂时无法连接服务，请刷新后重试。", true);
    } else {
      element("service-state").textContent = "状态读取失败";
      element("service-dot").dataset.state = "bad";
      feedback("sync-feedback", "暂时无法刷新状态，请重试。", true);
    }
  } finally {
    refreshing = false;
    element("refresh").disabled = false;
  }
}

element("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  feedback("login-feedback");
  try {
    await api("/api/login", { method: "POST", body: { token: element("login-token").value } });
    element("login-token").value = "";
    await refresh({ authenticate: true });
    if (!element("shell").hidden) {
      element("overview-title").tabIndex = -1;
      element("overview-title").focus({ preventScroll: true });
    }
  } catch (error) {
    feedback("login-feedback", error.message, true);
  } finally {
    button.disabled = false;
  }
});

element("logout").addEventListener("click", async () => {
  try {
    await api("/api/logout", { method: "POST" });
    showLogin(true);
  } catch {
    feedback("sync-feedback", "退出失败，请重试。", true);
  }
});

element("refresh").addEventListener("click", () => refresh());
element("activity-filter").addEventListener("change", renderLogs);
element("copy-url").addEventListener("click", async () => {
  if (!snapshot) return;
  try {
    await navigator.clipboard.writeText(element("ws-url").textContent);
    feedback("copy-feedback", "已复制。");
  } catch {
    const range = document.createRange();
    range.selectNodeContents(element("ws-url"));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    feedback("copy-feedback", "已选中地址，请手动复制。");
  }
});

element("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  const groups = element("groups").value.split(/[\s,，、]+/).filter(Boolean);
  const body = {
    model_base_url: element("model-base").value,
    model_name: element("model-name").value,
    system_prompt: element("system-prompt").value,
    group_ids: [...new Set(groups)],
    history_turns: element("history-turns").valueAsNumber,
    private_enabled: element("private-enabled").checked,
  };
  try {
    const settings = await api("/api/settings", { method: "PUT", body });
    renderSettings(settings);
    feedback("save-feedback", "配置已保存。");
    await refresh();
  } catch (error) {
    feedback("save-feedback", error.message, true);
    if (error.status === 401) await refresh();
  } finally {
    button.disabled = false;
  }
});

element("trial-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = element("trial-message").value.trim();
  if (!prompt) {
    feedback("trial-feedback", "请输入试聊消息。", true);
    return;
  }
  element("trial-form").dataset.busy = "true";
  element("trial-send").disabled = true;
  feedback("trial-feedback", "正在等待模型回复…");
  try {
    const result = await api("/api/model/test", { method: "POST", body: { prompt } });
    element("trial-empty").hidden = true;
    element("trial-result").hidden = false;
    element("trial-question").textContent = prompt;
    element("trial-reply").textContent = result.reply;
    element("trial-meta").textContent = `用时 ${result.elapsed_ms} ms`;
    feedback("trial-feedback");
  } catch (error) {
    feedback("trial-feedback", error.message, true);
  } finally {
    delete element("trial-form").dataset.busy;
    element("trial-send").disabled = !(savedSettings?.model_base_url && savedSettings.model_name);
    await refresh();
  }
});

element("chat-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = element("chat-message").value.trim();
  if (!prompt || chatBusy) return;
  chatBusy = true;
  element("chat-send").disabled = true;
  element("chat-message").value = "";
  appendChat("user", prompt);
  const pending = appendChat("bot", "肥鱼正在想…", { pending: true });
  feedback("chat-feedback");
  try {
    const result = await api("/api/chat", { method: "POST", body: { prompt } });
    pending.classList.remove("pending");
    pending.textContent = result.reply;
    feedback("chat-feedback", `用时 ${result.elapsed_ms} ms`);
  } catch (error) {
    pending.classList.remove("pending");
    pending.dataset.error = "true";
    pending.textContent = error.message;
    if (error.status === 401) await refresh();
  } finally {
    chatBusy = false;
    element("chat-send").disabled = !(savedSettings?.model_base_url && savedSettings.model_name);
    await refresh();
  }
});

element("chat-reset").addEventListener("click", async () => {
  try {
    await api("/api/chat/reset", { method: "POST" });
    element("chat-log").replaceChildren(element("chat-empty"));
    element("chat-empty").hidden = false;
    chatLoaded = true;
    feedback("chat-feedback", "已清空网页对话。");
    await refresh();
  } catch (error) {
    feedback("chat-feedback", error.message, true);
  }
});

function updateNavigation() {
  const destination = location.hash || "#overview";
  document.querySelectorAll(".nav-item").forEach((link) => {
    if (link.getAttribute("href") === destination) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  });
}
window.addEventListener("hashchange", updateNavigation);
updateNavigation();
refresh({ authenticate: true });
