const element = (id) => document.getElementById(id);
const sources = { onebot: "OneBot", model: "模型", system: "系统", web: "网页", api: "接口" };
const levels = { info: "信息", warning: "警告", error: "错误" };

let snapshot = null;
let polling = null;
let refreshing = false;
let refreshQueued = false;
let refreshTimer = null;
let stream = null;
const STREAM_LABELS = { connecting: "正在连接", live: "实时同步中", fallback: "轮询刷新中" };
let savedSettings = null;
let authEpoch = 0;
let chatLoaded = false;
let chatLoading = false;
let chatBusy = false;
const MAX_CHAT_IMAGES = 4;
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const MAX_AUDIO_BYTES = 10 * 1024 * 1024;
let pendingImages = [];
let pendingAudio = null;
let recorder = null;
let recordStream = null;
let recordTimer = null;
let recordStartedAt = 0;
let discardRecording = false;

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

function closeStream() {
  if (stream) {
    stream.close();
    stream = null;
  }
}

function setStreamState(state) {
  const node = element("stream-state");
  node.textContent = STREAM_LABELS[state] || state;
  node.dataset.state = state;
}

function scheduleRefresh(delay = 160) {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refresh();
  }, delay);
}

function openStream() {
  if (stream) return;
  if (typeof EventSource === "undefined") {
    setStreamState("fallback");
    return;
  }
  setStreamState("connecting");
  stream = new EventSource("/api/v1/stream");
  stream.addEventListener("ready", () => {
    setStreamState("live");
    scheduleRefresh(0);
  });
  stream.addEventListener("update", () => scheduleRefresh());
  stream.onerror = () => {
    setStreamState("fallback");
    scheduleRefresh(400);
  };
}

function showLogin(focus = false) {
  authEpoch += 1;
  clearInterval(polling);
  polling = null;
  clearTimeout(refreshTimer);
  refreshTimer = null;
  refreshQueued = false;
  closeStream();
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
  stopRecording(true);
  clearAttachments();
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
  }, 30000);
  openStream();
}

function setStep(name, label, detail, state = "") {
  element(`${name}-state`).textContent = label;
  element(`${name}-detail`).textContent = detail;
  element(`${name}-dot`).dataset.state = state;
}

const SVG_NS = "http://www.w3.org/2000/svg";
const MOOD_WINDOW_MS = 24 * 60 * 60 * 1000;

function svgNode(name, attrs = {}) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

function relativeTime(iso) {
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  if (!Number.isFinite(diff)) return "";
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

function countdown(iso) {
  const diff = Math.max(0, (new Date(iso).getTime() - Date.now()) / 1000);
  if (diff >= 3600) return `${Math.floor(diff / 3600)} 小时 ${Math.floor((diff % 3600) / 60)} 分`;
  return `${Math.max(1, Math.ceil(diff / 60))} 分钟`;
}

function renderMoodChart(mood) {
  const svg = element("mood-curve");
  const W = 280, H = 72, PAD_X = 5, PAD_Y = 8;
  const now = Date.now();
  const start = now - MOOD_WINDOW_MS;
  const clamp = (value) => Math.max(0, Math.min(100, value));
  const history = (mood.history || []).filter((row) => Number.isFinite(new Date(row.at).getTime()));
  const points = [];
  if (history.length) {
    points.push({ t: start, v: clamp(history[0].mood - history[0].delta) });
    for (const row of history) {
      const t = Math.min(now, Math.max(start, new Date(row.at).getTime()));
      points.push({ t, v: points[points.length - 1].v }, { t, v: clamp(row.mood) });
    }
    points.push({ t: now, v: clamp(mood.score) });
  } else {
    points.push({ t: start, v: clamp(mood.score) }, { t: now, v: clamp(mood.score) });
  }

  const values = points.map((point) => point.v);
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (high - low < 16) {
    const mid = (high + low) / 2;
    low = mid - 8;
    high = mid + 8;
  }
  low = Math.max(0, low - 3);
  high = Math.min(100, high + 3);
  if (high - low < 1) high = low + 1;

  const px = (t) => PAD_X + ((t - start) / (now - start)) * (W - PAD_X * 2);
  const py = (value) => PAD_Y + (1 - (value - low) / (high - low)) * (H - PAD_Y * 2);
  const line = points
    .map((point, index) => `${index ? "L" : "M"}${px(point.t).toFixed(1)} ${py(point.v).toFixed(1)}`)
    .join(" ");

  svg.replaceChildren();
  const gradient = svgNode("linearGradient", { id: "mood-fill-gradient", x1: "0", y1: "0", x2: "0", y2: "1" });
  gradient.append(
    svgNode("stop", { offset: "0", "stop-color": "currentColor", "stop-opacity": "0.24" }),
    svgNode("stop", { offset: "1", "stop-color": "currentColor", "stop-opacity": "0" }),
  );
  const defs = svgNode("defs");
  defs.append(gradient);
  svg.append(defs);

  const firstX = px(points[0].t).toFixed(1);
  const lastX = px(points[points.length - 1].t).toFixed(1);
  svg.append(
    svgNode("path", { d: `${line} L${lastX} ${H} L${firstX} ${H} Z`, fill: "url(#mood-fill-gradient)" }),
    svgNode("path", {
      d: line, fill: "none", stroke: "currentColor", "stroke-width": "1.6",
      "stroke-linejoin": "round", "stroke-linecap": "round",
    }),
  );
  if (history.length && history.length <= 30) {
    for (const row of history) {
      const t = Math.min(now, Math.max(start, new Date(row.at).getTime()));
      const dot = svgNode("circle", {
        cx: px(t).toFixed(1), cy: py(clamp(row.mood)).toFixed(1), r: "1.9",
        class: row.delta < 0 ? "mood-point down" : "mood-point",
      });
      svg.append(dot);
    }
  }
  const end = points[points.length - 1];
  svg.append(svgNode("circle", {
    cx: px(end.t).toFixed(1), cy: py(end.v).toFixed(1), r: "3.1", class: "mood-now",
  }));
  svg.setAttribute(
    "aria-label",
    `24 小时情绪曲线：当前 ${mood.score}，期间最低 ${Math.min(...values)}、最高 ${Math.max(...values)}`,
  );
  element("mood-canvas").dataset.state = mood.score < 40 ? "low" : "";
}

function renderPersona(persona) {
  if (!persona) return;
  const { mood, bond, memory, activity } = persona;
  const face = element("persona-face");
  face.dataset.mood = mood.score >= 80 ? "bright" : mood.score >= 60 ? "calm" : mood.score >= 40 ? "quiet" : "tired";
  if (activity.state === "正在聊天") face.dataset.active = "true";
  else delete face.dataset.active;
  element("persona-mood-label").textContent = `${mood.label} · 情绪 ${mood.score}/${mood.max}`;
  const fill = element("mood-fill");
  fill.style.width = `${Math.max(0, Math.min(100, mood.score))}%`;
  fill.dataset.state = mood.score < 40 ? "low" : "";
  element("mood-meter").setAttribute("aria-valuenow", String(mood.score));
  element("mood-value").textContent = String(mood.score);
  renderMoodChart(mood);

  const trend = mood.trend_24h || 0;
  const trendNode = element("mood-trend");
  trendNode.textContent = trend > 0 ? `24 小时 +${trend}` : trend < 0 ? `24 小时 ${trend}` : "24 小时持平";
  trendNode.dataset.state = trend > 0 ? "up" : trend < 0 ? "down" : "";

  const last = mood.last_change;
  element("mood-last").textContent = last
    ? `最近变化：${last.delta > 0 ? "+" : ""}${last.delta} · ${last.reason} · ${relativeTime(last.at)}`
    : "过去 24 小时情绪没有波动，聊一句就会 +3。";
  element("mood-next").textContent = mood.next_decay_at
    ? `约 ${countdown(mood.next_decay_at)}后闲置回落至 ${Math.max(0, mood.score - 1)}`
    : "情绪已到底线，再闲置也不会继续下降。";

  if (bond) {
    const bondFill = element("bond-fill");
    bondFill.style.width = `${Math.max(0, Math.min(100, bond.score))}%`;
    element("bond-meter").setAttribute("aria-valuenow", String(bond.score));
    element("bond-value").textContent = `${bond.score}%`;
    element("bond-hint").textContent = bond.next
      ? `${bond.label} · 再聊 ${bond.remaining} 轮成为「${bond.next}」`
      : `${bond.label} · 已经无话不谈了`;
  }

  element("memory-value").textContent = `${memory.turns} 轮`;
  element("today-value").textContent = `${memory.today} 次`;
  element("sessions-value").textContent = `${memory.sessions} 个`;
  const badge = element("persona-activity");
  badge.textContent = activity.state;
  badge.dataset.state = activity.state === "正在聊天" ? "active" : "";
}

function fillBubbleText(node, text) {
  node.replaceChildren();
  const pattern = /\[表情[:：]([^\[\]\r\n]{1,8})\]/g;
  let last = 0;
  for (const match of text.matchAll(pattern)) {
    if (match.index > last) node.append(document.createTextNode(text.slice(last, match.index)));
    const tag = document.createElement("span");
    tag.className = "face-tag";
    tag.textContent = match[1];
    node.append(tag);
    last = match.index + match[0].length;
  }
  if (last < text.length) node.append(document.createTextNode(text.slice(last)));
}

function chatBubble(role, text, { pending = false, error = false, images = [] } = {}) {
  const node = document.createElement("div");
  node.className = pending ? "bubble pending" : "bubble";
  node.dataset.role = role;
  if (error) node.dataset.error = "true";
  if (images.length) {
    const gallery = document.createElement("div");
    gallery.className = "bubble-images";
    for (const src of images) {
      const picture = document.createElement("img");
      picture.src = src;
      picture.alt = "图片";
      gallery.append(picture);
    }
    node.append(gallery);
  }
  if (text) {
    const body = document.createElement("span");
    if (pending || error) body.textContent = text;
    else fillBubbleText(body, text);
    node.append(body);
  }
  return node;
}

function readFileAsDataURL(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

function renderTray() {
  const tray = element("chat-tray");
  const items = [];
  pendingImages.forEach((image, index) => {
    const item = document.createElement("div");
    item.className = "tray-item";
    const preview = document.createElement("img");
    preview.src = image.dataUrl;
    preview.alt = image.name || "图片";
    item.append(preview);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.setAttribute("aria-label", `移除图片 ${image.name || index + 1}`);
    remove.textContent = "×";
    remove.addEventListener("click", () => { pendingImages.splice(index, 1); renderTray(); });
    item.append(remove);
    items.push(item);
  });
  if (pendingAudio) {
    const item = document.createElement("div");
    item.className = "tray-item audio-item";
    item.textContent = `语音 ${formatDuration(pendingAudio.seconds)}`;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.setAttribute("aria-label", "移除语音");
    remove.textContent = "×";
    remove.addEventListener("click", () => { pendingAudio = null; renderTray(); });
    item.append(remove);
    items.push(item);
  }
  tray.replaceChildren(...items);
  tray.hidden = items.length === 0;
}

function clearAttachments() {
  pendingImages = [];
  pendingAudio = null;
  element("chat-file").value = "";
  renderTray();
}

function setRecordingUI(active) {
  const mic = element("chat-mic");
  if (active) mic.dataset.recording = "true";
  else delete mic.dataset.recording;
  mic.textContent = active ? "停止" : "语音";
  mic.setAttribute("aria-label", active ? "停止录音" : "录制语音");
  mic.title = active ? "点击停止录音" : "录制语音";
}

function stopRecording(discard = false) {
  discardRecording = discard;
  clearInterval(recordTimer);
  recordTimer = null;
  if (recorder && recorder.state !== "inactive") recorder.stop();
}

async function startRecording() {
  if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
    feedback("chat-feedback", "当前浏览器不支持录音，请换用新版 Chrome 或 Edge。", true);
    return;
  }
  try {
    recordStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    feedback("chat-feedback", "无法使用麦克风，请检查浏览器录音权限。", true);
    return;
  }
  const preferred = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
  const mimeType = preferred.find((type) => MediaRecorder.isTypeSupported?.(type));
  try {
    recorder = mimeType ? new MediaRecorder(recordStream, { mimeType }) : new MediaRecorder(recordStream);
  } catch {
    recordStream.getTracks().forEach((track) => track.stop());
    recordStream = null;
    feedback("chat-feedback", "无法开始录音，请重试。", true);
    return;
  }
  const chunks = [];
  discardRecording = false;
  recordStartedAt = Date.now();
  recorder.addEventListener("dataavailable", (event) => {
    if (event.data?.size) chunks.push(event.data);
  });
  recorder.addEventListener("stop", async () => {
    const duration = (Date.now() - recordStartedAt) / 1000;
    recordStream?.getTracks().forEach((track) => track.stop());
    recordStream = null;
    recorder = null;
    clearInterval(recordTimer);
    recordTimer = null;
    setRecordingUI(false);
    if (discardRecording || !chunks.length) return;
    const blob = new Blob(chunks, { type: chunks[0].type || "audio/webm" });
    if (blob.size > MAX_AUDIO_BYTES) {
      feedback("chat-feedback", "语音太长或太大，请控制在 10 MB 以内。", true);
      return;
    }
    try {
      pendingAudio = { dataUrl: await readFileAsDataURL(blob), seconds: duration };
      renderTray();
      feedback("chat-feedback", `已录制语音 ${formatDuration(duration)}，点击发送。`);
    } catch {
      feedback("chat-feedback", "保存录音失败，请重试。", true);
    }
  });
  recorder.start();
  setRecordingUI(true);
  feedback("chat-feedback", "录音中… 点击「停止」结束。");
  const tick = () => {
    element("chat-mic").textContent = `停止 ${formatDuration((Date.now() - recordStartedAt) / 1000)}`;
  };
  tick();
  recordTimer = setInterval(tick, 500);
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
  element("chat-attach").disabled = chatBusy;
  const mic = element("chat-mic");
  mic.disabled = !settings.audio_model || chatBusy;
  if (!recorder || recorder.state !== "recording") {
    mic.textContent = "语音";
    delete mic.dataset.recording;
    mic.setAttribute("aria-label", "录制语音");
    mic.title = settings.audio_model ? "录制语音" : "请先在「模型与消息」填写语音转写模型";
  }
  renderPersona(data.persona);
  renderPlatforms(data);
  element("version").textContent = `v${data.version}`;
  element("version").hidden = false;
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  element("ws-url").textContent = `${protocol}//${location.host}${data.ws_path}`;
  element("connect-hint").hidden = settings.private_enabled === false;
}

function renderPlatforms(data) {
  const list = element("channel-list");
  const rows = (data.channels || []).map((channel) => {
    const item = document.createElement("li");
    item.className = "channel";
    const head = document.createElement("div");
    head.className = "channel-head";
    const dot = document.createElement("span");
    dot.className = "dot";
    if (channel.connected) dot.dataset.state = "good";
    const name = document.createElement("strong");
    name.textContent = channel.label;
    head.append(dot, name);
    const detail = document.createElement("span");
    detail.className = "muted channel-detail";
    detail.textContent = channel.detail;
    const tags = document.createElement("div");
    tags.className = "channel-tags";
    for (const cap of channel.capabilities || []) {
      const tag = document.createElement("span");
      tag.className = "channel-tag";
      tag.textContent = cap;
      tags.append(tag);
    }
    const endpoint = document.createElement("code");
    endpoint.textContent = channel.endpoint;
    item.append(head, detail, tags, endpoint);
    return item;
  });
  list.replaceChildren(...rows);

  element("api-base").textContent = `${location.origin}/api/v1`;
  element("api-hint").textContent = data.api_enabled
    ? "接口已启用：外部系统携带 Authorization: Bearer <FEIYU_API_TOKEN> 即可调用，会话按平台、群聊或用户自动隔离。"
    : "接口尚未启用：在 .env 中添加 FEIYU_API_TOKEN（至少 16 位 ASCII 字符）并重启服务后可用。";
}

function renderSettings(settings) {
  element("model-base").value = settings.model_base_url;
  element("model-name").value = settings.model_name;
  element("system-prompt").value = settings.system_prompt;
  element("groups").value = settings.group_ids.join(", ");
  element("history-turns").value = settings.history_turns;
  element("private-enabled").checked = settings.private_enabled;
  element("vision-enabled").checked = settings.vision_enabled !== false;
  element("audio-model").value = settings.audio_model || "";
  element("proactive-enabled").checked = settings.proactive_enabled !== false;
  element("proactive-cooldown").value = settings.proactive_cooldown_minutes;
  element("proactive-min-messages").value = settings.proactive_min_messages;
  element("proactive-chance").value = settings.proactive_chance;
  element("proactive-max-per-hour").value = settings.proactive_max_per_hour;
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
  if (refreshing) {
    refreshQueued = true;
    return;
  }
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
    if (refreshQueued) {
      refreshQueued = false;
      scheduleRefresh(50);
    }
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
    vision_enabled: element("vision-enabled").checked,
    audio_model: element("audio-model").value,
    proactive_enabled: element("proactive-enabled").checked,
    proactive_cooldown_minutes: element("proactive-cooldown").valueAsNumber,
    proactive_min_messages: element("proactive-min-messages").valueAsNumber,
    proactive_chance: element("proactive-chance").valueAsNumber,
    proactive_max_per_hour: element("proactive-max-per-hour").valueAsNumber,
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
  if (chatBusy) return;
  if (recorder && recorder.state === "recording") {
    feedback("chat-feedback", "请先点击「停止」结束录音，再发送。", true);
    return;
  }
  const prompt = element("chat-message").value.trim();
  const images = pendingImages.map((image) => image.dataUrl);
  const audio = pendingAudio ? pendingAudio.dataUrl : null;
  const audioSeconds = pendingAudio ? pendingAudio.seconds : 0;
  if (!prompt && !images.length && !audio) return;
  chatBusy = true;
  element("chat-send").disabled = true;
  element("chat-attach").disabled = true;
  element("chat-message").value = "";
  clearAttachments();
  const body = { prompt };
  if (images.length) body.images = images;
  if (audio) body.audio = audio;
  const userText = prompt || (audio ? `语音 ${formatDuration(audioSeconds)}` : "");
  const userNode = appendChat("user", userText, { images });
  const pending = appendChat("bot", "肥鱼正在想…", { pending: true });
  feedback("chat-feedback");
  try {
    const result = await api("/api/chat", { method: "POST", body });
    pending.classList.remove("pending");
    pending.replaceChildren();
    const replyBody = document.createElement("span");
    fillBubbleText(replyBody, result.reply);
    pending.append(replyBody);
    if (audio && result.transcript) {
      const note = document.createElement("span");
      note.className = "bubble-note";
      note.textContent = `语音转写：${result.transcript}`;
      userNode.append(note);
      element("chat-log").scrollTop = element("chat-log").scrollHeight;
    }
    const notes = [`用时 ${result.elapsed_ms} ms`];
    if (result.multimodal) notes.push("图片已送入模型");
    else if (result.fallback) notes.push("模型不支持图片，已回退为文字标记");
    if (audio && result.transcript) notes.push("语音已转写");
    feedback("chat-feedback", notes.join(" · "));
  } catch (error) {
    pending.classList.remove("pending");
    pending.dataset.error = "true";
    pending.replaceChildren();
    const errorBody = document.createElement("span");
    errorBody.textContent = error.message;
    pending.append(errorBody);
    if (error.status === 401) await refresh();
  } finally {
    chatBusy = false;
    element("chat-send").disabled = !(savedSettings?.model_base_url && savedSettings.model_name);
    element("chat-attach").disabled = false;
    await refresh();
  }
});

element("chat-attach").addEventListener("click", () => element("chat-file").click());

element("chat-file").addEventListener("change", async (event) => {
  const files = [...event.target.files];
  element("chat-file").value = "";
  if (!files.length) return;
  feedback("chat-feedback");
  const accepted = ["image/jpeg", "image/png", "image/webp", "image/gif"];
  for (const file of files) {
    if (pendingImages.length >= MAX_CHAT_IMAGES) {
      feedback("chat-feedback", `一次最多发送 ${MAX_CHAT_IMAGES} 张图片。`, true);
      break;
    }
    if (!accepted.includes(file.type)) {
      feedback("chat-feedback", "仅支持 JPG、PNG、WebP、GIF 图片。", true);
      continue;
    }
    if (file.size > MAX_IMAGE_BYTES) {
      feedback("chat-feedback", "单张图片不能超过 5 MB。", true);
      continue;
    }
    try {
      pendingImages.push({ dataUrl: await readFileAsDataURL(file), name: file.name });
    } catch {
      feedback("chat-feedback", "读取图片失败，请重试。", true);
    }
  }
  renderTray();
});

element("chat-mic").addEventListener("click", () => {
  if (recorder && recorder.state === "recording") stopRecording();
  else if (!element("chat-mic").disabled) startRecording();
});

element("chat-reset").addEventListener("click", async () => {
  try {
    stopRecording(true);
    clearAttachments();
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
