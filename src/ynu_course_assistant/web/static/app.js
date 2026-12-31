/* ============================================================================
   YNU Course Assistant — Client Application (Zero-Build Vanilla ES Module)
   Strict DOM construction (textContent only), native <dialog>, SSE live sync.
   ============================================================================ */

const STORAGE_PREFLIGHT_ACK = "ynu_preflight_ack";
const STORAGE_SOUND_ENABLED = "ynu_sound_enabled";
const STORAGE_COLOR_SCHEME = "color-scheme";
const STORAGE_NOTIFY_ENABLED = "ynu_desktop_notify";
const BASE_DOCUMENT_TITLE = "云南大学本科生选课助手";

const COURSE_TYPE_LABELS = {
  TJKC: "推荐课程",
  FANKC: "主修课程",
  FAWKC: "跨专业课程",
  XGXK: "通识素选",
  TYKC: "体育课程",
};

const WATCH_STATUS_META = {
  WATCHING: { label: "监控中", pillClass: "pill-amber" },
  CONFIRMED: { label: "已抢到并保留", pillClass: "pill-emerald" },
  RETIRED_BY_CONFLICT: { label: "同组已停", pillClass: "pill-slate" },
  BLOCKED: { label: "不可选", pillClass: "pill-rose" },
  STALE_BATCH: { label: "旧批次", pillClass: "pill-slate" },
  REMOVED: { label: "已移除", pillClass: "pill-slate" },
};

const MONITOR_STATE_META = {
  IDLE: { label: "空闲", pillClass: "pill-slate" },
  RUNNING: { label: "监控中", pillClass: "pill-amber" },
  WAITING_WINDOW: { label: "待机等开抢", pillClass: "pill-indigo" },
  WAITING_UPSTREAM: { label: "教务波动·自动重连", pillClass: "pill-amber" },
  PAUSED_AUTH_EXPIRED: { label: "会话过期暂停", pillClass: "pill-rose" },
  PAUSED_RATE_LIMITED: { label: "限流保护暂停", pillClass: "pill-rose" },
  PAUSED_MANUAL: { label: "手动暂停", pillClass: "pill-slate" },
};

const SESSION_STATE_META = {
  ACTIVE: { label: "在线", pillClass: "pill-emerald" },
  EXPIRED: { label: "会话过期", pillClass: "pill-rose" },
  LOGGED_OUT: { label: "未登录", pillClass: "pill-slate" },
};

const NETWORK_EXPOSURE_META = {
  local: { label: "仅本机 127.0.0.1", pillClass: "pill-emerald" },
  lan: { label: "局域网 PIN 模式", pillClass: "pill-amber" },
  lan_readonly: { label: "局域网只读模式", pillClass: "pill-indigo" },
};

const state = {
  stage: "preflight", // "preflight" | "login" | "workbench"
  lanAuth: {
    lan_enabled: false,
    lan_readonly: false,
    is_loopback: true,
    authenticated: true,
  },
  preflight: null,
  runtimeInfo: null,
  session: null,
  monitor: null,
  settings: {
    poll_interval_min_sec: 10,
    poll_interval_max_sec: 18,
    min_request_gap_sec: 2,
    heartbeat_interval_sec: 60,
    max_requests_per_minute: 20,
    max_active_watch_items: 12,
  },
  watchItems: [],
  logs: [],
  logLevel: "ALL",
  search: {
    courseType: "TJKC",
    keyword: "",
    page: 0,
    pageSize: 50,
    totalCount: 0,
    rawRowCount: 0,
    items: [],
    hasSearched: false,
    onlyAvailable: false,
    hideConflict: false,
    hideWatched: false,
    sortBy: "default",
  },
  selectedCourses: [],
  totalCredits: 0,
  timetable: { arranged: [], unarranged: [] },
  selectedLoaded: false,
  selectedLoading: false,
  selectedReloadPending: false,
  selectedSeq: 0,
  selectedActiveSeq: 0,
  searchSeq: 0,
  mockState: null,
  loginChallengeId: "",
  reloginChallengeId: "",
  captchaLoading: { login: false, relogin: false },
  pendingWatchCourse: null,
  editingWatchItem: null,
  activeTab: "search",
  activateTabFn: null,
  soundEnabled: loadSoundPreference(),
  notifyEnabled: loadNotifyPreference(),
  eventSource: null,
  pinCountdownTimer: null,
  countdownTimer: null,
  preflightAutoWatch: {
    active: false,
    intervalSec: 30,
    nextCheckAtMs: null,
    timer: null,
    checking: false,
  },
  logsRefreshTimer: null,
  selectedRefreshTimer: null,
  mockBatchCounter: 3,
};

/* ==================== HELPERS ==================== */

function $(id) {
  return document.getElementById(id);
}

function clearNode(node) {
  node.replaceChildren();
}

function createEl(tag, options = {}, ...children) {
  const node = document.createElement(tag);
  if (options.className) node.className = options.className;
  if (options.text !== undefined && options.text !== null) {
    node.textContent = String(options.text);
  }
  if (options.attrs) {
    for (const [key, value] of Object.entries(options.attrs)) {
      if (value !== undefined && value !== null) {
        node.setAttribute(key, String(value));
      }
    }
  }
  if (options.dataset) {
    for (const [key, value] of Object.entries(options.dataset)) {
      if (value !== undefined && value !== null) {
        node.dataset[key] = String(value);
      }
    }
  }
  if (options.disabled !== undefined) node.disabled = Boolean(options.disabled);
  if (options.type) node.type = options.type;
  if (options.onClick) node.addEventListener("click", options.onClick);
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (typeof child === "string" || typeof child === "number") {
      node.appendChild(document.createTextNode(String(child)));
    } else {
      node.appendChild(child);
    }
  }
  return node;
}

function loadSoundPreference() {
  try {
    const saved = localStorage.getItem(STORAGE_SOUND_ENABLED);
    if (saved === "0") return false;
  } catch {
    // Ignore storage errors in restricted browsing modes.
  }
  return true;
}

function saveSoundPreference(enabled) {
  try {
    localStorage.setItem(STORAGE_SOUND_ENABLED, enabled ? "1" : "0");
  } catch {
    // Ignore storage errors.
  }
}

function loadNotifyPreference() {
  try {
    return localStorage.getItem(STORAGE_NOTIFY_ENABLED) === "1";
  } catch {
    return false;
  }
}

function saveNotifyPreference(enabled) {
  try {
    localStorage.setItem(STORAGE_NOTIFY_ENABLED, enabled ? "1" : "0");
  } catch {
    // Ignore storage errors.
  }
}

function getStoredTheme() {
  try {
    const saved = localStorage.getItem(STORAGE_COLOR_SCHEME);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Ignore storage errors.
  }
  return "system";
}

function updateSystemThemeLabel() {
  const label = $("theme-system-label");
  if (!label) return;
  const isSystemDark =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  label.textContent = isSystemDark ? "跟随系统（深色）" : "跟随系统（浅色）";
}

function applyTheme(mode, { persist = true } = {}) {
  const normalized = mode === "light" || mode === "dark" ? mode : "system";
  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.content = normalized === "system" ? "light dark" : normalized;
  }
  if (normalized === "system") {
    delete document.documentElement.dataset.theme;
  } else {
    document.documentElement.dataset.theme = normalized;
  }

  if (persist) {
    try {
      if (normalized === "system") {
        localStorage.removeItem(STORAGE_COLOR_SCHEME);
      } else {
        localStorage.setItem(STORAGE_COLOR_SCHEME, normalized);
      }
    } catch {
      // Theme still applies to current view even if storage is unavailable.
    }
  }

  const radioId =
    normalized === "light"
      ? "theme-radio-light"
      : normalized === "dark"
        ? "theme-radio-dark"
        : "theme-radio-system";
  const radio = $(radioId);
  if (radio) radio.checked = true;
  updateSystemThemeLabel();
}

function setupThemeControls() {
  applyTheme(getStoredTheme(), { persist: false });

  for (const radio of document.querySelectorAll('input[name="theme_mode"]')) {
    radio.addEventListener("change", () => {
      if (radio.checked) {
        applyTheme(radio.value, { persist: true });
      }
    });
  }

  if (typeof window.matchMedia === "function") {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    // Update the system option label only; never delete a pinned user preference.
    mq.addEventListener("change", () => updateSystemThemeLabel());
  }

  window.addEventListener("storage", (event) => {
    if (event.key === STORAGE_COLOR_SCHEME) {
      applyTheme(getStoredTheme(), { persist: false });
    }
  });
}

function updateNotifyButton() {
  const btn = $("settings-notify-btn");
  const hint = $("settings-notify-hint");
  if (!btn || !hint) return;

  if (!("Notification" in window)) {
    btn.textContent = "浏览器不支持";
    btn.disabled = true;
    btn.setAttribute("aria-pressed", "false");
    hint.textContent = "当前浏览器环境不支持桌面通知 API。";
    return;
  }

  if (Notification.permission === "denied") {
    btn.textContent = "已被浏览器拦截";
    btn.disabled = false;
    btn.setAttribute("aria-pressed", "false");
    hint.textContent = "请在浏览器地址栏站点权限中允许通知后再开启。";
    return;
  }

  const active = Boolean(state.notifyEnabled && Notification.permission === "granted");
  btn.disabled = false;
  btn.setAttribute("aria-pressed", String(active));
  btn.textContent = active ? "已开启" : "已关闭";
  hint.textContent = active
    ? "抢到课程、会话过期或限流暂停时将弹出系统桌面通知。"
    : "开启后，在后台运行抢课时可收到系统桌面弹窗提醒。";
}

async function toggleDesktopNotifications() {
  if (!("Notification" in window)) {
    showToast("当前浏览器不支持桌面通知。", "warn");
    return;
  }

  if (state.notifyEnabled && Notification.permission === "granted") {
    state.notifyEnabled = false;
    saveNotifyPreference(false);
    updateNotifyButton();
    showToast("已关闭桌面弹窗通知。", "info", 2400);
    return;
  }

  if (Notification.permission === "denied") {
    showToast("浏览器已拒绝通知权限，请在站点设置中手动允许。", "warn", 4500);
    updateNotifyButton();
    return;
  }

  let permission = Notification.permission;
  if (permission === "default") {
    try {
      permission = await Notification.requestPermission();
    } catch {
      permission = "denied";
    }
  }

  if (permission === "granted") {
    state.notifyEnabled = true;
    saveNotifyPreference(true);
    updateNotifyButton();
    showToast("桌面弹窗通知已开启。", "success", 2800);
  } else {
    state.notifyEnabled = false;
    saveNotifyPreference(false);
    updateNotifyButton();
    showToast("未获得通知权限，已保持关闭。", "warn", 3200);
  }
}

function sendDesktopNotification(title, body, tag) {
  if (!state.notifyEnabled || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  try {
    new Notification(title, { body, tag });
  } catch {
    // Ignore notification errors on restricted environments.
  }
}

function formatDurationCompact(totalSec) {
  const sec = Math.max(0, Math.ceil(Number(totalSec) || 0));
  if (sec < 60) return `${sec}s`;
  const hours = Math.floor(sec / 3600);
  const mins = Math.floor((sec % 3600) / 60);
  const rem = sec % 60;
  const pad = (n) => String(n).padStart(2, "0");
  if (hours > 0) return `${hours}:${pad(mins)}:${pad(rem)}`;
  return `${pad(mins)}:${pad(rem)}`;
}

function updateDocumentTitle() {
  if (state.stage === "preflight") {
    if (state.preflightAutoWatch.active) {
      document.title = `[⏳守候开网] ${BASE_DOCUMENT_TITLE}`;
    } else if (state.preflight && state.preflight.ready_for_login) {
      document.title = `[🟢入口就绪] ${BASE_DOCUMENT_TITLE}`;
    } else {
      document.title = BASE_DOCUMENT_TITLE;
    }
    return;
  }

  if (state.stage !== "workbench") {
    document.title = BASE_DOCUMENT_TITLE;
    return;
  }

  const sessionState = state.session ? state.session.state : "LOGGED_OUT";
  const monState = state.monitor ? state.monitor.state : "IDLE";
  const activeCount = state.monitor ? Number(state.monitor.active_watch_count || 0) : 0;
  const confirmedCount = state.monitor
    ? Number(state.monitor.confirmed_count || 0)
    : state.watchItems.filter((item) => item.status === "CONFIRMED").length;

  if (sessionState === "EXPIRED" || monState === "PAUSED_AUTH_EXPIRED") {
    document.title = `[⚠️需验证码] ${BASE_DOCUMENT_TITLE}`;
  } else if (monState === "PAUSED_RATE_LIMITED") {
    document.title = `[⏸限流保护] ${BASE_DOCUMENT_TITLE}`;
  } else if (monState === "WAITING_WINDOW") {
    document.title = `[⏳待机等开抢] ${BASE_DOCUMENT_TITLE}`;
  } else if (monState === "WAITING_UPSTREAM") {
    document.title = `[🔄教务重连中] ${BASE_DOCUMENT_TITLE}`;
  } else if (monState === "RUNNING" && confirmedCount > 0) {
    document.title = `[✅已抢${confirmedCount}门·监控中] ${BASE_DOCUMENT_TITLE}`;
  } else if (monState === "RUNNING") {
    document.title = `[监控中 ${activeCount}门] ${BASE_DOCUMENT_TITLE}`;
  } else if (confirmedCount > 0) {
    document.title = `[✅已抢${confirmedCount}门] ${BASE_DOCUMENT_TITLE}`;
  } else {
    document.title = BASE_DOCUMENT_TITLE;
  }
}

function createSeatMeter(remain, capacity) {
  const cap = Number(capacity);
  const rem = Number(remain);
  if (!Number.isFinite(cap) || cap <= 0) return null;
  const clampedRemain = Math.max(0, Math.min(cap, Number.isFinite(rem) ? rem : 0));
  const ratio = clampedRemain / cap;
  let cls = "seat-meter seat-meter-open";
  if (clampedRemain <= 0) {
    cls = "seat-meter seat-meter-full";
  } else if (ratio <= 0.15) {
    cls = "seat-meter seat-meter-low";
  }
  return createEl("progress", {
    className: cls,
    attrs: {
      value: String(clampedRemain),
      max: String(cap),
      "aria-label": `当前余量 ${clampedRemain} / 容量 ${cap}`,
    },
  });
}

function isPreflightAcknowledged() {
  try {
    return sessionStorage.getItem(STORAGE_PREFLIGHT_ACK) === "1";
  } catch {
    return false;
  }
}

function setPreflightAcknowledged() {
  try {
    sessionStorage.setItem(STORAGE_PREFLIGHT_ACK, "1");
  } catch {
    // Ignore storage errors.
  }
}

function isReadOnlyRemote() {
  return Boolean(state.lanAuth.lan_readonly && !state.lanAuth.is_loopback);
}

function formatClockTime(isoStr) {
  if (!isoStr) return "—";
  const date = new Date(isoStr);
  if (Number.isNaN(date.getTime())) return isoStr;
  return date.toLocaleTimeString("zh-CN", {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function formatDateTime(isoStr) {
  if (!isoStr) return "—";
  const date = new Date(isoStr);
  if (Number.isNaN(date.getTime())) return isoStr;
  return date.toLocaleString("zh-CN", {
    hour12: false,
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function playBeep(kind) {
  if (!state.soundEnabled) return;
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const now = ctx.currentTime;

    const notes =
      kind === "confirmed"
        ? [
            { freq: 587.33, start: 0, dur: 0.14 },
            { freq: 880.0, start: 0.16, dur: 0.24 },
          ]
        : [
            { freq: 440.0, start: 0, dur: 0.16 },
            { freq: 349.23, start: 0.2, dur: 0.22 },
          ];

    for (const note of notes) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = kind === "confirmed" ? "triangle" : "sine";
      osc.frequency.setValueAtTime(note.freq, now + note.start);
      gain.gain.setValueAtTime(0.001, now + note.start);
      gain.gain.exponentialRampToValueAtTime(0.12, now + note.start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + note.start + note.dur);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + note.start);
      osc.stop(now + note.start + note.dur + 0.02);
    }
    window.setTimeout(() => {
      ctx.close().catch(() => {});
    }, 800);
  } catch {
    // Ignore Web Audio autoplay or unsupported context errors.
  }
}

function showToast(message, variant = "info", durationMs = 4500) {
  const region = $("toast-region");
  const item = createEl("div", {
    className: `toast-item toast-${variant}`,
  });
  const textNode = createEl("span", { text: message });
  const closeBtn = createEl("button", {
    type: "button",
    className: "btn btn-ghost btn-xs",
    text: "×",
    attrs: { "aria-label": "关闭通知" },
    onClick: () => item.remove(),
  });
  item.append(textNode, closeBtn);
  region.appendChild(item);

  if (durationMs > 0) {
    window.setTimeout(() => {
      if (item.isConnected) item.remove();
    }, durationMs);
  }
}

function showInlineNotice(elementId, message) {
  const node = $(elementId);
  if (!node) return;
  if (!message) {
    node.hidden = true;
    node.textContent = "";
    return;
  }
  node.textContent = message;
  node.hidden = false;
}

class ApiError extends Error {
  constructor(status, message, headers, data) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.headers = headers;
    this.data = data;
  }
}

function extractErrorDetail(data, fallback) {
  if (!data) return fallback;
  if (typeof data.detail === "string" && data.detail.trim()) {
    return data.detail.trim();
  }
  if (Array.isArray(data.detail) && data.detail.length > 0) {
    const first = data.detail[0];
    if (first && typeof first.msg === "string") {
      return `输入校验失败：${first.msg}`;
    }
  }
  return fallback;
}

async function apiFetch(url, options = {}) {
  const { method = "GET", body, handle401 = true } = options;
  const headers = { Accept: "application/json" };
  let encodedBody;
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    encodedBody = JSON.stringify(body);
  }

  let resp;
  try {
    resp = await fetch(url, {
      method,
      headers,
      body: encodedBody,
      credentials: "same-origin",
    });
  } catch {
    throw new ApiError(0, "无法连接本地助手服务，请确认 ynu-assist 仍在运行", null, null);
  }

  let data = null;
  const contentType = resp.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
  }

  if (!resp.ok) {
    const msg = extractErrorDetail(data, `请求失败（HTTP ${resp.status}）`);
    const err = new ApiError(resp.status, msg, resp.headers, data);

    if (handle401 && resp.status === 401) {
      if (data && data.detail === "LAN PIN authentication required") {
        state.lanAuth.authenticated = false;
        disconnectSse();
        openLanPinDialog();
      } else if (state.stage === "workbench") {
        triggerAuthExpiredUi(msg);
      }
    }
    throw err;
  }

  return data;
}

/* ==================== DIALOG UTILITIES (MODERN WEB GUIDANCE) ==================== */

function setupDialogEnhancements() {
  const allDialogs = document.querySelectorAll("dialog");
  for (const dialog of allDialogs) {
    dialog.addEventListener("close", () => {
      // Prevent stale returnValue leaking across subsequent closes.
      dialog.returnValue = "";
    });
  }

  // Keep LAN PIN modal strictly locked until PIN is verified.
  const pinDialog = $("lan-pin-dialog");
  pinDialog.addEventListener("cancel", (event) => {
    if (state.lanAuth.lan_enabled && !state.lanAuth.authenticated) {
      event.preventDefault();
    }
  });

  // Clear pending/editing watch item when watch dialog closes.
  const watchAddDialog = $("watch-add-dialog");
  watchAddDialog.addEventListener("close", () => {
    state.pendingWatchCourse = null;
    state.editingWatchItem = null;
  });

  // Clear password input whenever re-login dialog closes.
  const reloginDialog = $("relogin-dialog");
  reloginDialog.addEventListener("close", () => {
    $("relogin-password").value = "";
    $("relogin-captcha").value = "";
    resetPasswordToggle("relogin-password", "relogin-toggle-password-btn");
  });

  // Light-dismiss fallback for browsers without native <dialog closedby="any"> (e.g. Safari).
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutside = (event, dialog) => {
      const rect = dialog.getBoundingClientRect();
      return (
        event.clientX < rect.left ||
        event.clientX > rect.right ||
        event.clientY < rect.top ||
        event.clientY > rect.bottom
      );
    };
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dialog.addEventListener("pointerdown", (event) => {
        pressedOutside = isOutside(event, dialog);
      });
      dialog.addEventListener("pointerup", (event) => {
        if (pressedOutside && isOutside(event, dialog)) {
          dialog.close();
        }
        pressedOutside = false;
      });
    }
  }
}

function bindPasswordToggle(inputId, buttonId) {
  const input = $(inputId);
  const btn = $(buttonId);
  btn.addEventListener("click", () => {
    const showing = input.type === "text";
    input.type = showing ? "password" : "text";
    btn.setAttribute("aria-pressed", String(!showing));
    btn.textContent = showing ? "显示密码" : "隐藏密码";
  });
}

function resetPasswordToggle(inputId, buttonId) {
  const input = $(inputId);
  const btn = $(buttonId);
  input.type = "password";
  btn.setAttribute("aria-pressed", "false");
  btn.textContent = "显示密码";
}

/* ==================== STAGE 0: LAN PIN & READONLY ==================== */

function applyReadOnlyUiState() {
  const ro = isReadOnlyRemote();
  $("lan-readonly-banner").hidden = !ro;
  $("login-readonly-note").hidden = !ro;

  // Login form controls
  for (const id of [
    "login-student-code",
    "login-password",
    "login-toggle-password-btn",
    "login-captcha",
    "login-captcha-img-btn",
    "login-captcha-refresh-btn",
    "login-submit-btn",
  ]) {
    const el = $(id);
    if (el) el.disabled = ro;
  }

  // Workbench write controls (Settings remains openable for local theme/notification prefs)
  for (const id of [
    "batch-select",
    "logout-btn",
    "banner-relogin-btn",
  ]) {
    const el = $(id);
    if (el) el.disabled = ro;
  }

  updateMockToolbarVisibility();
  renderMonitorBar();
  renderSearchTable();
  renderWatchTable();
}

function openLanPinDialog() {
  const dialog = $("lan-pin-dialog");
  $("lan-pin-input").value = "";
  if (!state.pinCountdownTimer) {
    showInlineNotice("lan-pin-error", "");
    const submitBtn = $("lan-pin-submit-btn");
    submitBtn.disabled = false;
    submitBtn.textContent = "验证 PIN 并进入";
  }
  if (!dialog.open) {
    dialog.showModal();
  }
}

function startPinLockoutCountdown(seconds) {
  if (state.pinCountdownTimer) {
    window.clearInterval(state.pinCountdownTimer);
    state.pinCountdownTimer = null;
  }
  const submitBtn = $("lan-pin-submit-btn");
  let remaining = Math.max(1, Math.ceil(seconds));

  const update = () => {
    if (remaining <= 0) {
      window.clearInterval(state.pinCountdownTimer);
      state.pinCountdownTimer = null;
      submitBtn.disabled = false;
      submitBtn.textContent = "验证 PIN 并进入";
      showInlineNotice("lan-pin-error", "冷却结束，请重新输入 6 位数字 PIN 码。");
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = `已锁定（${remaining}s 后重试）`;
    showInlineNotice("lan-pin-error", `PIN 验证失败次数过多，请等待 ${remaining} 秒后再试。`);
    remaining -= 1;
  };

  update();
  state.pinCountdownTimer = window.setInterval(update, 1000);
}

async function handleLanPinSubmit(event) {
  event.preventDefault();
  if (state.pinCountdownTimer) return;
  const input = $("lan-pin-input");
  const submitBtn = $("lan-pin-submit-btn");
  const pin = input.value.trim();

  if (!/^[0-9]{6}$/.test(pin)) {
    showInlineNotice("lan-pin-error", "请输入电脑终端显示的 6 位纯数字 PIN 码。");
    input.focus();
    return;
  }

  submitBtn.disabled = true;
  submitBtn.textContent = "验证中…";
  showInlineNotice("lan-pin-error", "");

  try {
    const resp = await apiFetch("/api/lan-auth", {
      method: "POST",
      body: { pin },
      handle401: false,
    });
    state.lanAuth.authenticated = Boolean(resp.authenticated);
    state.lanAuth.lan_readonly = Boolean(resp.lan_readonly);
    input.value = "";
    if (state.pinCountdownTimer) {
      window.clearInterval(state.pinCountdownTimer);
      state.pinCountdownTimer = null;
    }
    submitBtn.disabled = false;
    submitBtn.textContent = "验证 PIN 并进入";
    $("lan-pin-dialog").close();
    applyReadOnlyUiState();
    await proceedAfterLanAuth();
  } catch (err) {
    if (err instanceof ApiError && err.status === 429) {
      const retryHeader = err.headers ? Number(err.headers.get("Retry-After")) : NaN;
      const fallbackMatch = err.message.match(/(\d+)\s*秒/);
      const waitSec = Number.isFinite(retryHeader) && retryHeader > 0
        ? retryHeader
        : fallbackMatch
          ? Number(fallbackMatch[1])
          : 60;
      startPinLockoutCountdown(waitSec);
      return;
    }
    showInlineNotice("lan-pin-error", err.message || "PIN 验证失败");
    submitBtn.disabled = false;
    submitBtn.textContent = "验证 PIN 并进入";
    input.select();
  }
}

/* ==================== VIEW SWITCHING ==================== */

function switchStage(targetStage) {
  state.stage = targetStage;
  $("preflight-view").hidden = targetStage !== "preflight";
  $("login-view").hidden = targetStage !== "login";
  $("workbench-view").hidden = targetStage !== "workbench";

  if (targetStage !== "workbench") {
    $("auth-expired-banner").hidden = true;
    stopCountdownTimer();
  }
  if (targetStage !== "preflight") {
    stopPreflightAutoWatch();
  }
  updateDocumentTitle();
}

/* ==================== STAGE 1: PREFLIGHT ==================== */

async function loadPreflight() {
  const recheckBtn = $("preflight-recheck-btn");
  const enterBtn = $("preflight-enter-btn");
  recheckBtn.disabled = true;
  enterBtn.disabled = true;
  $("preflight-loading").hidden = false;
  $("preflight-body").hidden = true;
  showInlineNotice("preflight-error", "");

  try {
    const report = await apiFetch("/api/preflight");
    state.preflight = report;
    renderPreflight(report);
    return report;
  } catch (err) {
    showInlineNotice("preflight-error", err.message || "设备与网络体检请求失败");
    $("preflight-gate-hint").textContent = "体检请求异常，请确认后端服务状态后点击「重新检测」。";
    return null;
  } finally {
    $("preflight-loading").hidden = true;
    recheckBtn.disabled = false;
  }
}

function renderPreflight(report) {
  $("preflight-body").hidden = false;

  const isMock = report.mode === "mock";
  const modeBadge = $("preflight-mode-badge");
  modeBadge.textContent = isMock ? "本地模拟 (--mock)" : "真实教务系统";
  modeBadge.className = `pill ${isMock ? "pill-indigo" : "pill-slate"}`;

  const loginModeBadge = $("login-mode-badge");
  loginModeBadge.textContent = isMock ? "离线模拟模式" : "真实教务系统";
  loginModeBadge.className = `pill ${isMock ? "pill-indigo" : "pill-slate"}`;
  $("login-mock-hint").hidden = !isMock;
  $("wb-mode-badge").hidden = !isMock;

  const reachBadge = $("pf-reach-badge");
  if (report.ready_for_login) {
    reachBadge.textContent = "教务连通";
    reachBadge.className = "pill pill-emerald";
  } else if (report.reachable) {
    reachBadge.textContent = "响应异常";
    reachBadge.className = "pill pill-amber";
  } else {
    reachBadge.textContent = "不可达";
    reachBadge.className = "pill pill-rose";
  }

  $("pf-target-url").textContent = report.target_base_url || "—";
  $("pf-http-status").textContent =
    report.http_status !== null && report.http_status !== undefined
      ? `HTTP ${report.http_status}`
      : "无响应";
  $("pf-latency").textContent = `${Number(report.latency_ms || 0).toFixed(1)} ms`;
  const offset = Number(report.clock_offset_ms || 0);
  $("pf-clock-offset").textContent = `${offset >= 0 ? "+" : ""}${offset} ms`;
  $("pf-local-time").textContent = report.local_time_iso || "—";
  $("pf-detail").textContent = report.detail || "";

  const exposureMeta = NETWORK_EXPOSURE_META[report.network_exposure] || {
    label: report.network_exposure,
    pillClass: "pill-slate",
  };
  const exposureBadge = $("pf-network-exposure");
  exposureBadge.textContent = exposureMeta.label;
  exposureBadge.className = `pill ${exposureMeta.pillClass}`;

  $("pf-os-badge").textContent = report.os_name || "Unknown";
  $("pf-os-info").textContent = `${report.os_name || ""} ${report.os_version || ""}`.trim() || "—";
  $("pf-python-version").textContent = report.python_version || "—";
  $("pf-keep-awake-tip").textContent = report.keep_awake_tip || "";

  const cmdRow = $("pf-keep-awake-cmd-row");
  if (report.keep_awake_command) {
    $("pf-keep-awake-cmd").textContent = report.keep_awake_command;
    cmdRow.hidden = false;
  } else {
    cmdRow.hidden = true;
  }

  const warningsList = $("pf-warnings-list");
  clearNode(warningsList);
  for (const warning of report.warnings || []) {
    warningsList.appendChild(createEl("li", { text: warning }));
  }

  const enterBtn = $("preflight-enter-btn");
  const hint = $("preflight-gate-hint");
  const autoBar = $("preflight-autowatch-bar");
  const wasAutoWatching = state.preflightAutoWatch.active;

  if (report.ready_for_login) {
    enterBtn.disabled = false;
    hint.textContent = "网络与本机环境已就绪，请确认已阅读防休眠与防互踢提示后进入系统。";
    if (autoBar) autoBar.hidden = true;
    if (wasAutoWatching) {
      stopPreflightAutoWatch();
      const wantAlert = $("pf-autowatch-alert")?.checked !== false;
      if (wantAlert) {
        playBeep("confirmed");
        sendDesktopNotification(
          "教务选课入口已开放！",
          "体检已连通，请立即进入系统输入验证码登录。",
          "ynu-portal-opened",
        );
      }
      showToast("教务选课入口已恢复开放！请立即点击进入登录。", "success", 9000);
    }
  } else {
    enterBtn.disabled = true;
    hint.textContent = "当前教务入口不可达或未开放，可开启下方「自动守候开网」低频等待，或检查校园网 / YNU VPN 后重试。";
    if (autoBar) autoBar.hidden = false;
  }

  updatePreflightAutoWatchUi();
  updateMockToolbarVisibility();
  updateDocumentTitle();
}

function updatePreflightAutoWatchUi() {
  const btn = $("pf-autowatch-btn");
  const badge = $("pf-autowatch-countdown");
  if (!btn || !badge) return;
  const aw = state.preflightAutoWatch;
  btn.setAttribute("aria-pressed", String(aw.active));
  if (!aw.active) {
    btn.textContent = "开启自动守候开网";
    btn.className = "btn btn-primary btn-sm";
    badge.hidden = true;
    return;
  }
  btn.textContent = "停止自动守候";
  btn.className = "btn btn-secondary btn-sm";
  if (aw.checking) {
    badge.textContent = "检测中…";
  } else if (aw.nextCheckAtMs) {
    const remSec = Math.max(1, Math.ceil((aw.nextCheckAtMs - Date.now()) / 1000));
    badge.textContent = `下次检测 ${remSec}s`;
  }
  badge.hidden = false;
}

function stopPreflightAutoWatch() {
  const aw = state.preflightAutoWatch;
  aw.active = false;
  aw.nextCheckAtMs = null;
  aw.checking = false;
  if (aw.timer) {
    window.clearInterval(aw.timer);
    aw.timer = null;
  }
  updatePreflightAutoWatchUi();
  updateDocumentTitle();
}

async function tickPreflightAutoWatch() {
  const aw = state.preflightAutoWatch;
  if (!aw.active || aw.checking || state.stage !== "preflight") return;
  if (aw.nextCheckAtMs && Date.now() < aw.nextCheckAtMs) {
    updatePreflightAutoWatchUi();
    return;
  }
  aw.checking = true;
  updatePreflightAutoWatchUi();
  try {
    await loadPreflight();
  } finally {
    aw.checking = false;
    if (aw.active) {
      aw.nextCheckAtMs = Date.now() + aw.intervalSec * 1000;
    }
    updatePreflightAutoWatchUi();
  }
}

function togglePreflightAutoWatch() {
  const aw = state.preflightAutoWatch;
  if (aw.active) {
    stopPreflightAutoWatch();
    showToast("已停止自动守候开网。", "info", 2400);
    return;
  }
  aw.active = true;
  aw.checking = false;
  aw.nextCheckAtMs = Date.now() + aw.intervalSec * 1000;
  if (aw.timer) window.clearInterval(aw.timer);
  aw.timer = window.setInterval(() => {
    tickPreflightAutoWatch();
  }, 1000);
  updatePreflightAutoWatchUi();
  updateDocumentTitle();
  showToast(`已开启自动守候：每 ${aw.intervalSec} 秒低频检测教务入口是否开放。`, "info", 3500);
}

async function copyTextSafe(text, successMsg) {
  if (!text) return false;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const area = document.createElement("textarea");
      area.value = text;
      area.setAttribute("readonly", "");
      area.className = "sr-only";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    if (successMsg) showToast(successMsg, "success", 2500);
    return true;
  } catch {
    showToast("复制失败，请手动选中复制", "warn");
    return false;
  }
}

async function loadRuntimeInfo() {
  try {
    const info = await apiFetch("/api/runtime/info", { handle401: false });
    state.runtimeInfo = info;
    renderRuntimeInfo();
    return info;
  } catch {
    return null;
  }
}

function renderRuntimeInfo() {
  const info = state.runtimeInfo;
  if (!info) return;

  const isMock = info.mode === "mock";
  const canSwitch = Boolean(info.can_switch_mode);
  const canShutdown = Boolean(info.can_shutdown);

  const modeBar = $("mode-switch-bar");
  if (modeBar) modeBar.hidden = !canSwitch;
  const realBtn = $("mode-real-btn");
  const mockBtn = $("mode-mock-btn");
  if (realBtn) realBtn.setAttribute("aria-pressed", String(!isMock));
  if (mockBtn) mockBtn.setAttribute("aria-pressed", String(isMock));

  const wbModeBtn = $("wb-mode-switch-btn");
  if (wbModeBtn) {
    wbModeBtn.hidden = !canSwitch;
    wbModeBtn.textContent = isMock ? "切回真实教务" : "切到模拟体验";
  }

  for (const id of ["pf-shutdown-btn", "wb-shutdown-btn"]) {
    const btn = $(id);
    if (btn) btn.hidden = !canShutdown;
  }

  const ka = info.keep_awake;
  if (ka) {
    const kaPill = $("pf-keep-awake-auto-pill");
    const kaDetail = $("pf-keep-awake-auto-detail");
    const kaToggle = $("pf-keep-awake-toggle-btn");
    const wbKaBtn = $("wb-keep-awake-btn");

    if (kaPill) {
      if (ka.active) {
        kaPill.textContent = "已自动开启";
        kaPill.className = "pill pill-emerald";
      } else if (ka.supported) {
        kaPill.textContent = "未开启";
        kaPill.className = "pill pill-slate";
      } else {
        kaPill.textContent = "需手动设置";
        kaPill.className = "pill pill-amber";
      }
    }
    if (kaDetail) kaDetail.textContent = ka.detail || "";
    if (kaToggle) {
      kaToggle.hidden = !(info.is_loopback && ka.supported);
      kaToggle.textContent = ka.active ? "暂时关闭" : "开启防休眠";
    }
    if (wbKaBtn) {
      wbKaBtn.hidden = !(info.is_loopback && ka.supported);
      wbKaBtn.setAttribute("aria-pressed", String(Boolean(ka.active)));
      wbKaBtn.textContent = ka.active ? "防休眠：开" : "防休眠：关";
    }
  }

  $("device-local-url").textContent = info.local_url || "http://127.0.0.1:8765";
  const lanRow = $("device-lan-row");
  const pinBox = $("device-pin-box");
  const localTip = $("device-local-only-tip");
  if (info.lan_enabled && info.lan_url) {
    if (lanRow) lanRow.hidden = false;
    $("device-lan-url").textContent = info.lan_url;
    if (localTip) localTip.hidden = true;
    if (info.lan_pin) {
      if (pinBox) pinBox.hidden = false;
      $("device-lan-pin").textContent = info.lan_pin;
    } else if (pinBox) {
      pinBox.hidden = true;
    }
  } else {
    if (lanRow) lanRow.hidden = true;
    if (pinBox) pinBox.hidden = true;
    if (localTip) localTip.hidden = false;
  }
}

async function handleSwitchMode(targetMock) {
  if (!state.runtimeInfo || !state.runtimeInfo.can_switch_mode) return;
  const currentMock = state.runtimeInfo.mode === "mock";
  if (targetMock === currentMock) return;

  const realBtn = $("mode-real-btn");
  const mockBtn = $("mode-mock-btn");
  const wbBtn = $("wb-mode-switch-btn");
  if (realBtn) realBtn.disabled = true;
  if (mockBtn) mockBtn.disabled = true;
  if (wbBtn) wbBtn.disabled = true;

  try {
    const updated = await apiFetch("/api/runtime/mode", {
      method: "POST",
      body: { mock: Boolean(targetMock) },
    });
    state.runtimeInfo = updated;
    renderRuntimeInfo();
    clearWorkbenchSessionData();
    switchStage("preflight");
    await loadPreflight();
    showToast(
      targetMock
        ? "已切换至离线模拟体验模式！点击下方进入后，输入任意学号密码与验证码 1234 即可试玩。"
        : "已切回真实云南大学教务模式，正在重新检测校园网连通性。",
      "success",
      4500,
    );
  } catch (err) {
    showToast(err.message || "切换运行模式失败", "error");
  } finally {
    if (realBtn) realBtn.disabled = false;
    if (mockBtn) mockBtn.disabled = false;
    if (wbBtn) wbBtn.disabled = false;
  }
}

async function handleToggleKeepAwake() {
  if (!state.runtimeInfo || !state.runtimeInfo.is_loopback) return;
  const currentlyActive = Boolean(state.runtimeInfo.keep_awake?.active);
  try {
    const status = await apiFetch("/api/runtime/keep-awake", {
      method: "POST",
      body: { enabled: !currentlyActive },
    });
    state.runtimeInfo.keep_awake = status;
    renderRuntimeInfo();
    showToast(
      status.active ? "已开启内置防休眠保护，后台抢课不断线。" : "已关闭内置防休眠保护。",
      "info",
      2800,
    );
  } catch (err) {
    showToast(err.message || "切换防休眠失败", "error");
  }
}

async function openDeviceAccessDialog() {
  await loadRuntimeInfo();
  $("device-access-dialog").showModal();
}

function showShutdownCompletedState() {
  stopCountdownTimer();
  stopPreflightAutoWatch();
  disconnectSse();
  const banner = $("server-shutdown-banner");
  if (banner) banner.hidden = false;
  document.title = `[已安全关闭] ${BASE_DOCUMENT_TITLE}`;
}

async function handleConfirmShutdown() {
  const btn = $("shutdown-confirm-btn");
  btn.disabled = true;
  try {
    await apiFetch("/api/runtime/shutdown", { method: "POST" });
    $("shutdown-dialog").close();
    showShutdownCompletedState();
    showToast("选课助手已安全退出，现在可以关闭此网页标签。", "success", 8000);
  } catch (err) {
    showToast(err.message || "安全关闭服务失败", "error");
    btn.disabled = false;
  }
}

async function copyKeepAwakeCommand() {
  const cmd = state.preflight && state.preflight.keep_awake_command;
  if (!cmd) return;
  const btn = $("pf-copy-cmd-btn");
  const ok = await copyTextSafe(cmd, "防休眠备用命令已复制到剪贴板");
  if (ok && btn) {
    btn.textContent = "已复制";
    window.setTimeout(() => {
      btn.textContent = "一键复制备用命令";
    }, 1800);
  }
}

async function handleEnterFromPreflight() {
  if (!state.preflight || !state.preflight.ready_for_login) return;
  setPreflightAcknowledged();

  try {
    const snap = await apiFetch("/api/auth/status");
    state.session = snap;
  } catch (err) {
    showToast(err.message || "获取登录状态失败", "error");
    return;
  }

  if (state.session && state.session.state === "ACTIVE") {
    await enterWorkbench();
  } else {
    await enterLoginView();
  }
}

/* ==================== STAGE 2: LOGIN & RE-LOGIN ==================== */

async function fetchCaptcha(target) {
  if (isReadOnlyRemote() || state.captchaLoading[target]) return;
  state.captchaLoading[target] = true;
  const img = $(`${target}-captcha-img`);
  const placeholder = $(`${target}-captcha-placeholder`);
  const refreshBtn = $(`${target}-captcha-refresh-btn`);
  const input = $(`${target}-captcha`);

  refreshBtn.disabled = true;
  img.hidden = true;
  placeholder.hidden = false;
  placeholder.textContent = "获取验证码…";

  try {
    const data = await apiFetch("/api/auth/captcha", {
      method: "POST",
      handle401: false,
    });
    if (typeof data.image_data_url !== "string" || !data.image_data_url.startsWith("data:image/")) {
      throw new Error("验证码图片格式无效");
    }
    if (target === "login") {
      state.loginChallengeId = data.challenge_id;
    } else {
      state.reloginChallengeId = data.challenge_id;
    }
    img.src = data.image_data_url;
    img.hidden = false;
    placeholder.hidden = true;
    input.value = "";
  } catch (err) {
    placeholder.textContent = "点击重试";
    showInlineNotice(`${target}-error`, err.message || "获取官方验证码失败，请重试");
  } finally {
    state.captchaLoading[target] = false;
    if (!isReadOnlyRemote()) {
      refreshBtn.disabled = false;
    }
  }
}

async function enterLoginView() {
  switchStage("login");
  showInlineNotice("login-error", "");
  if (state.session && state.session.student_code && !$("login-student-code").value) {
    $("login-student-code").value = state.session.student_code;
  }
  const retryRestoreBtn = $("login-retry-restore-btn");
  if (retryRestoreBtn) {
    retryRestoreBtn.hidden = !(
      state.session &&
      state.session.state === "EXPIRED" &&
      !isReadOnlyRemote()
    );
  }
  $("login-password").value = "";
  $("login-captcha").value = "";
  resetPasswordToggle("login-password", "login-toggle-password-btn");
  applyReadOnlyUiState();
  if (!isReadOnlyRemote()) {
    await fetchCaptcha("login");
  }
}

async function handleRetrySessionRestore() {
  if (isReadOnlyRemote()) return;
  const btn = $("login-retry-restore-btn");
  if (btn) btn.disabled = true;
  showInlineNotice("login-error", "");
  try {
    const snap = await apiFetch("/api/auth/retry-restore", {
      method: "POST",
      handle401: false,
    });
    state.session = snap;
    if (snap.state === "ACTIVE") {
      showToast("教务已恢复，本地保存的会话验证成功！", "success", 3200);
      await enterWorkbench();
    } else {
      showInlineNotice("login-error", "本地会话仍已失效或教务暂不可用，请重新输入验证码登录。");
    }
  } catch (err) {
    showInlineNotice("login-error", err.message || "重试恢复会话失败，请重新输入验证码登录。");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleLoginSubmit(event) {
  event.preventDefault();
  if (isReadOnlyRemote()) return;

  const studentCode = $("login-student-code").value.trim();
  const password = $("login-password").value;
  const verifyCode = $("login-captcha").value.trim();
  const submitBtn = $("login-submit-btn");

  if (!state.loginChallengeId) {
    showInlineNotice("login-error", "验证码尚未就绪，正在重新获取…");
    await fetchCaptcha("login");
    return;
  }

  submitBtn.disabled = true;
  submitBtn.textContent = "正在验证登录…";
  showInlineNotice("login-error", "");

  try {
    const snap = await apiFetch("/api/auth/login", {
      method: "POST",
      body: {
        challenge_id: state.loginChallengeId,
        student_code: studentCode,
        password,
        verify_code: verifyCode,
      },
      handle401: false,
    });
    state.session = snap;
    state.loginChallengeId = "";
    $("login-password").value = "";
    $("login-captcha").value = "";
    resetPasswordToggle("login-password", "login-toggle-password-btn");
    showToast(`登录成功，当前轮次：${snap.batch_name || snap.batch_code}`, "success");
    await enterWorkbench();
  } catch (err) {
    showInlineNotice("login-error", err.message || "登录失败，请检查学号、密码与验证码");
    state.loginChallengeId = "";
    await fetchCaptcha("login");
    $("login-captcha").focus();
  } finally {
    if (!isReadOnlyRemote()) {
      submitBtn.disabled = false;
    }
    submitBtn.textContent = "验证并登录教务系统";
  }
}

function triggerAuthExpiredUi(reason) {
  if (state.stage !== "workbench") return;
  $("auth-expired-text").textContent =
    reason || "教务选课会话已失效，监控已自动暂停。请重新输入验证码恢复监控。";
  $("auth-expired-banner").hidden = false;

  if (!isReadOnlyRemote()) {
    openReloginDialog();
  }
}

async function openReloginDialog({ forceRefresh = false } = {}) {
  if (isReadOnlyRemote()) return;
  const dialog = $("relogin-dialog");
  if (dialog.open && !forceRefresh) {
    return;
  }

  showInlineNotice("relogin-error", "");
  if (state.session && state.session.student_code) {
    $("relogin-student-code").value = state.session.student_code;
  }
  $("relogin-password").value = "";
  $("relogin-captcha").value = "";
  resetPasswordToggle("relogin-password", "relogin-toggle-password-btn");

  if (!dialog.open) {
    dialog.showModal();
  }
  await fetchCaptcha("relogin");
}

async function handleReloginSubmit(event) {
  event.preventDefault();
  if (isReadOnlyRemote()) return;

  const studentCode = $("relogin-student-code").value.trim();
  const password = $("relogin-password").value;
  const verifyCode = $("relogin-captcha").value.trim();
  const submitBtn = $("relogin-submit-btn");

  if (!state.reloginChallengeId) {
    showInlineNotice("relogin-error", "验证码尚未就绪，正在刷新…");
    await fetchCaptcha("relogin");
    return;
  }

  submitBtn.disabled = true;
  submitBtn.textContent = "正在重新登录…";
  showInlineNotice("relogin-error", "");

  const priorStudent = state.session ? String(state.session.student_code || "").trim() : "";
  const wasPausedExpired =
    state.monitor && state.monitor.state === "PAUSED_AUTH_EXPIRED";

  try {
    const snap = await apiFetch("/api/auth/login", {
      method: "POST",
      body: {
        challenge_id: state.reloginChallengeId,
        student_code: studentCode,
        password,
        verify_code: verifyCode,
      },
      handle401: false,
    });
    const sameAccount = !priorStudent || priorStudent === String(snap.student_code || "").trim();
    state.session = snap;
    state.reloginChallengeId = "";
    $("relogin-password").value = "";
    $("relogin-captcha").value = "";
    $("relogin-dialog").close();
    $("auth-expired-banner").hidden = true;
    renderSessionBar();

    if (wasPausedExpired && sameAccount) {
      try {
        const mon = await apiFetch("/api/monitor/resume", { method: "POST" });
        state.monitor = mon;
        renderMonitorBar();
        showToast("重新登录成功，已自动恢复监控！", "success");
      } catch (resumeErr) {
        showToast(`重新登录成功（监控未自动恢复：${resumeErr.message}）`, "warn");
      }
    } else if (!sameAccount) {
      clearWorkbenchSessionData();
      showToast("已切换账号登录，监控已自动暂停，请核对待抢清单。", "warn");
    } else {
      showToast("重新登录成功，会话已恢复在线。", "success");
    }

    await Promise.allSettled([
      ...(sameAccount ? [] : [loadMonitorStatus()]),
      loadWatchList(),
      loadLogs(),
    ]);
  } catch (err) {
    showInlineNotice("relogin-error", err.message || "重新登录失败，请检查密码与验证码");
    state.reloginChallengeId = "";
    await fetchCaptcha("relogin");
    $("relogin-captcha").focus();
  } finally {
    submitBtn.disabled = isReadOnlyRemote();
    submitBtn.textContent = "重新登录并恢复监控";
  }
}

function clearWorkbenchSessionData() {
  state.selectedSeq += 1;
  state.selectedReloadPending = false;
  state.searchSeq += 1;
  $("search-submit-btn").disabled = false;
  const forceBtn = $("search-force-refresh-btn");
  if (forceBtn) forceBtn.disabled = false;
  state.selectedCourses = [];
  state.totalCredits = 0;
  state.timetable = { arranged: [], unarranged: [] };
  state.selectedLoaded = false;
  state.search.items = [];
  state.search.hasSearched = false;
  renderSelectedTable();
  renderTimetable();
  renderSearchTable();
}

async function handleLogout() {
  if (isReadOnlyRemote()) return;
  try {
    const snap = await apiFetch("/api/auth/logout", { method: "POST" });
    state.session = snap;
    clearWorkbenchSessionData();
    showToast("已安全退出教务登录并暂停监控。", "info");
    await enterLoginView();
  } catch (err) {
    showToast(err.message || "退出登录失败", "error");
  }
}

/* ==================== STAGE 3: WORKBENCH ==================== */

async function enterWorkbench() {
  switchStage("workbench");
  applyReadOnlyUiState();
  renderSessionBar();
  renderMonitorBar();

  const initialTasks = [
    loadWatchList(),
    loadMonitorStatus(),
    loadSettings(),
    loadLogs(),
  ];
  if (state.preflight && state.preflight.mode === "mock" && !isReadOnlyRemote()) {
    initialTasks.push(loadMockState());
  }
  await Promise.allSettled(initialTasks);

  // Load selected courses & timetable in background when session is ACTIVE.
  if (state.session && state.session.state === "ACTIVE") {
    loadSelectedAndTimetable({ silent: true });
  }
}

function renderSessionBar() {
  const snap = state.session;
  const badge = $("wb-session-badge");
  if (!snap) {
    badge.textContent = "未登录";
    badge.className = "pill pill-slate";
    $("wb-student-code").textContent = "—";
    $("wb-campus-name").textContent = "—";
    return;
  }

  const meta = SESSION_STATE_META[snap.state] || SESSION_STATE_META.LOGGED_OUT;
  badge.textContent = meta.label;
  badge.className = `pill ${meta.pillClass}`;
  $("wb-student-code").textContent = snap.student_code || "—";
  $("wb-campus-name").textContent = snap.campus_name || "呈贡校区";

  if (snap.state === "EXPIRED" && state.stage === "workbench") {
    $("auth-expired-banner").hidden = false;
  } else if (snap.state === "ACTIVE") {
    $("auth-expired-banner").hidden = true;
  }

  renderBatchSelect(snap);
  renderStaleBatchBanner();
  updateDocumentTitle();
}

function renderBatchSelect(snap) {
  const select = $("batch-select");
  clearNode(select);

  const batches = Array.isArray(snap.available_batches) ? snap.available_batches : [];
  if (batches.length === 0) {
    const label = snap.batch_name || snap.batch_code || "暂无可用选课轮次";
    select.appendChild(createEl("option", { text: label, attrs: { value: snap.batch_code || "" } }));
    return;
  }

  let hasCurrent = false;
  for (const batch of batches) {
    const statusTag = batch.is_open ? "开放中" : "未开放";
    const text = `${batch.name || batch.code}（${statusTag}）`;
    const opt = createEl("option", {
      text,
      attrs: { value: batch.code },
    });
    if (batch.code === snap.batch_code) {
      opt.selected = true;
      hasCurrent = true;
    }
    select.appendChild(opt);
  }

  if (!hasCurrent && snap.batch_code) {
    const fallback = createEl("option", {
      text: `${snap.batch_name || snap.batch_code}（当前）`,
      attrs: { value: snap.batch_code },
    });
    fallback.selected = true;
    select.prepend(fallback);
  }
}

async function handleBatchSelectChange() {
  if (isReadOnlyRemote()) return;
  const select = $("batch-select");
  const newCode = select.value;
  if (!newCode || (state.session && newCode === state.session.batch_code)) return;

  select.disabled = true;
  try {
    const snap = await apiFetch("/api/batches/select", {
      method: "POST",
      body: { batch_code: newCode },
    });
    const alreadySynced = Boolean(
      state.session && state.session.batch_code === snap.batch_code,
    );
    state.session = snap;
    if (!alreadySynced) {
      clearWorkbenchSessionData();
    }
    renderSessionBar();
    showToast(`已切换至选课轮次：${snap.batch_name || snap.batch_code}`, "success");
    await Promise.allSettled([loadWatchList(), loadMonitorStatus(), loadLogs()]);
    if (state.activeTab === "selected" && !alreadySynced) {
      await loadSelectedAndTimetable({ force: true });
    }
  } catch (err) {
    showToast(err.message || "切换选课轮次失败", "error");
    if (state.session) renderBatchSelect(state.session);
  } finally {
    select.disabled = isReadOnlyRemote();
  }
}

async function handleRefreshBatches() {
  const btn = $("refresh-batches-btn");
  btn.disabled = true;
  try {
    const data = await apiFetch("/api/batches?refresh=true");
    if (state.session) {
      state.session = {
        ...state.session,
        batch_code: data.batch_code,
        batch_name: data.batch_name,
        available_batches: data.available_batches,
      };
      renderSessionBar();
    }
    showToast(`已刷新 ${data.available_batches.length} 个选课轮次`, "info", 2600);
  } catch (err) {
    showToast(err.message || "刷新选课轮次失败", "error");
  } finally {
    btn.disabled = false;
  }
}

/* ==================== MONITOR & SETTINGS ==================== */

async function loadMonitorStatus() {
  const mon = await apiFetch("/api/monitor/status");
  state.monitor = mon;
  renderMonitorBar();
}

function stopCountdownTimer() {
  if (state.countdownTimer) {
    window.clearInterval(state.countdownTimer);
    state.countdownTimer = null;
  }
}

function updateCountdownDisplay() {
  const badge = $("monitor-countdown-badge");
  if (!badge) return;
  const mon = state.monitor;
  if (!mon || state.stage !== "workbench") {
    badge.hidden = true;
    stopCountdownTimer();
    return;
  }

  const nowMs = Date.now();
  const clockOffsetMs = Number(state.preflight?.clock_offset_ms || 0);
  const serverNowMs = nowMs + clockOffsetMs;
  let targetMs = null;
  let baseNowMs = nowMs;
  let prefix = "";

  if (mon.state === "WAITING_WINDOW" && mon.window_opens_at) {
    const parsed = Date.parse(mon.window_opens_at);
    if (!Number.isNaN(parsed) && parsed > serverNowMs) {
      targetMs = parsed;
      baseNowMs = serverNowMs;
      prefix = "距离开抢";
    }
  }
  if (targetMs === null && mon.backoff_until) {
    const parsed = Date.parse(mon.backoff_until);
    if (!Number.isNaN(parsed) && parsed > nowMs) {
      targetMs = parsed;
      prefix = mon.state === "WAITING_UPSTREAM" ? "自动重连" : "退避等待";
    }
  }
  if (targetMs === null && mon.state === "RUNNING" && mon.next_poll_at) {
    const parsed = Date.parse(mon.next_poll_at);
    if (!Number.isNaN(parsed) && parsed > nowMs) {
      targetMs = parsed;
      prefix = "下次巡检";
    }
  }

  if (targetMs === null) {
    badge.hidden = true;
    stopCountdownTimer();
    return;
  }

  const remainSec = Math.max(1, Math.ceil((targetMs - baseNowMs) / 1000));
  badge.textContent = `${prefix} ${formatDurationCompact(remainSec)}`;
  badge.hidden = false;

  if (!state.countdownTimer) {
    state.countdownTimer = window.setInterval(updateCountdownDisplay, 1000);
  }
}

function renderSafetyTelemetry(mon) {
  const safetyPill = $("monitor-safety-pill");
  if (!safetyPill) return;
  const safety = mon && mon.safety ? mon.safety : null;
  if (!safety) {
    const maxRpm = state.settings.max_requests_per_minute || 20;
    safetyPill.className = "pill pill-emerald safety-pill";
    safetyPill.textContent = `安全护盾 · 0/${maxRpm}次/分`;
    safetyPill.title = "礼貌串行限速保护已启用";
    return;
  }

  const rpm = Number(safety.requests_last_minute || 0);
  const maxRpm = Number(safety.max_requests_per_minute || 20);
  const mult = Number(safety.adaptive_multiplier || 1.0);
  const avgLat = safety.avg_latency_ms;
  const errStreak = Number(safety.consecutive_server_errors || 0);
  const latSuffix =
    avgLat !== null && avgLat !== undefined ? ` · ${Math.round(Number(avgLat))}ms` : "";

  if (safety.safety_level === "paused") {
    safetyPill.className = "pill pill-rose safety-pill";
    safetyPill.textContent = `限流熔断 · ${rpm}/${maxRpm}次/分`;
  } else if (safety.safety_level === "recovering") {
    safetyPill.className = "pill pill-amber safety-pill";
    safetyPill.textContent = `教务波动 · 低频自动重连（连错 ${errStreak} 次）`;
  } else if (safety.safety_level === "throttled") {
    safetyPill.className = "pill pill-amber safety-pill";
    safetyPill.textContent = `自适应降速 ${mult.toFixed(1)}x · ${rpm}/${maxRpm}次/分${latSuffix}`;
  } else {
    safetyPill.className = "pill pill-emerald safety-pill";
    safetyPill.textContent = `安全护盾 · ${rpm}/${maxRpm}次/分${latSuffix}`;
  }

  safetyPill.title =
    `近 60 秒请求 ${rpm}/${maxRpm} 次 · 有效最小间隔 ${Number(safety.effective_min_gap_sec || 2).toFixed(1)}s` +
    (avgLat !== null && avgLat !== undefined ? ` · 平均响应 ${Math.round(Number(avgLat))}ms` : "") +
    ` · 自适应倍率 ${mult.toFixed(1)}x · 连续服务端异常 ${errStreak} 次`;
}

function renderMonitorBar() {
  const mon = state.monitor;
  const pill = $("monitor-state-pill");
  const primaryBtn = $("monitor-primary-btn");
  const skipWaitBtn = $("monitor-skip-wait-btn");
  const scheduleBtn = $("monitor-schedule-btn");
  const reasonEl = $("monitor-pause-reason");
  const backoffEl = $("monitor-backoff-badge");
  const ro = isReadOnlyRemote();

  const minS = state.settings.poll_interval_min_sec;
  const maxS = state.settings.poll_interval_max_sec;
  $("monitor-interval-display").textContent = `间隔 ${minS}–${maxS}s`;

  renderSafetyTelemetry(mon);

  if (!mon) {
    pill.textContent = "空闲";
    pill.className = "pill pill-slate";
    primaryBtn.textContent = "开始监控";
    primaryBtn.disabled = ro;
    if (skipWaitBtn) skipWaitBtn.hidden = true;
    if (scheduleBtn) {
      scheduleBtn.hidden = false;
      scheduleBtn.disabled = ro;
    }
    updateCountdownDisplay();
    updateDocumentTitle();
    return;
  }

  const meta = MONITOR_STATE_META[mon.state] || MONITOR_STATE_META.IDLE;
  pill.textContent = meta.label;
  pill.className = `pill ${meta.pillClass}`;

  $("monitor-cycles").textContent = String(mon.cycles_completed ?? 0);
  $("monitor-active-count").textContent = String(mon.active_watch_count ?? 0);
  $("monitor-confirmed-count").textContent = String(mon.confirmed_count ?? 0);

  if (mon.backoff_until && mon.state !== "WAITING_WINDOW") {
    backoffEl.textContent =
      mon.state === "WAITING_UPSTREAM"
        ? `重连于 ${formatClockTime(mon.backoff_until)}`
        : `退避至 ${formatClockTime(mon.backoff_until)}`;
    backoffEl.hidden = false;
  } else {
    backoffEl.hidden = true;
  }

  if (mon.pause_reason && mon.state !== "RUNNING") {
    reasonEl.textContent = mon.pause_reason;
    reasonEl.hidden = false;
  } else {
    reasonEl.hidden = true;
  }

  const isActiveLoop =
    mon.state === "RUNNING" ||
    mon.state === "WAITING_WINDOW" ||
    mon.state === "WAITING_UPSTREAM";

  if (skipWaitBtn) {
    skipWaitBtn.hidden = mon.state !== "WAITING_WINDOW";
    skipWaitBtn.disabled = ro;
  }
  if (scheduleBtn) {
    scheduleBtn.hidden = isActiveLoop;
    scheduleBtn.disabled = ro;
  }

  if (isActiveLoop) {
    primaryBtn.textContent = "暂停监控";
    primaryBtn.className = "btn btn-secondary btn-sm";
  } else if (
    mon.state === "PAUSED_MANUAL" ||
    mon.state === "PAUSED_RATE_LIMITED" ||
    mon.state === "PAUSED_AUTH_EXPIRED"
  ) {
    primaryBtn.textContent =
      mon.state === "PAUSED_AUTH_EXPIRED" && state.session?.state === "EXPIRED"
        ? "重新登录并恢复"
        : "恢复监控";
    primaryBtn.className = "btn btn-primary btn-sm";
  } else {
    primaryBtn.textContent = "开始监控";
    primaryBtn.className = "btn btn-primary btn-sm";
  }

  primaryBtn.disabled = ro;
  updateCountdownDisplay();
  updateDocumentTitle();
}

async function handleMonitorPrimaryAction() {
  if (isReadOnlyRemote()) return;
  const mon = state.monitor;
  const btn = $("monitor-primary-btn");

  if (
    mon &&
    mon.state === "PAUSED_AUTH_EXPIRED" &&
    state.session &&
    state.session.state !== "ACTIVE"
  ) {
    await openReloginDialog();
    return;
  }

  const isActiveLoop = Boolean(
    mon &&
      (mon.state === "RUNNING" ||
        mon.state === "WAITING_WINDOW" ||
        mon.state === "WAITING_UPSTREAM"),
  );

  btn.disabled = true;
  try {
    let nextMon;
    if (isActiveLoop) {
      nextMon = await apiFetch("/api/monitor/pause", {
        method: "POST",
        body: { reason: "手动暂停" },
      });
      showToast("监控已手动暂停。", "info", 2600);
    } else if (
      mon &&
      (mon.state === "PAUSED_MANUAL" ||
        mon.state === "PAUSED_RATE_LIMITED" ||
        mon.state === "PAUSED_AUTH_EXPIRED")
    ) {
      nextMon = await apiFetch("/api/monitor/resume", { method: "POST" });
      showToast(
        nextMon.state === "WAITING_WINDOW"
          ? "已进入窗口待机守候，到达开放时间将自动开抢。"
          : "监控已恢复运行。",
        "success",
        3000,
      );
    } else {
      nextMon = await apiFetch("/api/monitor/start", { method: "POST" });
      showToast(
        nextMon.state === "WAITING_WINDOW"
          ? "检测到选课尚未到开放时间，已进入低频保活待机，到点自动开抢。"
          : "监控已启动，正在按礼貌节奏轮询余量。",
        "success",
        3200,
      );
    }
    state.monitor = nextMon;
    renderMonitorBar();
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "监控操作失败", "error");
  } finally {
    btn.disabled = isReadOnlyRemote();
  }
}

async function handleMonitorSkipWindowWait() {
  if (isReadOnlyRemote()) return;
  const btn = $("monitor-skip-wait-btn");
  if (btn) btn.disabled = true;
  try {
    const nextMon = await apiFetch("/api/monitor/start", {
      method: "POST",
      body: { ignore_window_wait: true },
    });
    state.monitor = nextMon;
    renderMonitorBar();
    showToast("已跳过窗口等待，立即开始礼貌监控。", "info", 2600);
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "跳过等待失败", "error");
  } finally {
    if (btn) btn.disabled = isReadOnlyRemote();
  }
}

function formatDateTimeLocalInput(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  );
}

function getActiveBatchInfo() {
  if (!state.session || !Array.isArray(state.session.available_batches)) return null;
  return (
    state.session.available_batches.find((b) => b.code === state.session.batch_code) || null
  );
}

function openScheduleDialog() {
  if (isReadOnlyRemote()) return;
  showInlineNotice("schedule-error", "");
  const batch = getActiveBatchInfo();
  const beginRaw = batch && batch.begin_time ? String(batch.begin_time).trim() : "";
  $("schedule-batch-begin").textContent = beginRaw || "未提供";
  const offset = Number(state.preflight?.clock_offset_ms || 0);
  $("schedule-clock-offset").textContent = `${offset >= 0 ? "+" : ""}${offset} ms`;

  const useBatchBtn = $("schedule-use-batch-btn");
  if (useBatchBtn) {
    useBatchBtn.disabled = !beginRaw;
  }

  const defaultTarget = new Date(Date.now() + 60_000);
  $("schedule-datetime").value = formatDateTimeLocalInput(defaultTarget);
  $("schedule-dialog").showModal();
}

async function handleScheduleSubmit(event) {
  event.preventDefault();
  if (isReadOnlyRemote()) return;
  const rawValue = $("schedule-datetime").value;
  if (!rawValue) {
    showInlineNotice("schedule-error", "请选择目标自动开抢时间。");
    return;
  }
  const parsed = new Date(rawValue);
  if (Number.isNaN(parsed.getTime())) {
    showInlineNotice("schedule-error", "时间格式无效，请重新选择。");
    return;
  }
  if (parsed.getTime() <= Date.now() + 1000) {
    showInlineNotice("schedule-error", "预约时间必须晚于当前时间。");
    return;
  }

  const submitBtn = $("schedule-submit-btn");
  submitBtn.disabled = true;
  showInlineNotice("schedule-error", "");
  try {
    const nextMon = await apiFetch("/api/monitor/start", {
      method: "POST",
      body: {
        scheduled_start_at: parsed.toISOString(),
        auto_wait_batch_open: false,
      },
    });
    state.monitor = nextMon;
    renderMonitorBar();
    $("schedule-dialog").close();
    showToast("已启动定时待机守候，到达教务校准时间将自动开抢。", "success", 3600);
    scheduleLogsRefresh();
  } catch (err) {
    showInlineNotice("schedule-error", err.message || "启动定时待机失败");
  } finally {
    submitBtn.disabled = false;
  }
}

async function loadSettings() {
  const data = await apiFetch("/api/settings");
  state.settings = data;
  renderMonitorBar();
}

function syncSettingsPresetHighlight() {
  const minVal = Number($("settings-min-sec").value);
  const maxVal = Number($("settings-max-sec").value);
  for (const btn of document.querySelectorAll(".preset-btn")) {
    const pMin = Number(btn.dataset.min);
    const pMax = Number(btn.dataset.max);
    btn.classList.toggle("is-active", minVal === pMin && maxVal === pMax);
  }
}

async function openSettingsDialog() {
  showInlineNotice("settings-error", "");
  try {
    await loadSettings();
  } catch {
    // Keep last known settings if fetch fails.
  }
  const ro = isReadOnlyRemote();
  $("settings-min-sec").value = String(state.settings.poll_interval_min_sec);
  $("settings-max-sec").value = String(state.settings.poll_interval_max_sec);
  $("settings-min-sec").disabled = ro;
  $("settings-max-sec").disabled = ro;
  $("settings-save-btn").disabled = ro;
  for (const btn of document.querySelectorAll(".preset-btn")) {
    btn.disabled = ro;
  }
  syncSettingsPresetHighlight();

  $("settings-min-gap").textContent = `${state.settings.min_request_gap_sec}s`;
  $("settings-max-rpm").textContent = `${state.settings.max_requests_per_minute || 20} 次/分`;
  $("settings-max-watch").textContent = `${state.settings.max_active_watch_items || 12} 门`;
  $("settings-heartbeat").textContent = `${state.settings.heartbeat_interval_sec}s`;
  applyTheme(getStoredTheme(), { persist: false });
  updateNotifyButton();
  $("settings-dialog").showModal();
}

async function handleSettingsSubmit(event) {
  event.preventDefault();
  if (isReadOnlyRemote()) return;

  const minVal = Number($("settings-min-sec").value);
  const maxVal = Number($("settings-max-sec").value);

  if (!Number.isFinite(minVal) || minVal < 5 || minVal > 120) {
    showInlineNotice("settings-error", "最短轮询间隔必须在 5 至 120 秒之间。");
    return;
  }
  if (!Number.isFinite(maxVal) || maxVal < minVal || maxVal > 300) {
    showInlineNotice("settings-error", "最长轮询间隔必须大于等于最短间隔且不超过 300 秒。");
    return;
  }

  const saveBtn = $("settings-save-btn");
  saveBtn.disabled = true;
  showInlineNotice("settings-error", "");

  try {
    const updated = await apiFetch("/api/settings", {
      method: "PATCH",
      body: {
        poll_interval_min_sec: minVal,
        poll_interval_max_sec: maxVal,
      },
    });
    state.settings = updated;
    renderMonitorBar();
    $("settings-dialog").close();
    showToast(
      `轮询间隔已更新为 ${updated.poll_interval_min_sec}s–${updated.poll_interval_max_sec}s`,
      "success",
      3000,
    );
    scheduleLogsRefresh();
  } catch (err) {
    showInlineNotice("settings-error", err.message || "保存轮询设置失败");
  } finally {
    saveBtn.disabled = false;
  }
}

function updateSoundButton() {
  const btn = $("sound-toggle-btn");
  btn.setAttribute("aria-pressed", String(state.soundEnabled));
  btn.textContent = state.soundEnabled ? "提示音：开" : "提示音：关";
}

/* ==================== MOCK SIMULATION TOOLBAR ==================== */

function updateMockToolbarVisibility() {
  const bar = $("mock-toolbar");
  const visible = Boolean(
    state.preflight && state.preflight.mode === "mock" && !isReadOnlyRemote(),
  );
  bar.hidden = !visible;
}

async function loadMockState() {
  if (!state.preflight || state.preflight.mode !== "mock" || isReadOnlyRemote()) return;
  try {
    const data = await apiFetch("/_mock/state", { handle401: false });
    state.mockState = data;
    renderMockCourseSelect();
  } catch {
    // Ignore when /_mock routes are unavailable.
  }
}

function renderMockCourseSelect() {
  const select = $("mock-course-select");
  const previous = select.value;
  clearNode(select);

  const courses = (state.mockState && state.mockState.courses) || [];
  if (courses.length === 0) {
    select.appendChild(createEl("option", { text: "无模拟课程", attrs: { value: "" } }));
    return;
  }

  for (const course of courses) {
    const flags = [];
    if (course.is_ghost) flags.push("幽灵余量");
    if (course.is_full || course.remain === 0) flags.push("已满");
    else flags.push(`余${course.remain}`);
    const label = `${course.course_name} [${course.teaching_class_id}] (${flags.join("/")})`;
    const opt = createEl("option", {
      text: label,
      attrs: { value: course.teaching_class_id },
    });
    if (course.teaching_class_id === previous) {
      opt.selected = true;
    }
    select.appendChild(opt);
  }
}

async function runMockAction(action) {
  const tcId = $("mock-course-select").value;
  try {
    if (action === "release") {
      if (!tcId) return;
      await apiFetch("/_mock/release-seat", {
        method: "POST",
        body: { teaching_class_id: tcId, seats: 1 },
      });
      showToast(`模拟放票成功：${tcId} 已放出 1 个余量`, "success");
    } else if (action === "ghost") {
      if (!tcId) return;
      const current = (state.mockState?.courses || []).find(
        (c) => c.teaching_class_id === tcId,
      );
      const nextEnabled = !(current && current.is_ghost);
      await apiFetch("/_mock/ghost-seat", {
        method: "POST",
        body: { teaching_class_id: tcId, enabled: nextEnabled },
      });
      showToast(
        nextEnabled
          ? `已开启 ${tcId} 幽灵余量（选课返回成功但权威已选列表不包含）`
          : `已关闭 ${tcId} 幽灵余量模式`,
        "warn",
      );
    } else if (action === "expire") {
      await apiFetch("/_mock/expire-session", { method: "POST" });
      showToast("已令模拟教务会话过期，下次请求或轮询将触发 401 自动暂停。", "warn");
    } else if (action === "ratelimit") {
      await apiFetch("/_mock/rate-limit", {
        method: "POST",
        body: { count: 3 },
      });
      showToast("已注入连续 3 次 WAF HTTP 403，监控连续命中将触发限流熔断。", "warn");
    } else if (action === "crash") {
      await apiFetch("/_mock/server-error", {
        method: "POST",
        body: { count: 3, mode: "503" },
      });
      showToast("已注入连续 3 次 HTTP 503 网站崩溃，监控将自动低频重连并在恢复后续抢。", "warn");
    } else if (action === "window") {
      await apiFetch("/_mock/batch-window", {
        method: "POST",
        body: { opens_in_sec: 10 },
      });
      await handleRefreshBatches();
      showToast("已将当前模拟轮次设为 10 秒后开放，点击「开始监控」即可体验倒计时待机自动开抢。", "info", 4500);
    } else if (action === "switch-batch") {
      const num = state.mockBatchCounter;
      state.mockBatchCounter += 1;
      const batchCode = `2026-2027-1-ROUND${num}`;
      const batchName = `2026秋季第${num}轮补选（模拟）`;
      await apiFetch("/_mock/switch-batch", {
        method: "POST",
        body: { batch_code: batchCode, batch_name: batchName },
      });
      showToast(`模拟服务器已开放新轮次：${batchName}`, "info");
      await handleRefreshBatches();
    }
    await loadMockState();
  } catch (err) {
    showToast(err.message || "模拟操作执行失败", "error");
  }
}

/* ==================== ACCESSIBLE TABS ==================== */

function setupTabs() {
  const tabs = [
    { key: "search", tab: $("tab-search"), panel: $("panel-search") },
    { key: "watch", tab: $("tab-watch"), panel: $("panel-watch") },
    { key: "selected", tab: $("tab-selected"), panel: $("panel-selected") },
  ];

  function activateTab(key, { focusTab = false } = {}) {
    state.activeTab = key;
    for (const item of tabs) {
      const active = item.key === key;
      item.tab.setAttribute("aria-selected", String(active));
      item.tab.tabIndex = active ? 0 : -1;
      item.panel.hidden = !active;
      if (active) {
        item.tab.scrollIntoView({ block: "nearest", inline: "nearest" });
        if (focusTab) item.tab.focus();
      }
    }

    if (key === "watch") {
      loadWatchList().catch(() => {});
    } else if (key === "selected" && !state.selectedLoaded) {
      loadSelectedAndTimetable();
    }
  }
  state.activateTabFn = activateTab;

  for (let i = 0; i < tabs.length; i += 1) {
    const { key, tab } = tabs[i];
    tab.addEventListener("click", () => activateTab(key));
    tab.addEventListener("keydown", (event) => {
      let nextIdx = null;
      if (event.key === "ArrowRight") nextIdx = (i + 1) % tabs.length;
      else if (event.key === "ArrowLeft") nextIdx = (i - 1 + tabs.length) % tabs.length;
      else if (event.key === "Home") nextIdx = 0;
      else if (event.key === "End") nextIdx = tabs.length - 1;
      if (nextIdx !== null) {
        event.preventDefault();
        activateTab(tabs[nextIdx].key, { focusTab: true });
      }
    });
  }
}

/* ==================== TAB 1: COURSE SEARCH ==================== */

function setupSearchControls() {
  const catButtons = document.querySelectorAll(".cat-pill");
  for (const btn of catButtons) {
    btn.addEventListener("click", () => {
      const type = btn.dataset.courseType || "TJKC";
      state.search.courseType = type;
      state.search.keyword = $("search-keyword").value.trim();
      state.search.page = 0;
      for (const sibling of catButtons) {
        sibling.setAttribute("aria-pressed", String(sibling === btn));
      }
      runCourseSearch(0);
    });
  }

  $("search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    state.search.keyword = $("search-keyword").value.trim();
    state.search.page = 0;
    runCourseSearch(0);
  });

  $("search-force-refresh-btn").addEventListener("click", () => {
    state.search.keyword = $("search-keyword").value.trim();
    runCourseSearch(state.search.page, { forceRefresh: true });
  });

  $("filter-only-available").addEventListener("change", (event) => {
    state.search.onlyAvailable = Boolean(event.target.checked);
    renderSearchTable();
  });

  $("filter-hide-conflict").addEventListener("change", (event) => {
    state.search.hideConflict = Boolean(event.target.checked);
    renderSearchTable();
  });

  $("filter-hide-watched").addEventListener("change", (event) => {
    state.search.hideWatched = Boolean(event.target.checked);
    renderSearchTable();
  });

  $("search-sort-select").addEventListener("change", (event) => {
    state.search.sortBy = event.target.value || "default";
    renderSearchTable();
  });

  $("search-prev-btn").addEventListener("click", () => {
    if (state.search.page > 0) {
      runCourseSearch(state.search.page - 1);
    }
  });

  $("search-next-btn").addEventListener("click", () => {
    runCourseSearch(state.search.page + 1);
  });
}

async function runCourseSearch(pageNumber, { forceRefresh = false } = {}) {
  const submitBtn = $("search-submit-btn");
  const refreshBtn = $("search-force-refresh-btn");
  const prevBtn = $("search-prev-btn");
  const nextBtn = $("search-next-btn");
  const seq = ++state.searchSeq;

  submitBtn.disabled = true;
  if (refreshBtn) refreshBtn.disabled = true;
  prevBtn.disabled = true;
  nextBtn.disabled = true;
  showInlineNotice("search-error", "");

  const params = new URLSearchParams({
    course_type: state.search.courseType,
    keyword: state.search.keyword,
    page: String(pageNumber),
    page_size: String(state.search.pageSize),
  });
  if (forceRefresh) {
    params.set("force_refresh", "true");
  }

  try {
    const data = await apiFetch(`/api/courses/search?${params.toString()}`);
    if (seq !== state.searchSeq) return;
    state.search.page = data.page_number;
    state.search.pageSize = data.page_size;
    state.search.totalCount = data.total_count;
    state.search.rawRowCount =
      data.raw_row_count !== null && data.raw_row_count !== undefined
        ? data.raw_row_count
        : data.items.length;
    state.search.items = data.items || [];
    state.search.hasSearched = true;
    renderSearchTable();
    if (forceRefresh) {
      showToast("已绕过本地缓存，拉取最新教务余量。", "info", 2200);
    }
  } catch (err) {
    if (seq !== state.searchSeq) return;
    showInlineNotice("search-error", err.message || "查询课程失败");
    updateSearchPagination();
  } finally {
    if (seq === state.searchSeq) {
      submitBtn.disabled = false;
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }
}

function getFilteredSearchItems() {
  const { items, onlyAvailable, hideConflict, hideWatched, sortBy } = state.search;
  let result = items.filter((course) => {
    if (onlyAvailable && (course.is_full || Number(course.remain) <= 0)) {
      return false;
    }
    if (hideConflict && course.is_conflict) {
      return false;
    }
    if (hideWatched) {
      const existing = findActiveWatchByTcId(course.teaching_class_id);
      if (existing && (existing.status === "WATCHING" || existing.status === "CONFIRMED")) {
        return false;
      }
    }
    return true;
  });

  if (sortBy === "remain_desc") {
    result = [...result].sort((a, b) => Number(b.remain || 0) - Number(a.remain || 0));
  } else if (sortBy === "name_asc") {
    result = [...result].sort((a, b) =>
      String(a.course_name || "").localeCompare(String(b.course_name || ""), "zh-CN"),
    );
  }
  return result;
}

function resetLocalSearchFilters() {
  state.search.onlyAvailable = false;
  state.search.hideConflict = false;
  state.search.hideWatched = false;
  state.search.sortBy = "default";
  $("filter-only-available").checked = false;
  $("filter-hide-conflict").checked = false;
  $("filter-hide-watched").checked = false;
  $("search-sort-select").value = "default";
  renderSearchTable();
}

function updateSearchPagination(filteredCount = null) {
  const { page, pageSize, totalCount, rawRowCount, hasSearched, courseType, items } =
    state.search;
  const prevBtn = $("search-prev-btn");
  const nextBtn = $("search-next-btn");
  const indicator = $("search-page-indicator");
  const summary = $("search-summary");

  if (!hasSearched) {
    indicator.textContent = "第 1 页";
    prevBtn.disabled = true;
    nextBtn.disabled = true;
    summary.textContent = "选择课程类别并点击「查询课程」检索教务开课列表。";
    return;
  }

  const label = COURSE_TYPE_LABELS[courseType] || courseType;
  const totalPages = Math.max(1, Math.ceil(totalCount / Math.max(1, pageSize)));
  indicator.textContent = `第 ${page + 1} / ${totalPages} 页`;
  const shown = filteredCount !== null ? filteredCount : items.length;
  const filterNote = shown !== items.length ? `（本地筛选显示 ${shown} / ${items.length}）` : "";
  summary.textContent = `${label} · 当前页 ${items.length} 个教学班${filterNote} · 教务分页总数 ${totalCount}`;
  prevBtn.disabled = page <= 0;
  const fetchedSoFar = page * pageSize + rawRowCount;
  nextBtn.disabled = rawRowCount <= 0 || fetchedSoFar >= totalCount;
}

function findActiveWatchByTcId(tcId) {
  const activeBatch = state.session ? state.session.batch_code : "";
  return state.watchItems.find(
    (item) =>
      item.teaching_class_id === tcId &&
      item.status !== "REMOVED" &&
      (!activeBatch || item.batch_code === activeBatch),
  );
}

function renderSearchTable() {
  const filteredItems = state.search.hasSearched ? getFilteredSearchItems() : [];
  updateSearchPagination(filteredItems.length);
  const tbody = $("search-tbody");
  clearNode(tbody);

  if (!state.search.hasSearched) {
    const row = createEl(
      "tr",
      { className: "empty-row" },
      createEl("td", {
        text: "点击「查询课程」或选择上方课程类别获取可选教学班",
        attrs: { colspan: "6" },
      }),
    );
    tbody.appendChild(row);
    return;
  }

  if (state.search.items.length === 0) {
    const row = createEl(
      "tr",
      { className: "empty-row" },
      createEl("td", {
        text: "当前筛选条件下未找到匹配教学班，请更换关键词或类别重试。",
        attrs: { colspan: "6" },
      }),
    );
    tbody.appendChild(row);
    return;
  }

  if (filteredItems.length === 0) {
    const row = createEl(
      "tr",
      { className: "empty-row" },
      createEl(
        "td",
        { attrs: { colspan: "6" } },
        "本地筛选条件隐藏了本页全部课程。",
        " ",
        createEl("button", {
          type: "button",
          className: "btn btn-secondary btn-xs",
          text: "重置本地筛选",
          onClick: resetLocalSearchFilters,
        }),
      ),
    );
    tbody.appendChild(row);
    return;
  }

  const ro = isReadOnlyRemote();
  const frag = document.createDocumentFragment();
  for (const course of filteredItems) {
    const existingWatch = findActiveWatchByTcId(course.teaching_class_id);
    const full = Boolean(course.is_full || course.remain <= 0);

    const nameHeader = createEl(
      "th",
      { attrs: { scope: "row" } },
      createEl("span", { className: "cell-title", text: course.course_name }),
      createEl("span", {
        className: "cell-sub mono-text",
        text: `${course.course_number || "无课号"} · ${course.teaching_class_id}`,
      }),
    );

    const teacherCell = createEl("td", {
      attrs: { "data-label": "授课教师" },
      text: course.teacher_name || "待定",
    });

    const placeCell = createEl(
      "td",
      { attrs: { "data-label": "时间地点 / 学分" } },
      createEl("span", { text: course.teaching_place || "未排地点" }),
      course.credit
        ? createEl("span", { className: "cell-sub mono-text", text: `${course.credit} 学分` })
        : null,
    );

    const seatCell = createEl(
      "td",
      { attrs: { "data-label": "余量 / 容量" } },
      createEl(
        "div",
        { className: "seat-cell-stack" },
        createEl(
          "div",
          { className: "seat-cell-top" },
          createEl("span", {
            className: "mono-badge",
            text: `${course.remain} / ${course.capacity}`,
          }),
          full
            ? createEl("span", { className: "pill pill-rose", text: "已满" })
            : createEl("span", { className: "pill pill-emerald", text: "有余量" }),
        ),
        createSeatMeter(course.remain, course.capacity),
      ),
    );

    const conflictCell = createEl("td", { attrs: { "data-label": "时间冲突" } });
    if (course.is_conflict) {
      conflictCell.append(
        createEl("span", { className: "pill pill-rose", text: "时间冲突" }),
        course.conflict_desc
          ? createEl("span", { className: "cell-sub", text: course.conflict_desc })
          : null,
      );
    } else {
      conflictCell.appendChild(
        createEl("span", { className: "pill pill-slate", text: "无冲突" }),
      );
    }

    const actionCell = createEl("td", { attrs: { "data-label": "操作" } });
    const actionsWrap = createEl("div", { className: "cell-actions" });

    if (existingWatch && existingWatch.status === "CONFIRMED") {
      actionsWrap.appendChild(
        createEl("span", { className: "pill pill-emerald", text: "已抢到" }),
      );
    } else if (existingWatch && existingWatch.status === "WATCHING") {
      actionsWrap.appendChild(
        createEl("span", { className: "pill pill-amber", text: "已在待抢" }),
      );
    } else if (
      existingWatch &&
      (existingWatch.status === "BLOCKED" ||
        existingWatch.status === "RETIRED_BY_CONFLICT" ||
        existingWatch.status === "STALE_BATCH")
    ) {
      const statusMeta = WATCH_STATUS_META[existingWatch.status] || {
        label: existingWatch.status,
        pillClass: "pill-slate",
      };
      actionsWrap.append(
        createEl("span", {
          className: `pill ${statusMeta.pillClass}`,
          text: statusMeta.label,
        }),
        createEl("button", {
          type: "button",
          className: "btn btn-secondary btn-xs",
          text: "恢复监控",
          disabled: ro,
          onClick: () => handleWatchRetry(existingWatch),
        }),
      );
    } else {
      actionsWrap.appendChild(
        createEl("button", {
          type: "button",
          className: "btn btn-primary btn-xs",
          text: "加入待抢",
          disabled: ro,
          onClick: () => openWatchAddDialog(course),
        }),
      );
    }
    actionCell.appendChild(actionsWrap);

    frag.appendChild(
      createEl(
        "tr",
        {},
        nameHeader,
        teacherCell,
        placeCell,
        seatCell,
        conflictCell,
        actionCell,
      ),
    );
  }
  tbody.appendChild(frag);
}

function populateConflictGroupDatalist() {
  const datalist = $("existing-conflict-groups");
  clearNode(datalist);
  const groups = new Set();
  for (const item of state.watchItems) {
    if (item.conflict_group_id) groups.add(item.conflict_group_id);
  }
  for (const grp of groups) {
    datalist.appendChild(createEl("option", { attrs: { value: grp } }));
  }
}

function openWatchAddDialog(course) {
  if (isReadOnlyRemote()) return;
  state.pendingWatchCourse = course;
  state.editingWatchItem = null;

  $("watch-add-title").textContent = "加入待抢清单";
  $("watch-add-confirm-btn").textContent = "确认加入待抢";
  $("watch-add-course-name").textContent = course.course_name;
  const typeLabel = COURSE_TYPE_LABELS[course.course_type_code] || course.course_type_code;
  $("watch-add-course-meta").textContent =
    `${typeLabel} · ${course.teacher_name || "未知教师"} · ${course.teaching_place || "未排地点"} · 余量 ${course.remain}/${course.capacity}`;

  const conflictWarn = $("watch-add-conflict-warn");
  if (course.is_conflict) {
    conflictWarn.textContent = `教务提示存在时间冲突：${course.conflict_desc || "与已选课程冲突"}`;
    conflictWarn.hidden = false;
  } else {
    conflictWarn.hidden = true;
    conflictWarn.textContent = "";
  }

  populateConflictGroupDatalist();
  $("watch-conflict-group").value = "";
  $("watch-add-dialog").showModal();
}

function openWatchEditGroupDialog(item) {
  if (isReadOnlyRemote()) return;
  state.pendingWatchCourse = null;
  state.editingWatchItem = item;

  $("watch-add-title").textContent = "修改互斥备选组";
  $("watch-add-confirm-btn").textContent = "保存分组修改";
  $("watch-add-course-name").textContent = item.course_name;
  const typeLabel = COURSE_TYPE_LABELS[item.course_type_code] || item.course_type_code;
  $("watch-add-course-meta").textContent =
    `${typeLabel} · ${item.teacher_name || "未知教师"} · ${item.teaching_class_id}`;

  const conflictWarn = $("watch-add-conflict-warn");
  conflictWarn.hidden = true;
  conflictWarn.textContent = "";

  populateConflictGroupDatalist();
  $("watch-conflict-group").value = item.conflict_group_id || "";
  $("watch-add-dialog").showModal();
}

async function handleWatchAddSubmit(event) {
  event.preventDefault();
  if (isReadOnlyRemote()) return;

  const groupId = $("watch-conflict-group").value.trim() || null;
  const confirmBtn = $("watch-add-confirm-btn");

  if (state.editingWatchItem) {
    const editing = state.editingWatchItem;
    confirmBtn.disabled = true;
    try {
      const updated = await apiFetch(`/api/watch/${editing.id}`, {
        method: "PATCH",
        body: { conflict_group_id: groupId },
      });
      upsertWatchItemLocal(updated);
      $("watch-add-dialog").close();
      state.editingWatchItem = null;
      showToast(
        groupId
          ? `已更新《${updated.course_name}》互斥组为「${groupId}」`
          : `已清除《${updated.course_name}》互斥组设置`,
        "success",
        2800,
      );
      scheduleLogsRefresh();
    } catch (err) {
      showToast(err.message || "更新互斥组失败", "error");
    } finally {
      confirmBtn.disabled = false;
    }
    return;
  }

  if (!state.pendingWatchCourse) return;
  const course = state.pendingWatchCourse;
  confirmBtn.disabled = true;

  try {
    const created = await apiFetch("/api/watch", {
      method: "POST",
      body: {
        teaching_class_id: course.teaching_class_id,
        course_number: course.course_number || "",
        course_name: course.course_name,
        teacher_name: course.teacher_name || "",
        course_type_code: course.course_type_code,
        teaching_place: course.teaching_place || "",
        credit: course.credit || "",
        conflict_group_id: groupId,
      },
    });
    upsertWatchItemLocal(created);
    $("watch-add-dialog").close();
    state.pendingWatchCourse = null;
    showToast(
      groupId
        ? `已加入待抢：《${created.course_name}》（互斥组：${groupId}）`
        : `已加入待抢：《${created.course_name}》`,
      "success",
    );
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "加入待抢清单失败", "error");
  } finally {
    confirmBtn.disabled = false;
  }
}

/* ==================== TAB 2: WATCH LIST ==================== */

async function loadWatchList() {
  const data = await apiFetch("/api/watch");
  state.watchItems = data.items || [];
  renderWatchTable();
  renderSearchTable();
  renderStaleBatchBanner();
}

function upsertWatchItemLocal(record) {
  if (!record || typeof record.id !== "number") return;
  const idx = state.watchItems.findIndex((item) => item.id === record.id);
  if (record.status === "REMOVED") {
    if (idx !== -1) state.watchItems.splice(idx, 1);
  } else if (idx === -1) {
    state.watchItems.push(record);
  } else {
    state.watchItems[idx] = record;
  }
  renderWatchTable();
  renderSearchTable();
  renderStaleBatchBanner();
}

function renderStaleBatchBanner() {
  const banner = $("stale-batch-banner");
  const textEl = $("stale-batch-text");
  const staleItems = state.watchItems.filter((item) => item.status === "STALE_BATCH");
  const staleCount = Math.max(
    staleItems.length,
    state.session ? Number(state.session.stale_batch_count || 0) : 0,
  );
  if (staleCount <= 0) {
    banner.hidden = true;
    textEl.textContent = "";
    return;
  }
  const activeName =
    (state.session && (state.session.batch_name || state.session.batch_code)) || "当前轮次";
  textEl.textContent = `共有 ${staleCount} 门待抢课程属于旧的选课轮次（与当前「${activeName}」不匹配），监控已自动跳过这些条目。请移除旧条目并在当前轮次重新查课添加。`;
  banner.hidden = false;
}

function renderWatchTable() {
  const counts = {
    WATCHING: 0,
    CONFIRMED: 0,
    RETIRED_BY_CONFLICT: 0,
    BLOCKED: 0,
    STALE_BATCH: 0,
  };
  for (const item of state.watchItems) {
    if (Object.hasOwn(counts, item.status)) {
      counts[item.status] += 1;
    }
  }

  const maxWatch = Number(state.settings.max_active_watch_items || 12);
  const quotaPill = $("watch-quota-pill");
  const quotaStat = $("watch-stat-quota");
  if (quotaStat) {
    quotaStat.textContent = `${counts.WATCHING} / ${maxWatch}`;
  }
  if (quotaPill) {
    quotaPill.className =
      counts.WATCHING >= maxWatch
        ? "pill pill-rose"
        : counts.WATCHING >= maxWatch - 2
          ? "pill pill-amber"
          : "pill pill-indigo";
  }

  $("watch-stat-watching").textContent = String(counts.WATCHING);
  $("watch-stat-confirmed").textContent = String(counts.CONFIRMED);
  $("watch-stat-retired").textContent = String(counts.RETIRED_BY_CONFLICT);
  $("watch-stat-blocked").textContent = String(counts.BLOCKED);
  $("watch-stat-stale").textContent = String(counts.STALE_BATCH);
  $("tab-watch-count").textContent = String(state.watchItems.length);

  const ro = isReadOnlyRemote();
  const cleanableCount = counts.RETIRED_BY_CONFLICT + counts.BLOCKED + counts.STALE_BATCH;
  const cleanupBtn = $("watch-cleanup-btn");
  if (cleanupBtn) {
    cleanupBtn.disabled = ro || cleanableCount <= 0;
    cleanupBtn.textContent =
      cleanableCount > 0 ? `清理非监控项 (${cleanableCount})` : "清理非监控项";
  }

  const tbody = $("watch-tbody");
  clearNode(tbody);

  if (state.watchItems.length === 0) {
    tbody.appendChild(
      createEl(
        "tr",
        { className: "empty-row" },
        createEl(
          "td",
          { attrs: { colspan: "7" } },
          "暂无待抢课程。",
          " ",
          createEl("button", {
            type: "button",
            className: "btn btn-primary btn-xs",
            text: "前往查课添加",
            onClick: () => {
              if (state.activateTabFn) state.activateTabFn("search");
            },
          }),
        ),
      ),
    );
    updateDocumentTitle();
    return;
  }

  const activeBatch = state.session ? state.session.batch_code : "";
  const frag = document.createDocumentFragment();

  for (let idx = 0; idx < state.watchItems.length; idx += 1) {
    const item = state.watchItems[idx];
    const statusMeta = WATCH_STATUS_META[item.status] || {
      label: item.status,
      pillClass: "pill-slate",
    };
    const typeLabel = COURSE_TYPE_LABELS[item.course_type_code] || item.course_type_code;

    const titleHeader = createEl(
      "th",
      { attrs: { scope: "row" } },
      createEl(
        "div",
        { className: "priority-title-row" },
        createEl("span", {
          className: "priority-rank",
          text: `#${idx + 1}`,
          attrs: { title: `抢课优先级第 ${idx + 1} 位` },
        }),
        createEl(
          "div",
          {},
          createEl("span", { className: "cell-title", text: item.course_name }),
          createEl("span", {
            className: "cell-sub mono-text",
            text: `${typeLabel} · ${item.teaching_class_id}`,
          }),
        ),
      ),
    );

    const teacherCell = createEl(
      "td",
      { attrs: { "data-label": "教师 / 地点" } },
      createEl("span", { text: item.teacher_name || "待定" }),
      item.teaching_place
        ? createEl("span", { className: "cell-sub", text: item.teaching_place })
        : null,
    );

    const groupCell = createEl(
      "td",
      { attrs: { "data-label": "互斥组" } },
      item.conflict_group_id
        ? createEl("span", { className: "pill pill-indigo", text: item.conflict_group_id })
        : createEl("span", { className: "muted-text", text: "—" }),
    );

    const hasSeatInfo =
      item.last_remain !== null &&
      item.last_remain !== undefined &&
      item.last_capacity !== null &&
      item.last_capacity !== undefined;
    const seatText = hasSeatInfo ? `${item.last_remain} / ${item.last_capacity}` : "待检查";

    const seatCell = createEl(
      "td",
      { attrs: { "data-label": "最新余量" } },
      createEl(
        "div",
        { className: "seat-cell-stack" },
        createEl("span", { className: "mono-badge", text: seatText }),
        hasSeatInfo ? createSeatMeter(item.last_remain, item.last_capacity) : null,
        item.last_checked_at
          ? createEl("span", {
              className: "cell-sub mono-text",
              text: `更新 ${formatClockTime(item.last_checked_at)}`,
            })
          : null,
      ),
    );

    const statusCell = createEl(
      "td",
      { attrs: { "data-label": "状态" } },
      createEl("span", {
        className: `pill ${statusMeta.pillClass}`,
        text: statusMeta.label,
      }),
      item.confirmed_at
        ? createEl("span", {
            className: "cell-sub mono-text",
            text: `核实 ${formatClockTime(item.confirmed_at)}`,
          })
        : null,
    );

    const messageCell = createEl("td", {
      attrs: { "data-label": "教务反馈" },
      text: item.last_message || "—",
    });

    const actionCell = createEl("td", { attrs: { "data-label": "操作" } });
    const actionsWrap = createEl("div", { className: "cell-actions" });

    if (state.watchItems.length > 1) {
      actionsWrap.appendChild(
        createEl(
          "span",
          { className: "priority-btn-group" },
          createEl("button", {
            type: "button",
            className: "btn btn-ghost btn-xs",
            text: "↑",
            disabled: ro || idx === 0,
            attrs: { title: "提高优先级", "aria-label": `提高《${item.course_name}》优先级` },
            onClick: () => handleWatchMove(idx, -1),
          }),
          createEl("button", {
            type: "button",
            className: "btn btn-ghost btn-xs",
            text: "↓",
            disabled: ro || idx === state.watchItems.length - 1,
            attrs: { title: "降低优先级", "aria-label": `降低《${item.course_name}》优先级` },
            onClick: () => handleWatchMove(idx, 1),
          }),
        ),
      );
    }

    if (item.status !== "CONFIRMED") {
      actionsWrap.appendChild(
        createEl("button", {
          type: "button",
          className: "btn btn-ghost btn-xs",
          text: "改组",
          disabled: ro,
          onClick: () => openWatchEditGroupDialog(item),
        }),
      );
    }

    const canRetry =
      (item.status === "BLOCKED" || item.status === "RETIRED_BY_CONFLICT") &&
      Boolean(activeBatch && item.batch_code === activeBatch);

    if (canRetry) {
      actionsWrap.appendChild(
        createEl("button", {
          type: "button",
          className: "btn btn-secondary btn-xs",
          text: "重试",
          disabled: ro,
          onClick: () => handleWatchRetry(item),
        }),
      );
    }

    actionsWrap.appendChild(
      createEl("button", {
        type: "button",
        className: "btn btn-ghost btn-xs btn-danger-text",
        text: "移除",
        disabled: ro,
        onClick: () => handleWatchDelete(item),
      }),
    );

    actionCell.appendChild(actionsWrap);

    const row = createEl(
      "tr",
      { className: item.status === "CONFIRMED" ? "row-confirmed" : "" },
      titleHeader,
      teacherCell,
      groupCell,
      seatCell,
      statusCell,
      messageCell,
      actionCell,
    );
    frag.appendChild(row);
  }
  tbody.appendChild(frag);
  updateDocumentTitle();
}

async function handleWatchMove(index, delta) {
  if (isReadOnlyRemote()) return;
  const targetIndex = index + delta;
  if (targetIndex < 0 || targetIndex >= state.watchItems.length) return;
  const reordered = [...state.watchItems];
  const [moved] = reordered.splice(index, 1);
  reordered.splice(targetIndex, 0, moved);
  const itemIds = reordered.map((it) => it.id);
  try {
    const data = await apiFetch("/api/watch/reorder", {
      method: "POST",
      body: { item_ids: itemIds },
    });
    state.watchItems = data.items || reordered;
    renderWatchTable();
  } catch (err) {
    showToast(err.message || "调整优先级失败", "error");
  }
}

async function handleWatchCleanup() {
  if (isReadOnlyRemote()) return;
  const btn = $("watch-cleanup-btn");
  if (btn) btn.disabled = true;
  try {
    const res = await apiFetch("/api/watch/cleanup", { method: "POST" });
    await loadWatchList();
    showToast(`已清理 ${res.removed_count} 条非监控条目。`, "info", 2600);
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "清理失败", "error");
    renderWatchTable();
  }
}

async function handleWatchRetry(item) {
  if (isReadOnlyRemote()) return;
  try {
    const updated = await apiFetch(`/api/watch/${item.id}/retry`, { method: "POST" });
    upsertWatchItemLocal(updated);
    showToast(`已将《${item.course_name}》恢复为监控中。`, "success", 2800);
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "重试失败", "error");
  }
}

async function handleWatchDelete(item) {
  if (isReadOnlyRemote()) return;
  try {
    await apiFetch(`/api/watch/${item.id}`, { method: "DELETE" });
    upsertWatchItemLocal({ ...item, status: "REMOVED" });
    showToast(`已从待抢清单移除《${item.course_name}》。`, "info", 2600);
    scheduleLogsRefresh();
  } catch (err) {
    showToast(err.message || "移除失败", "error");
  }
}

/* ==================== TAB 3: SELECTED COURSES & TIMETABLE ==================== */

async function loadSelectedAndTimetable({ silent = false, force = false } = {}) {
  if (state.selectedLoading) {
    if (force || (!state.selectedLoaded && state.selectedActiveSeq !== state.selectedSeq)) {
      state.selectedReloadPending = true;
    }
    return;
  }
  state.selectedLoading = true;
  state.selectedReloadPending = false;
  const seq = ++state.selectedSeq;
  state.selectedActiveSeq = seq;
  const refreshBtn = $("selected-refresh-btn");
  refreshBtn.disabled = true;
  if (!silent) showInlineNotice("selected-error", "");

  try {
    const selectedData = await apiFetch("/api/courses/selected");
    if (seq !== state.selectedSeq) return;
    state.selectedCourses = selectedData.items || [];
    state.totalCredits = Number(selectedData.total_credits || 0);
    renderSelectedTable();

    const ttData = await apiFetch("/api/courses/timetable");
    if (seq !== state.selectedSeq) return;
    state.timetable = {
      arranged: ttData.arranged || [],
      unarranged: ttData.unarranged || [],
    };
    state.selectedLoaded = true;
    renderSelectedTable();
    renderTimetable();
  } catch (err) {
    if (seq === state.selectedSeq && !silent) {
      showInlineNotice("selected-error", err.message || "加载已选课程或课表失败");
    }
  } finally {
    state.selectedLoading = false;
    refreshBtn.disabled = false;
    if (state.selectedReloadPending && state.stage === "workbench" && state.session?.state === "ACTIVE") {
      state.selectedReloadPending = false;
      loadSelectedAndTimetable({ silent: true });
    }
  }
}

function scheduleSelectedRefresh() {
  if (state.selectedRefreshTimer) {
    window.clearTimeout(state.selectedRefreshTimer);
  }
  state.selectedRefreshTimer = window.setTimeout(() => {
    state.selectedRefreshTimer = null;
    if (state.stage === "workbench" && state.session?.state === "ACTIVE") {
      loadSelectedAndTimetable({ silent: true, force: true });
    }
  }, 500);
}

function renderSelectedTable() {
  $("tab-selected-count").textContent = String(state.selectedCourses.length);
  $("selected-credits-badge").textContent = `总学分 ${state.totalCredits.toFixed(1)}`;

  const tbody = $("selected-tbody");
  clearNode(tbody);

  if (state.selectedCourses.length === 0) {
    tbody.appendChild(
      createEl(
        "tr",
        { className: "empty-row" },
        createEl("td", {
          text: state.selectedLoaded ? "当前选课轮次下暂无已选课程。" : "点击「刷新已选与课表」拉取权威已选列表。",
          attrs: { colspan: "6" },
        }),
      ),
    );
    return;
  }

  const frag = document.createDocumentFragment();
  for (const course of state.selectedCourses) {
    const nameHeader = createEl(
      "th",
      { attrs: { scope: "row" } },
      createEl("span", { className: "cell-title", text: course.course_name }),
      createEl("span", {
        className: "cell-sub mono-text",
        text: course.teaching_class_id,
      }),
    );

    const teacherCell = createEl("td", {
      attrs: { "data-label": "授课教师" },
      text: course.teacher_name || "—",
    });

    const metaParts = [course.course_type_name, course.campus_name].filter(Boolean);
    const typeCell = createEl("td", {
      attrs: { "data-label": "类别 / 校区" },
      text: metaParts.join(" · ") || "—",
    });

    const placeCell = createEl("td", {
      attrs: { "data-label": "上课时间地点" },
      text: course.teaching_place || "—",
    });

    const creditCell = createEl(
      "td",
      { attrs: { "data-label": "学分" } },
      createEl("span", { className: "mono-badge", text: course.credit || "0" }),
    );

    const conflictCell = createEl("td", { attrs: { "data-label": "冲突提示" } });
    if (course.is_conflict) {
      conflictCell.append(
        createEl("span", { className: "pill pill-rose", text: "冲突" }),
        course.conflict_desc
          ? createEl("span", { className: "cell-sub", text: course.conflict_desc })
          : null,
      );
    } else {
      conflictCell.appendChild(
        createEl("span", { className: "pill pill-emerald", text: "正常" }),
      );
    }

    frag.appendChild(
      createEl(
        "tr",
        {},
        nameHeader,
        teacherCell,
        typeCell,
        placeCell,
        creditCell,
        conflictCell,
      ),
    );
  }
  tbody.appendChild(frag);
}

function renderTimetable() {
  const tbody = $("timetable-tbody");
  clearNode(tbody);

  const arranged = state.timetable.arranged || [];
  let maxSection = 12;
  for (const entry of arranged) {
    if (entry.end_section > maxSection) maxSection = entry.end_section;
  }

  // Group entries by (day_of_week, begin_section) while tracking covered slots for rowSpan.
  const startsAt = new Map();
  const occupied = new Set();

  for (const entry of arranged) {
    const day = Number(entry.day_of_week);
    const begin = Number(entry.begin_section);
    const end = Math.max(begin, Number(entry.end_section));
    if (day < 1 || day > 7 || begin < 1) continue;

    const key = `${day}:${begin}`;
    if (!startsAt.has(key)) {
      startsAt.set(key, []);
    }
    startsAt.get(key).push({ ...entry, begin, end });
  }

  for (let sec = 1; sec <= maxSection; sec += 1) {
    const tr = createEl("tr");
    tr.appendChild(createEl("th", { className: "tt-sec-cell", text: String(sec), attrs: { scope: "row" } }));

    for (let day = 1; day <= 7; day += 1) {
      const cellKey = `${day}:${sec}`;
      if (occupied.has(cellKey)) continue;

      const entries = startsAt.get(cellKey);
      if (!entries || entries.length === 0) {
        tr.appendChild(createEl("td"));
        continue;
      }

      // Use max span among entries starting at this cell unless a later cell also starts an entry.
      let span = 1;
      for (const item of entries) {
        const wanted = Math.max(1, item.end - sec + 1);
        if (wanted > span) span = wanted;
      }
      for (let s = sec + 1; s < sec + span; s += 1) {
        if (startsAt.has(`${day}:${s}`)) {
          span = s - sec;
          break;
        }
      }
      for (let s = sec + 1; s < sec + span; s += 1) {
        occupied.add(`${day}:${s}`);
      }

      const td = createEl("td", {
        attrs: span > 1 ? { rowspan: String(span) } : undefined,
      });
      for (const item of entries) {
        const card = createEl(
          "div",
          { className: "tt-slot-card" },
          createEl("span", { className: "tt-slot-title", text: item.course_name }),
          item.teacher_name
            ? createEl("span", { className: "tt-slot-meta", text: item.teacher_name })
            : null,
          item.teaching_place
            ? createEl("span", { className: "tt-slot-meta", text: item.teaching_place })
            : null,
          item.weeks
            ? createEl("span", { className: "tt-slot-meta mono-text", text: item.weeks })
            : null,
        );
        td.appendChild(card);
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }

  const unarranged = state.timetable.unarranged || [];
  const unarrangedBox = $("unarranged-section");
  const unarrangedList = $("unarranged-list");
  clearNode(unarrangedList);

  if (unarranged.length === 0) {
    unarrangedBox.hidden = true;
    return;
  }

  unarrangedBox.hidden = false;
  for (const item of unarranged) {
    const name = item.courseName || item.KCM || item.course_name || "未命名课程";
    const teacher = item.teacherName || item.SKJS || item.teacher_name || "";
    const credit = item.credit || item.XF || "";
    const remark = item.remark || item.BZ || item.teachingPlace || "";
    const details = [teacher, credit ? `${credit} 学分` : "", remark].filter(Boolean).join(" · ");
    unarrangedList.appendChild(
      createEl(
        "li",
        {},
        createEl("strong", { text: name }),
        details ? createEl("span", { className: "muted-text", text: ` — ${details}` }) : null,
      ),
    );
  }
}

/* ==================== AUDIT LOGS & SSE STREAM ==================== */

function setupLogFilters() {
  const chips = document.querySelectorAll(".filter-chip");
  for (const chip of chips) {
    chip.addEventListener("click", () => {
      state.logLevel = chip.dataset.logLevel || "ALL";
      for (const other of chips) {
        other.setAttribute("aria-pressed", String(other === chip));
      }
      loadLogs();
    });
  }
}

async function loadLogs() {
  const params = new URLSearchParams({ limit: "200" });
  if (state.logLevel && state.logLevel !== "ALL") {
    params.set("level", state.logLevel);
  }
  try {
    const data = await apiFetch(`/api/logs?${params.toString()}`, { handle401: false });
    state.logs = data.items || [];
    renderLogs();
  } catch {
    // Ignore transient log poll errors.
  }
}

function scheduleLogsRefresh() {
  if (state.logsRefreshTimer) return;
  state.logsRefreshTimer = window.setTimeout(() => {
    state.logsRefreshTimer = null;
    loadLogs();
  }, 220);
}

function renderLogs() {
  const list = $("logs-list");
  clearNode(list);

  if (state.logs.length === 0) {
    list.appendChild(createEl("li", { className: "log-empty", text: "暂无匹配的审计日志。" }));
    return;
  }

  const frag = document.createDocumentFragment();
  for (const entry of state.logs) {
    const level = (entry.level || "INFO").toUpperCase();
    let entryClass = "log-entry";
    if (entry.event_type === "course_confirmed") {
      entryClass += " log-entry-confirmed";
    } else if (level === "WARN") {
      entryClass += " log-entry-warn";
    } else if (level === "ERROR") {
      entryClass += " log-entry-error";
    }

    let pillClass = "pill-slate";
    if (entry.event_type === "course_confirmed") pillClass = "pill-emerald";
    else if (level === "WARN") pillClass = "pill-amber";
    else if (level === "ERROR") pillClass = "pill-rose";

    const metaRow = createEl(
      "div",
      { className: "log-entry-meta" },
      createEl(
        "span",
        {},
        createEl("span", { className: `pill ${pillClass}`, text: level }),
        " ",
        createEl("span", { className: "mono-text", text: entry.event_type }),
      ),
      createEl("span", { className: "mono-text", text: formatDateTime(entry.ts) }),
    );

    const msgRow = createEl("div", { className: "log-entry-msg", text: entry.message });
    const tcRow = entry.teaching_class_id
      ? createEl("div", {
          className: "cell-sub mono-text",
          text: `教学班：${entry.teaching_class_id}`,
        })
      : null;

    frag.appendChild(createEl("li", { className: entryClass }, metaRow, msgRow, tcRow));
  }
  list.appendChild(frag);
}

function setSseIndicator(mode, text) {
  const pill = $("sse-status-pill");
  pill.className = `sse-pill sse-${mode}`;
  $("sse-status-text").textContent = text;
}

function disconnectSse() {
  if (state.eventSource) {
    state.eventSource.close();
    state.eventSource = null;
  }
  setSseIndicator("disconnected", "未连接");
}

function parseSsePayload(event) {
  try {
    const envelope = JSON.parse(event.data);
    return envelope && typeof envelope === "object" ? envelope.payload : null;
  } catch {
    return null;
  }
}

function connectSse() {
  if (state.eventSource) return;
  setSseIndicator("connecting", "连接中…");

  const source = new EventSource("/api/events");
  state.eventSource = source;

  source.addEventListener("open", () => {
    setSseIndicator("connected", "实时已连");
  });

  source.addEventListener("error", () => {
    if (source.readyState === EventSource.CLOSED) {
      setSseIndicator("disconnected", "连接断开");
    } else {
      setSseIndicator("connecting", "重连中…");
    }
  });

  function handleSessionTransition(snap, prevBatchCode, { fromSnapshot = false } = {}) {
    const batchChanged = Boolean(
      prevBatchCode && snap.batch_code && prevBatchCode !== snap.batch_code,
    );

    if (snap.state === "ACTIVE") {
      const reloginDialog = $("relogin-dialog");
      if (reloginDialog.open) reloginDialog.close();
      if (state.stage === "login" && isPreflightAcknowledged()) {
        enterWorkbench();
      } else if (state.stage === "workbench" && batchChanged) {
        clearWorkbenchSessionData();
        if (!fromSnapshot) {
          loadWatchList().catch(() => {});
        }
        if (state.activeTab === "selected") {
          loadSelectedAndTimetable({ silent: true, force: true });
        }
      }
    } else if (snap.state === "EXPIRED") {
      if (state.stage === "workbench") {
        triggerAuthExpiredUi("教务选课会话已过期，监控已自动暂停，请重新输入验证码登录。");
      }
    } else if (snap.state === "LOGGED_OUT") {
      if (state.stage === "workbench") {
        const reloginDialog = $("relogin-dialog");
        if (reloginDialog.open) reloginDialog.close();
        clearWorkbenchSessionData();
        enterLoginView();
      }
    }
  }

  source.addEventListener("snapshot", (event) => {
    const payload = parseSsePayload(event);
    if (!payload) return;
    setSseIndicator("connected", "实时已连");

    const prevBatchCode = state.session ? state.session.batch_code : "";
    if (payload.session) {
      state.session = payload.session;
      renderSessionBar();
    }
    if (payload.monitor) {
      state.monitor = payload.monitor;
      renderMonitorBar();
    }
    if (Array.isArray(payload.watch_items)) {
      state.watchItems = payload.watch_items;
      renderWatchTable();
      renderSearchTable();
      renderStaleBatchBanner();
    }
    if (payload.settings) {
      state.settings = payload.settings;
      renderMonitorBar();
    }
    if (payload.session) {
      handleSessionTransition(payload.session, prevBatchCode, { fromSnapshot: true });
    }
    scheduleLogsRefresh();
  });

  source.addEventListener("session_updated", (event) => {
    const snap = parseSsePayload(event);
    if (!snap) return;
    const prevBatchCode = state.session ? state.session.batch_code : "";
    state.session = snap;
    renderSessionBar();
    handleSessionTransition(snap, prevBatchCode, { fromSnapshot: false });
    scheduleLogsRefresh();
  });

  source.addEventListener("auth_expired", (event) => {
    const payload = parseSsePayload(event);
    playBeep("expired");
    const reason =
      (payload && payload.reason) ||
      "教务系统返回登录失效信号，后台监控已自动暂停。";
    showToast("会话已过期，请立即重新输入验证码登录以恢复监控。", "error", 7000);
    sendDesktopNotification("教务会话已过期", reason, "ynu-auth-expired");
    if (state.stage === "workbench") {
      triggerAuthExpiredUi(reason);
    }
    scheduleLogsRefresh();
  });

  source.addEventListener("monitor_updated", (event) => {
    const mon = parseSsePayload(event);
    if (!mon) return;
    const prevState = state.monitor ? state.monitor.state : null;
    state.monitor = mon;
    renderMonitorBar();
    if (prevState !== mon.state) {
      if (mon.state === "PAUSED_RATE_LIMITED") {
        playBeep("expired");
        const msg = mon.pause_reason || "触发限流保护，监控已自动暂停。";
        showToast(msg, "error", 7000);
        sendDesktopNotification("选课助手已触发限流保护", msg, "ynu-rate-limited");
      }
      scheduleLogsRefresh();
    }
  });

  source.addEventListener("watch_updated", (event) => {
    const record = parseSsePayload(event);
    if (!record) return;
    upsertWatchItemLocal(record);
    scheduleLogsRefresh();
  });

  source.addEventListener("watch_reordered", (event) => {
    const payload = parseSsePayload(event);
    const items = Array.isArray(payload) ? payload : payload && payload.items;
    if (!Array.isArray(items)) return;
    state.watchItems = items;
    renderWatchTable();
    renderSearchTable();
    renderStaleBatchBanner();
  });

  source.addEventListener("window_opened", () => {
    playBeep("confirmed");
    showToast("已到达选课开放时间，监控已自动切换为运行中！", "success", 5000);
    sendDesktopNotification(
      "选课窗口已开放！",
      "监控已自动切换为运行状态，正在礼貌巡检目标课程余量。",
      "ynu-window-opened",
    );
    scheduleLogsRefresh();
  });

  source.addEventListener("upstream_recovered", () => {
    showToast("教务系统已恢复正常响应，监控已自动切回正常节奏。", "success", 4500);
    sendDesktopNotification(
      "教务系统已恢复！",
      "助手已自动结束低频重连并恢复正常余量监控。",
      "ynu-upstream-recovered",
    );
    scheduleLogsRefresh();
  });

  source.addEventListener("course_confirmed", (event) => {
    const record = parseSsePayload(event);
    if (!record) return;
    upsertWatchItemLocal(record);
    playBeep("confirmed");
    const courseLabel = record.course_name || record.teaching_class_id;
    showToast(`已抢到并核实保留：《${courseLabel}》！`, "success", 9000);
    sendDesktopNotification(
      "抢课成功并已核实保留！",
      `《${courseLabel}》已确认出现在教务权威已选课表中。`,
      `ynu-confirmed-${record.teaching_class_id}`,
    );
    scheduleLogsRefresh();
    scheduleSelectedRefresh();
    if (state.preflight && state.preflight.mode === "mock") {
      loadMockState();
    }
  });

  source.addEventListener("settings_updated", (event) => {
    const settings = parseSsePayload(event);
    if (!settings) return;
    state.settings = settings;
    renderMonitorBar();
  });

  source.addEventListener("runtime_updated", () => {
    loadRuntimeInfo();
  });

  source.addEventListener("keep_awake_updated", (event) => {
    const status = parseSsePayload(event);
    if (!status || !state.runtimeInfo) return;
    state.runtimeInfo.keep_awake = status;
    renderRuntimeInfo();
  });

  source.addEventListener("server_shutdown", () => {
    showShutdownCompletedState();
  });
}

/* ==================== BOOT & EVENT WIRING ==================== */

function setupKeyboardShortcuts() {
  document.addEventListener("keydown", (event) => {
    if (state.stage !== "workbench") return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (document.querySelector("dialog[open]")) return;

    const target = event.target;
    if (
      target instanceof HTMLElement &&
      (target.tagName === "INPUT" ||
        target.tagName === "TEXTAREA" ||
        target.tagName === "SELECT" ||
        target.isContentEditable)
    ) {
      return;
    }

    if (event.key === "/") {
      event.preventDefault();
      if (state.activateTabFn) state.activateTabFn("search");
      const input = $("search-keyword");
      if (input) {
        input.focus();
        input.select();
      }
    } else if (event.key === "1") {
      if (state.activateTabFn) state.activateTabFn("search");
    } else if (event.key === "2") {
      if (state.activateTabFn) state.activateTabFn("watch");
    } else if (event.key === "3") {
      if (state.activateTabFn) state.activateTabFn("selected");
    }
  });
}

function bindEvents() {
  setupDialogEnhancements();
  setupThemeControls();
  setupTabs();
  setupSearchControls();
  setupLogFilters();
  setupKeyboardShortcuts();

  bindPasswordToggle("login-password", "login-toggle-password-btn");
  bindPasswordToggle("relogin-password", "relogin-toggle-password-btn");

  // Stage 0: LAN PIN
  $("lan-pin-form").addEventListener("submit", handleLanPinSubmit);

  // Stage 1: Preflight & zero-terminal controls
  $("preflight-recheck-btn").addEventListener("click", () => loadPreflight());
  $("pf-copy-cmd-btn").addEventListener("click", copyKeepAwakeCommand);
  $("pf-autowatch-btn").addEventListener("click", togglePreflightAutoWatch);
  $("preflight-enter-btn").addEventListener("click", handleEnterFromPreflight);
  $("mode-real-btn").addEventListener("click", () => handleSwitchMode(false));
  $("mode-mock-btn").addEventListener("click", () => handleSwitchMode(true));
  $("pf-keep-awake-toggle-btn").addEventListener("click", handleToggleKeepAwake);
  $("pf-device-access-btn").addEventListener("click", openDeviceAccessDialog);
  $("pf-shutdown-btn").addEventListener("click", () => $("shutdown-dialog").showModal());

  // Device access & shutdown modals
  $("device-access-close-btn").addEventListener("click", () => $("device-access-dialog").close());
  $("device-access-close-x").addEventListener("click", () => $("device-access-dialog").close());
  $("device-copy-local-btn").addEventListener("click", () => {
    copyTextSafe($("device-local-url").textContent, "本机访问地址已复制");
  });
  $("device-copy-lan-btn").addEventListener("click", () => {
    copyTextSafe($("device-lan-url").textContent, "手机局域网访问地址已复制");
  });
  $("shutdown-cancel-btn").addEventListener("click", () => $("shutdown-dialog").close());
  $("shutdown-close-x").addEventListener("click", () => $("shutdown-dialog").close());
  $("shutdown-confirm-btn").addEventListener("click", handleConfirmShutdown);

  // Stage 2: Login
  $("login-retry-restore-btn").addEventListener("click", handleRetrySessionRestore);
  $("login-open-preflight-btn").addEventListener("click", async () => {
    switchStage("preflight");
    await loadPreflight();
  });
  $("login-captcha-img-btn").addEventListener("click", () => fetchCaptcha("login"));
  $("login-captcha-refresh-btn").addEventListener("click", () => fetchCaptcha("login"));
  $("login-form").addEventListener("submit", handleLoginSubmit);

  // Re-login modal & expired banner
  $("banner-relogin-btn").addEventListener("click", () => openReloginDialog());
  $("relogin-close-btn").addEventListener("click", () => $("relogin-dialog").close());
  $("relogin-captcha-img-btn").addEventListener("click", () => fetchCaptcha("relogin"));
  $("relogin-captcha-refresh-btn").addEventListener("click", () => fetchCaptcha("relogin"));
  $("relogin-form").addEventListener("submit", handleReloginSubmit);

  // Stage 3: Workbench header & controls
  $("batch-select").addEventListener("change", handleBatchSelectChange);
  $("refresh-batches-btn").addEventListener("click", handleRefreshBatches);
  $("monitor-primary-btn").addEventListener("click", handleMonitorPrimaryAction);
  $("monitor-skip-wait-btn").addEventListener("click", handleMonitorSkipWindowWait);
  $("monitor-schedule-btn").addEventListener("click", openScheduleDialog);
  $("schedule-form").addEventListener("submit", handleScheduleSubmit);
  $("schedule-cancel-btn").addEventListener("click", () => $("schedule-dialog").close());
  $("schedule-close-x").addEventListener("click", () => $("schedule-dialog").close());
  $("schedule-quick-1m").addEventListener("click", () => {
    $("schedule-datetime").value = formatDateTimeLocalInput(new Date(Date.now() + 60_000));
  });
  $("schedule-quick-5m").addEventListener("click", () => {
    $("schedule-datetime").value = formatDateTimeLocalInput(new Date(Date.now() + 300_000));
  });
  $("schedule-use-batch-btn").addEventListener("click", () => {
    const batch = getActiveBatchInfo();
    if (!batch || !batch.begin_time) return;
    const normalized = String(batch.begin_time).trim().replace(" ", "T");
    const parsed = new Date(normalized);
    if (!Number.isNaN(parsed.getTime())) {
      $("schedule-datetime").value = formatDateTimeLocalInput(parsed);
    }
  });
  $("open-settings-btn").addEventListener("click", openSettingsDialog);
  $("wb-keep-awake-btn").addEventListener("click", handleToggleKeepAwake);
  $("wb-device-access-btn").addEventListener("click", openDeviceAccessDialog);
  $("wb-mode-switch-btn").addEventListener("click", () => {
    const currentlyMock = state.runtimeInfo?.mode === "mock";
    handleSwitchMode(!currentlyMock);
  });
  $("wb-shutdown-btn").addEventListener("click", () => $("shutdown-dialog").showModal());
  $("wb-open-preflight-btn").addEventListener("click", async () => {
    switchStage("preflight");
    await loadPreflight();
  });
  $("logout-btn").addEventListener("click", handleLogout);

  $("sound-toggle-btn").addEventListener("click", () => {
    state.soundEnabled = !state.soundEnabled;
    saveSoundPreference(state.soundEnabled);
    updateSoundButton();
    if (state.soundEnabled) playBeep("confirmed");
  });
  updateSoundButton();

  // Watch add & settings modals
  $("watch-add-form").addEventListener("submit", handleWatchAddSubmit);
  $("watch-add-cancel-btn").addEventListener("click", () => $("watch-add-dialog").close());
  $("watch-add-cancel-x").addEventListener("click", () => $("watch-add-dialog").close());

  $("settings-form").addEventListener("submit", handleSettingsSubmit);
  $("settings-cancel-btn").addEventListener("click", () => $("settings-dialog").close());
  $("settings-close-x").addEventListener("click", () => $("settings-dialog").close());
  $("settings-notify-btn").addEventListener("click", toggleDesktopNotifications);
  $("settings-min-sec").addEventListener("input", syncSettingsPresetHighlight);
  $("settings-max-sec").addEventListener("input", syncSettingsPresetHighlight);
  for (const presetBtn of document.querySelectorAll(".preset-btn")) {
    presetBtn.addEventListener("click", () => {
      if (isReadOnlyRemote()) return;
      $("settings-min-sec").value = presetBtn.dataset.min || "10";
      $("settings-max-sec").value = presetBtn.dataset.max || "18";
      syncSettingsPresetHighlight();
    });
  }
  updateNotifyButton();

  // Tab refresh & watch-list ergonomics
  $("watch-cleanup-btn").addEventListener("click", handleWatchCleanup);
  $("watch-refresh-btn").addEventListener("click", () => loadWatchList());
  $("selected-refresh-btn").addEventListener("click", () => loadSelectedAndTimetable());
  $("logs-refresh-btn").addEventListener("click", () => loadLogs());

  // Mock toolbar
  $("mock-release-btn").addEventListener("click", () => runMockAction("release"));
  $("mock-ghost-btn").addEventListener("click", () => runMockAction("ghost"));
  $("mock-expire-btn").addEventListener("click", () => runMockAction("expire"));
  $("mock-ratelimit-btn").addEventListener("click", () => runMockAction("ratelimit"));
  $("mock-crash-btn").addEventListener("click", () => runMockAction("crash"));
  $("mock-window-btn").addEventListener("click", () => runMockAction("window"));
  $("mock-switch-batch-btn").addEventListener("click", () => runMockAction("switch-batch"));
  $("mock-refresh-btn").addEventListener("click", () => loadMockState());

  window.addEventListener("beforeunload", () => disconnectSse());
}

async function proceedAfterLanAuth() {
  switchStage("preflight");
  const [report] = await Promise.all([loadPreflight(), loadRuntimeInfo()]);
  connectSse();

  if (!report || !report.ready_for_login) {
    return;
  }

  // Always show Preflight Gate on fresh browser sessions.
  if (!isPreflightAcknowledged()) {
    return;
  }

  try {
    const snap = await apiFetch("/api/auth/status");
    state.session = snap;
    if (snap.state === "ACTIVE") {
      await enterWorkbench();
    } else {
      await enterLoginView();
    }
  } catch {
    // Stay on preflight if session status could not be loaded.
  }
}

async function boot() {
  bindEvents();

  try {
    const lanStatus = await apiFetch("/api/lan-auth/status", { handle401: false });
    state.lanAuth = lanStatus;
    applyReadOnlyUiState();

    if (lanStatus.lan_enabled && !lanStatus.authenticated) {
      openLanPinDialog();
      return;
    }
  } catch (err) {
    showInlineNotice(
      "preflight-error",
      err.message || "无法获取服务认证状态，请检查本地服务是否启动。",
    );
    $("preflight-loading").hidden = true;
    return;
  }

  await proceedAfterLanAuth();
}

document.addEventListener("DOMContentLoaded", () => {
  boot();
});
