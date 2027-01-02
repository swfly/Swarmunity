/* Subpath-aware API & utilities for Zhongling (works identically at `/` and `/zl/`). */
import { isEnglish, tr } from "./i18n";

const STATE_LABELS_ZH = {
  waiting_input: "等你输入",
  waiting_approval: "等你批准",
  error: "执行报错",
  running: "运行中",
  hibernated: "已休眠",
  manual: "手动计划",
};
const STATE_LABELS_EN = {
  waiting_input: "Waiting",
  waiting_approval: "Needs Approval",
  error: "Error",
  running: "Running",
  hibernated: "Hibernated",
  manual: "Manual",
};
export const STATE_LABELS = new Proxy(STATE_LABELS_ZH, {
  get(_target, prop) {
    return (isEnglish() ? STATE_LABELS_EN : STATE_LABELS_ZH)[prop];
  },
});

const IDEA_STATUS_LABELS_ZH = {
  draft: "草稿",
  ready: "排队待发",
  sent: "已发出",
  done: "已完成",
};
const IDEA_STATUS_LABELS_EN = {
  draft: "Draft",
  ready: "Queued",
  sent: "Sent",
  done: "Done",
};
export const IDEA_STATUS_LABELS = new Proxy(IDEA_STATUS_LABELS_ZH, {
  get(_target, prop) {
    return (isEnglish() ? IDEA_STATUS_LABELS_EN : IDEA_STATUS_LABELS_ZH)[prop];
  },
});

export const BASE_PATH = (() => {
  const p = window.location.pathname || "/";
  const idx = p.lastIndexOf("/");
  return idx >= 0 ? p.slice(0, idx + 1) : "/";
})();

export function appUrl(path) {
  const s = String(path || "");
  if (/^https?:\/\//i.test(s) || s.startsWith("data:")) return s;
  return BASE_PATH + s.replace(/^\/+/, "");
}

const SNAP_CACHE_KEY = `zl_snap_cache_v1:${BASE_PATH}`;
const BRAND_CACHE_KEY = `zl_brand_cache_v1:${BASE_PATH}`;
const SNAP_CACHE_MAX_AGE_MS = 24 * 60 * 60 * 1000;

export function loadCachedSnapshot() {
  try {
    const raw = localStorage.getItem(SNAP_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    const ts = Number(parsed.cached_at || 0);
    if (!ts || Date.now() - ts > SNAP_CACHE_MAX_AGE_MS) {
      localStorage.removeItem(SNAP_CACHE_KEY);
      return null;
    }
    const snap = parsed.snapshot;
    if (!snap || typeof snap !== "object" || !Array.isArray(snap.items)) return null;
    return snap;
  } catch (_) {
    return null;
  }
}

export function saveCachedSnapshot(snap) {
  if (!snap || typeof snap !== "object" || !Array.isArray(snap.items)) return;
  try {
    const slimItems = snap.items.map((item) => {
      if (!item || typeof item !== "object") return item;
      const w = item.worker;
      if (w && typeof w === "object" && w.streaming_message) {
        return { ...item, worker: { ...w, streaming_message: null } };
      }
      return item;
    });
    const payload = JSON.stringify({
      cached_at: Date.now(),
      snapshot: { ...snap, items: slimItems, slim: true },
    });
    if (payload.length <= 350000) {
      localStorage.setItem(SNAP_CACHE_KEY, payload);
    }
  } catch (_) {}
}

export function loadCachedBrand() {
  try {
    const raw = localStorage.getItem(BRAND_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (_) {
    return null;
  }
}

export function saveCachedBrand(cfg) {
  if (!cfg || typeof cfg !== "object") return;
  try {
    localStorage.setItem(BRAND_CACHE_KEY, JSON.stringify(cfg));
  } catch (_) {}
}

export function clearCachedSnapshot() {
  try {
    localStorage.removeItem(SNAP_CACHE_KEY);
    localStorage.removeItem(BRAND_CACHE_KEY);
  } catch (_) {}
}

let _activeBrandConfig = null;

export function setActiveBrandConfig(cfg) {
  _activeBrandConfig = cfg && typeof cfg === "object" ? cfg : null;
}

export function getBrandAssets(undercover = false, overrideCfg = null) {
  const cfg = overrideCfg || _activeBrandConfig || {};
  const hidePortrait = Boolean(cfg.hide_portrait);
  const hideTvhead = Boolean(cfg.hide_tvhead);
  const tvheadRaw = hideTvhead ? "" : String(cfg.tvhead_url || "").trim();
  const tvhead = tvheadRaw ? appUrl(tvheadRaw) : "";
  if (undercover) {
    const ucPortraitRaw = hidePortrait ? "" : String(cfg.undercover_portrait_url || "").trim();
    return {
      name: cfg.undercover_name || tr("工作台", "Workspace"),
      assistantName: cfg.undercover_assistant_name || tr("系统助理", "Assistant"),
      shortTab: cfg.undercover_short_tab || tr("助理", "Assistant"),
      railTag: cfg.undercover_rail_tag || "WORKSPACE",
      docTitle: cfg.undercover_doc_title || tr("Swarmunity Workspace — 多代理工作台", "Swarmunity Workspace"),
      avatar: appUrl(cfg.undercover_avatar_url || "static/assets/swarmunity_undercover.svg"),
      portrait: ucPortraitRaw ? appUrl(ucPortraitRaw) : "",
      tvhead,
      hideTvhead: hideTvhead || !tvhead,
    };
  }
  const portraitRaw = hidePortrait ? "" : String(cfg.portrait_url || "").trim();
  const rawAvatarUrl = String(cfg.avatar_url || "").trim();
  const normalizedAvatarUrl =
    !rawAvatarUrl || rawAvatarUrl === "static/assets/swarmunity_avatar.svg"
      ? "static/assets/swarmunity_avatar.svg?v=3"
      : rawAvatarUrl;
  return {
    name: cfg.name || "Swarmunity",
    assistantName: cfg.assistant_name || tr("Swarmunity 助理", "Swarmunity Assistant"),
    shortTab: cfg.short_tab || tr("助理", "Assistant"),
    railTag: cfg.rail_tag || "SWARMUNITY",
    docTitle: cfg.doc_title || tr("Swarmunity — 多 Agent 托管指挥台", "Swarmunity — Multi-Agent Swarm Cockpit"),
    avatar: appUrl(normalizedAvatarUrl),
    portrait: portraitRaw ? appUrl(portraitRaw) : "",
    tvhead,
    hideTvhead: hideTvhead || !tvhead,
  };
}

export async function api(url, options = {}) {
  const res = await fetch(appUrl(url), {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (res.status === 401) {
    clearCachedSnapshot();
    const isE2eeHost =
      import.meta.env.VITE_TRUSTED_E2EE_SHELL === "1" ||
      (typeof window !== "undefined" &&
        (window.location.hostname.endsWith(".github.io") ||
          new URLSearchParams(window.location.search).get("e2ee") === "1"));
    if (!isE2eeHost) {
      window.location.href = appUrl("login");
    }
    throw new Error(tr("登录已失效，请重新连接", "Session expired, please reconnect"));
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    let e2eeReq = res.status === 426;
    try {
      const err = await res.json();
      if (err.detail) {
        if (typeof err.detail === "string") {
          msg = err.detail;
        } else if (Array.isArray(err.detail)) {
          msg = err.detail.map((d) => (typeof d === "string" ? d : d?.msg || JSON.stringify(d))).join("; ");
        } else {
          msg = JSON.stringify(err.detail);
        }
      }
      if (err.e2ee_required) e2eeReq = true;
    } catch (_) {}
    if (e2eeReq && typeof window !== "undefined") {
      clearCachedSnapshot();
      try {
        window.dispatchEvent(new CustomEvent("swarmunity:e2ee-required", { detail: { detail: msg } }));
      } catch (_) {}
    }
    const error = new Error(msg);
    error.status = res.status;
    if (e2eeReq) error.e2eeRequired = true;
    throw error;
  }
  return res.json();
}

export async function apiConditional(url, etagRef) {
  const headers = {};
  if (etagRef?.current) {
    headers["If-None-Match"] = etagRef.current;
  }
  const res = await fetch(appUrl(url), { headers, cache: "no-store" });
  if (res.status === 401) {
    clearCachedSnapshot();
    const isE2eeHost =
      import.meta.env.VITE_TRUSTED_E2EE_SHELL === "1" ||
      (typeof window !== "undefined" &&
        (window.location.hostname.endsWith(".github.io") ||
          new URLSearchParams(window.location.search).get("e2ee") === "1"));
    if (!isE2eeHost) {
      window.location.href = appUrl("login");
    }
    throw new Error(tr("登录已失效，请重新连接", "Session expired, please reconnect"));
  }
  if (res.status === 304) {
    return { notModified: true, data: null };
  }
  if (res.status === 426) {
    let msg = tr("本机已开启强制全加密模式，请通过 GitHub 公开可信前端加密访问", "Strict E2EE is enabled on this host");
    try {
      const err = await res.json();
      if (err?.detail) msg = err.detail;
    } catch (_) {}
    clearCachedSnapshot();
    if (typeof window !== "undefined") {
      try {
        window.dispatchEvent(new CustomEvent("swarmunity:e2ee-required", { detail: { detail: msg } }));
      } catch (_) {}
    }
    const error = new Error(msg);
    error.status = 426;
    error.e2eeRequired = true;
    throw error;
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    let e2eeReq = res.status === 426;
    try {
      const err = await res.json();
      if (err.detail) {
        if (typeof err.detail === "string") {
          msg = err.detail;
        } else if (Array.isArray(err.detail)) {
          msg = err.detail.map((d) => (typeof d === "string" ? d : d?.msg || JSON.stringify(d))).join("; ");
        } else {
          msg = JSON.stringify(err.detail);
        }
      }
      if (err.e2ee_required) e2eeReq = true;
    } catch (_) {}
    if (e2eeReq && typeof window !== "undefined") {
      clearCachedSnapshot();
      try {
        window.dispatchEvent(new CustomEvent("swarmunity:e2ee-required", { detail: { detail: msg } }));
      } catch (_) {}
    }
    const error = new Error(msg);
    error.status = res.status;
    if (e2eeReq) error.e2eeRequired = true;
    throw error;
  }
  const nextEtag = res.headers.get("etag");
  if (etagRef && nextEtag) etagRef.current = nextEtag;
  return { notModified: false, data: await res.json() };
}

const DEFAULT_ENGINE_META = {
  agy: {
    id: "agy",
    name: "agy",
    protocol: "acp",
    icon: "sparkle",
    default_mode: "auto",
    desc_zh: "Antigravity ACP 常驻引擎，支持多模态与直传音频",
    desc_en: "Antigravity ACP engine with native audio & multimodal support",
    supports_work_session: true,
    supports_assistant: true,
    supports_usage_monitor: true,
    requires_installed_for_picker: false,
  },
  codex: {
    id: "codex",
    name: "Codex",
    protocol: "codex_app_server",
    icon: "bolt",
    default_mode: "auto",
    desc_zh: "OpenAI Codex app-server，支持精细推理强度、Fast、Goal 与原生 thread/fork",
    desc_en: "OpenAI Codex app-server with effort, Fast tier, Goal & native thread/fork",
    supports_work_session: true,
    supports_assistant: true,
    supports_usage_monitor: true,
    requires_installed_for_picker: false,
  },
  opencode: {
    id: "opencode",
    name: "OpenCode",
    protocol: "acp",
    icon: "plug",
    default_mode: "build",
    desc_zh: "OpenCode ACP 引擎，接入多厂商模型生态",
    desc_en: "OpenCode ACP engine with multi-provider model ecosystem",
    supports_work_session: true,
    supports_assistant: true,
    supports_usage_monitor: false,
    requires_installed_for_picker: false,
  },
  kiro: {
    id: "kiro",
    name: "Kiro",
    protocol: "acp",
    icon: "ghost",
    default_mode: "vibe",
    desc_zh: "Kiro CLI ACP 引擎（检测到本机安装后自动启用）",
    desc_en: "Kiro CLI ACP engine (auto-enabled when installed locally)",
    supports_work_session: true,
    supports_assistant: false,
    supports_usage_monitor: false,
    requires_installed_for_picker: true,
  },
  claude: {
    id: "claude",
    name: "Claude Code",
    protocol: "claude_code",
    icon: "terminal",
    default_mode: "auto",
    desc_zh: "Anthropic Claude Code 原生 stream-json 引擎，支持思考/工具流式输出、审批交互与 --resume 多轮续聊",
    desc_en: "Anthropic Claude Code native stream-json engine with tool approvals & --resume",
    supports_work_session: true,
    supports_assistant: false,
    supports_usage_monitor: false,
    requires_installed_for_picker: true,
  },
  gemini: {
    id: "gemini",
    name: "Gemini CLI",
    protocol: "acp",
    icon: "orb",
    default_mode: "default",
    desc_zh: "Google Gemini CLI 标准 ACP 引擎（检测到本机安装后自动启用）",
    desc_en: "Google Gemini CLI standard ACP engine (auto-enabled when installed locally)",
    supports_work_session: true,
    supports_assistant: false,
    supports_usage_monitor: false,
    requires_installed_for_picker: true,
  },
  qwen: {
    id: "qwen",
    name: "Qwen Code",
    protocol: "acp",
    icon: "layers",
    default_mode: "default",
    desc_zh: "Qwen Code 标准 ACP 引擎（检测到本机安装后自动启用）",
    desc_en: "Qwen Code standard ACP engine (auto-enabled when installed locally)",
    supports_work_session: true,
    supports_assistant: false,
    supports_usage_monitor: false,
    requires_installed_for_picker: true,
  },
};

export function engineProtocolLabel(protocol) {
  const p = String(protocol || "acp").trim().toLowerCase();
  if (p === "codex_app_server") return "Codex";
  if (p === "claude_code") return "Claude Code";
  return "ACP";
}

export function isAgentSource(it) {
  if (!it || !it.source_type) return false;
  return String(it.source_type).trim().toLowerCase() !== "manual";
}

export function engineDisplayName(engine, snap = null) {
  const e = String(engine || "").trim().toLowerCase();
  if (!e) return "agy";
  const fromSnap = snap?.engines?.[e]?.name;
  if (fromSnap) return String(fromSnap);
  if (DEFAULT_ENGINE_META[e]?.name) return DEFAULT_ENGINE_META[e].name;
  return e;
}

export function engineIconName(engine, snap = null) {
  const e = String(engine || "").trim().toLowerCase();
  const fromSnap = snap?.engines?.[e]?.icon;
  if (fromSnap) return String(fromSnap);
  if (DEFAULT_ENGINE_META[e]?.icon) return DEFAULT_ENGINE_META[e].icon;
  return "plug";
}

export function getSnapshotEngines(snap = null) {
  const raw = snap && typeof snap.engines === "object" && snap.engines ? snap.engines : null;
  if (raw && Object.keys(raw).length > 0) {
    return Object.entries(raw).map(([id, info]) => {
      const key = String(id || info?.id || "").trim().toLowerCase();
      const base = DEFAULT_ENGINE_META[key] || {
        id: key,
        name: key,
        icon: "plug",
        default_mode: "auto",
        desc_zh: "",
        desc_en: "",
        supports_work_session: true,
        supports_assistant: false,
        supports_usage_monitor: false,
        requires_installed_for_picker: false,
      };
      return { ...base, ...(info || {}), id: key };
    });
  }
  return [
    {
      ...DEFAULT_ENGINE_META.agy,
      enabled: true,
      installed: Boolean(snap?.acp_alive),
      available: true,
      alive: Boolean(snap?.acp_alive),
      pid: snap?.acp_pid ?? null,
      models: snap?.available_models || [],
      modes: snap?.available_modes || [],
      efforts: snap?.available_efforts || [],
      capabilities: snap?.engine_capabilities?.agy || {},
    },
    {
      ...DEFAULT_ENGINE_META.codex,
      enabled: true,
      installed: Boolean(snap?.codex_alive),
      available: true,
      alive: Boolean(snap?.codex_alive),
      pid: snap?.codex_pid ?? null,
      models: snap?.codex_models || [],
      modes: snap?.codex_modes || [],
      efforts: [],
      capabilities: snap?.engine_capabilities?.codex || {},
    },
    {
      ...DEFAULT_ENGINE_META.opencode,
      enabled: true,
      installed: Boolean(snap?.opencode_alive),
      available: true,
      alive: Boolean(snap?.opencode_alive),
      pid: snap?.opencode_pid ?? null,
      models: snap?.opencode_models || [],
      modes: snap?.opencode_modes || [],
      efforts: snap?.opencode_efforts || [],
      capabilities: snap?.engine_capabilities?.opencode || {},
    },
    {
      ...DEFAULT_ENGINE_META.kiro,
      enabled: true,
      installed: Boolean(snap?.kiro_available || snap?.kiro_alive),
      available: Boolean(snap?.kiro_available || snap?.kiro_alive),
      alive: Boolean(snap?.kiro_alive),
      pid: snap?.kiro_pid ?? null,
      models: snap?.kiro_models || [],
      modes: snap?.kiro_modes || [],
      efforts: snap?.kiro_efforts || [],
      capabilities: snap?.engine_capabilities?.kiro || {},
    },
    {
      ...DEFAULT_ENGINE_META.claude,
      enabled: true,
      installed: false,
      available: false,
      alive: false,
      pid: null,
      models: [],
      modes: [],
      efforts: [],
      capabilities: snap?.engine_capabilities?.claude || {},
    },
    {
      ...DEFAULT_ENGINE_META.gemini,
      enabled: true,
      installed: false,
      available: false,
      alive: false,
      pid: null,
      models: [],
      modes: [],
      efforts: [],
      capabilities: snap?.engine_capabilities?.gemini || {},
    },
    {
      ...DEFAULT_ENGINE_META.qwen,
      enabled: true,
      installed: false,
      available: false,
      alive: false,
      pid: null,
      models: [],
      modes: [],
      efforts: [],
      capabilities: snap?.engine_capabilities?.qwen || {},
    },
  ];
}

export function hasKiroSupport(snap) {
  if (!snap) return false;
  const k = snap.engines?.kiro;
  if (k) {
    if (k.enabled === false) return false;
    if (k.available || k.alive || k.installed) return true;
  }
  if (snap.kiro_available || snap.kiro_alive) return true;
  return Boolean((snap.items || []).some((it) => it?.source_type === "kiro"));
}

export function isEnginePickerVisible(entry, snap = null, engineSettings = null) {
  if (!entry || !entry.id) return false;
  const id = String(entry.id).trim().toLowerCase();
  const settingEnabled = engineSettings?.[id]?.enabled;
  if (settingEnabled === false || entry.enabled === false) return false;
  if (entry.requires_installed_for_picker) {
    const hasSession = Boolean((snap?.items || []).some((it) => it?.source_type === id));
    return Boolean(entry.available || entry.installed || entry.alive || hasSession);
  }
  return true;
}

export function pickAlternativeEngine(sourceEngine, snap = null, engineSettings = null) {
  const src = String(sourceEngine || "agy").trim().toLowerCase();
  const entries = getSnapshotEngines(snap);
  const visible = entries.filter((e) => e.id !== src && isEnginePickerVisible(e, snap, engineSettings));
  const pool = visible.length > 0 ? visible : entries.filter((e) => e.id !== src);
  const livePick = pool.find((e) => Boolean(e.alive));
  return livePick?.id || pool[0]?.id || "agy";
}

/** Unified "放一放 / 已休眠" predicate: merges hibernated + paused/archived/done into one concept. */
export function isHibernatedItem(it) {
  if (!it) return false;
  const stage = it.memory?.user_stage || "active";
  if (it.source_type === "manual") return stage !== "active";
  if (it.state === "running" || it.worker?.status === "running") return false;
  return it.state === "hibernated" || stage !== "active";
}

const EFFORT_LABELS = {
  low: ["低 (Low)", "Low"],
  medium: ["中 (Medium)", "Medium"],
  high: ["高 (High)", "High"],
  xhigh: ["超高 (Extra)", "Extra"],
  max: ["极限 (Max)", "Max"],
  ultra: ["超级 (Ultra)", "Ultra"],
  persistent: ["持久 (Persistent)", "Persistent"],
};

function formatEffortEntry(item) {
  const id = String(typeof item === "string" ? item : item?.id ?? item?.value ?? "").trim();
  if (!id) return null;
  const pair = EFFORT_LABELS[id.toLowerCase()];
  const rawName = typeof item === "object" && item ? String(item.name || "").trim() : "";
  return {
    id,
    name: pair ? tr(pair[0], pair[1]) : rawName || id,
  };
}

export function getCodexEfforts(snap, modelId = "") {
  const models = Array.isArray(snap?.engines?.codex?.models)
    ? snap.engines.codex.models
    : Array.isArray(snap?.codex_models)
    ? snap.codex_models
    : [];
  const wanted = String(modelId || "").trim();
  const matched =
    (wanted && models.find((m) => m?.id === wanted)) ||
    models.find((m) => m?.is_default) ||
    models[0] ||
    null;
  const raw =
    Array.isArray(matched?.efforts)
      ? matched.efforts
      : ["low", "medium", "high", "xhigh"];
  return raw.map(formatEffortEntry).filter(Boolean);
}

export function getEngineEfforts(snap, engine, modelId = "", worker = null) {
  const eng = String(engine || "agy").trim().toLowerCase();
  if (eng === "manual") return [];
  if (eng === "codex") return getCodexEfforts(snap, modelId);

  // Connected ACP worker is the authoritative source of truth once it has reported configOptions/models.
  // If a resumed worker returned neither available_models nor available_efforts yet, fall back to the
  // snapshot catalog so the user can still pick a model/effort and recover.
  if (worker && worker.connected) {
    const live = Array.isArray(worker.available_efforts) ? worker.available_efforts : [];
    const hasWorkerModels = Array.isArray(worker.available_models) && worker.available_models.length > 0;
    if (live.length > 0 || hasWorkerModels) {
      return live.map(formatEffortEntry).filter(Boolean);
    }
  }

  // Known agy models without thought_level support when hibernated / creating new session
  const wanted = String(modelId || "").trim().toLowerCase();
  if (eng === "agy" && wanted.includes("orchestrator")) {
    return [];
  }
  // Legacy agy (< 1.6.4) exposes effort-suffixed model IDs directly in available_models; never stack a separate effort dropdown
  if (eng === "agy" && wanted && /-(xhigh|high|medium|low)$/.test(wanted)) {
    const availModels = Array.isArray(snap?.engines?.agy?.models)
      ? snap.engines.agy.models
      : Array.isArray(snap?.available_models)
      ? snap.available_models
      : [];
    if (availModels.some((m) => String(m?.id || "").trim().toLowerCase() === wanted)) {
      return [];
    }
  }

  let raw = [];
  if (Array.isArray(snap?.engines?.[eng]?.efforts)) {
    raw = snap.engines[eng].efforts;
  } else if (eng === "opencode") {
    raw = Array.isArray(snap?.opencode_efforts) ? snap.opencode_efforts : [];
  } else if (eng === "kiro") {
    raw = Array.isArray(snap?.kiro_efforts) ? snap.kiro_efforts : [];
  } else if (eng === "agy") {
    raw = Array.isArray(snap?.available_efforts) ? snap.available_efforts : [];
  }
  return raw.map(formatEffortEntry).filter(Boolean);
}

export function getEngineModels(snap, engine, worker = null, opencodeModels = null) {
  const eng = String(engine || "agy").trim().toLowerCase();
  const workerModels =
    worker && worker.connected && Array.isArray(worker.available_models) && worker.available_models.length > 0
      ? worker.available_models
      : null;
  const fromSnap = Array.isArray(snap?.engines?.[eng]?.models) ? snap.engines[eng].models : null;
  if (eng === "codex") return fromSnap || snap?.codex_models || [];
  if (eng === "opencode") {
    if (Array.isArray(opencodeModels) && opencodeModels.length > 0) return opencodeModels;
    if (workerModels) return workerModels;
    return fromSnap || snap?.opencode_models || [];
  }
  if (workerModels) return workerModels;
  if (fromSnap) return fromSnap;
  if (eng === "kiro") return snap?.kiro_models || [];
  return snap?.available_models || [];
}

export function getEngineModes(snap, engine) {
  const eng = String(engine || "agy").trim().toLowerCase();
  const fromSnap = snap?.engines?.[eng]?.modes;
  if (Array.isArray(fromSnap) && fromSnap.length > 0) return fromSnap;
  if (eng === "opencode") {
    return snap?.opencode_modes?.length ? snap.opencode_modes : [{ id: "build", name: "Build" }, { id: "plan", name: "Plan" }];
  }
  if (eng === "kiro") {
    return snap?.kiro_modes?.length
      ? snap.kiro_modes
      : [
          { id: "vibe", name: "Default" },
          { id: "spec", name: "Spec" },
          { id: "plan", name: "Plan" },
          { id: "autonomous", name: "Autonomous" },
        ];
  }
  if (eng === "codex") {
    return snap?.codex_modes?.length
      ? snap.codex_modes
      : [
          { id: "auto", name: tr("自动执行", "Auto") },
          { id: "workspace-write", name: tr("仅改工作区", "Workspace Write") },
          { id: "read-only", name: tr("只读模式", "Read-Only") },
        ];
  }
  if (eng === "claude") {
    return [
      { id: "auto", name: tr("全自动执行 (Bypass Permissions)", "Full Auto (Bypass)") },
      { id: "acceptEdits", name: tr("自动允许编辑 (Accept Edits)", "Accept Edits") },
      { id: "manual", name: tr("逐步审批 (Manual Approval)", "Manual Approval") },
      { id: "plan", name: tr("只读规划 (Plan)", "Plan (Read-Only)") },
    ];
  }
  if (eng === "gemini") {
    return [
      { id: "default", name: "Default" },
      { id: "autoEdit", name: "Auto Edit" },
      { id: "yolo", name: "YOLO" },
      { id: "plan", name: "Plan" },
    ];
  }
  if (eng === "qwen") {
    return [
      { id: "default", name: "Default" },
      { id: "auto-edit", name: "Auto Edit" },
      { id: "yolo", name: "YOLO" },
      { id: "plan", name: "Plan" },
    ];
  }
  return snap?.available_modes?.length
    ? snap.available_modes
    : [
        { id: "auto", name: "auto" },
        { id: "accept-edits", name: "accept-edits" },
        { id: "plan", name: "plan" },
        { id: "default", name: "default" },
      ];
}

export function sortStableItems(items) {
  return [...(items || [])].sort((a, b) => {
    const ta = Date.parse(a.created_at || a.memory?.created_at || "") || 0;
    const tb = Date.parse(b.created_at || b.memory?.created_at || "") || 0;
    if (ta !== tb) return ta - tb;
    return String(a.work_id || "").localeCompare(String(b.work_id || ""));
  });
}

export function sortAttentionItems(items) {
  return [...(items || [])].sort((a, b) => {
    const ta =
      Date.parse(a?.worker?.last_active_at || a?.updated_at || a?.created_at || a?.memory?.created_at || "") || 0;
    const tb =
      Date.parse(b?.worker?.last_active_at || b?.updated_at || b?.created_at || b?.memory?.created_at || "") || 0;
    if (ta !== tb) return tb - ta;
    const ca = Date.parse(a?.created_at || a?.memory?.created_at || "") || 0;
    const cb = Date.parse(b?.created_at || b?.memory?.created_at || "") || 0;
    if (ca !== cb) return cb - ca;
    return String(a?.work_id || "").localeCompare(String(b?.work_id || ""));
  });
}

export function sortRunningItems(items) {
  return [...(items || [])].sort((a, b) => {
    const ta =
      Date.parse(a?.step_text_updated_at || a?.memory?.updated_at || a?.created_at || a?.memory?.created_at || "") || 0;
    const tb =
      Date.parse(b?.step_text_updated_at || b?.memory?.updated_at || b?.created_at || b?.memory?.created_at || "") || 0;
    if (ta !== tb) return tb - ta;
    const ca = Date.parse(a?.created_at || a?.memory?.created_at || "") || 0;
    const cb = Date.parse(b?.created_at || b?.memory?.created_at || "") || 0;
    if (ca !== cb) return cb - ca;
    return String(a?.work_id || "").localeCompare(String(b?.work_id || ""));
  });
}

export const HANDOFF_SUGGEST_MIN_MB = 50;
export const HANDOFF_SUGGEST_MIN_BYTES = HANDOFF_SUGGEST_MIN_MB * 1024 * 1024;
export const HANDOFF_SUGGEST_MIN_MEDIA_MB = 30;
export const HANDOFF_SUGGEST_MIN_MEDIA_BYTES = HANDOFF_SUGGEST_MIN_MEDIA_MB * 1024 * 1024;
export const HANDOFF_SUGGEST_MIN_MESSAGES = 120;
export const COMPACT_SUGGEST_MIN_TOKENS = 200000;

export function formatSessionSize(bytes) {
  const b = Number(bytes || 0);
  if (!Number.isFinite(b) || b <= 0) return "";
  const mb = b / (1024 * 1024);
  if (mb >= 100) return `${mb.toFixed(0)} MB`;
  if (mb >= 1) return `${mb.toFixed(1)} MB`;
  return "";
}

export function formatTokenCount(tokens) {
  const n = Number(tokens || 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n >= 1000000) return `${(n / 1000000).toFixed(2)}M`;
  if (n >= 1000) return `${Math.round(n / 1000)}K`;
  return `${n}`;
}

export function getHandoffSuggestion(it) {
  if (!it || it.source_type === "manual" || isHibernatedItem(it)) return null;
  if (/[（(]旧[·・]交接[^）)]*[）)]\s*$/.test(String(it.title || ""))) return null;
  // Multi-signal bloat detection:
  // 1) agy `.tempmediaStorage` media cache >= 30 MB (re-uploaded on every tool step -> huge upload & EOF risk)
  // 2) Local session `.db`/`.jsonl` >= 50 MB (append-only, /compact cannot shrink)
  // 3) Message count >= 120 (classic ultra-long conversation fallback)
  const sizeBytes = Number(it.session_size_bytes || 0);
  const mediaBytes = Number(it.media_size_bytes || 0);
  const mediaFiles = Number(it.media_file_count || 0);
  const msgCount = Number(it.message_count || 0);
  const overMedia = mediaBytes >= HANDOFF_SUGGEST_MIN_MEDIA_BYTES;
  const overSize = sizeBytes >= HANDOFF_SUGGEST_MIN_BYTES;

  if (overMedia && (!overSize || mediaBytes >= sizeBytes)) {
    const mediaText = formatSessionSize(mediaBytes) || `${HANDOFF_SUGGEST_MIN_MEDIA_MB}+ MB`;
    const dbExtra = overSize ? ` · ${tr("底层", "DB")} ${formatSessionSize(sizeBytes)}` : "";
    return {
      kind: "media",
      mediaBytes,
      mediaFiles,
      sizeBytes,
      reason: tr(`媒体缓存过大（${mediaText}${dbExtra}）`, `Media cache oversized (${mediaText}${dbExtra})`),
      short: tr(`媒体 ${mediaText}`, `Media ${mediaText}`),
      bucket: `${it.work_id}:media:${Math.floor(mediaBytes / (30 * 1024 * 1024))}`,
    };
  }
  if (overSize) {
    const sizeText = formatSessionSize(sizeBytes) || `${HANDOFF_SUGGEST_MIN_MB}+ MB`;
    const mediaExtra = overMedia ? ` · ${tr("媒体", "Media")} ${formatSessionSize(mediaBytes)}` : "";
    return {
      kind: "size",
      sizeBytes,
      mediaBytes,
      reason: tr(`会话底层过大（${sizeText}${mediaExtra}）`, `Session DB oversized (${sizeText}${mediaExtra})`),
      short: sizeText,
      bucket: `${it.work_id}:mb:${Math.floor(sizeBytes / (25 * 1024 * 1024))}`,
    };
  }
  if (msgCount >= HANDOFF_SUGGEST_MIN_MESSAGES) {
    return {
      kind: "messages",
      reason: tr(`对话已超长（${msgCount} 条消息）`, `Very long session (${msgCount} msgs)`),
      short: tr(`${msgCount} 条消息`, `${msgCount} msgs`),
      bucket: `${it.work_id}:${Math.floor(msgCount / 60)}`,
    };
  }
  return null;
}

export function getCompactSuggestion(it) {
  if (!it || it.source_type !== "agy" || isHibernatedItem(it)) return null;
  if (it.state === "running" || it.worker?.status === "running") return null;
  if (it.state === "error" || it.worker?.status === "error") return null;
  if (/[（(]旧[·・]交接[^）)]*[）)]\s*$/.test(String(it.title || ""))) return null;
  if (getHandoffSuggestion(it)) return null;
  const usedTokens = Number(it.worker?.used_tokens || 0);
  if (usedTokens >= COMPACT_SUGGEST_MIN_TOKENS) {
    const tokStr = formatTokenCount(usedTokens);
    return {
      kind: "compact",
      tokens: usedTokens,
      short: `${tokStr} tokens`,
      reason: tr(`上下文较高（${tokStr}）`, `High context (${tokStr})`),
    };
  }
  return null;
}

export function fmtRelative(iso) {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (diffSec < 15) return tr("刚刚", "just now");
  if (diffSec < 60) return tr(`${diffSec} 秒前`, `${diffSec}s ago`);
  const min = Math.floor(diffSec / 60);
  if (min < 60) return tr(`${min} 分钟前`, `${min}m ago`);
  const hr = Math.floor(min / 60);
  if (hr < 24) return tr(`${hr} 小时前`, `${hr}h ago`);
  return tr(`${Math.floor(hr / 24)} 天前`, `${Math.floor(hr / 24)}d ago`);
}

export function fmtDuration(sec) {
  if (!sec || sec < 60) return tr(`${Math.max(0, sec || 0)}秒`, `${Math.max(0, sec || 0)}s`);
  const m = Math.floor(sec / 60);
  if (m < 60) return tr(`${m}分钟`, `${m}m`);
  return tr(`${Math.floor(m / 60)}小时${m % 60 ? `${m % 60}分` : ""}`, `${Math.floor(m / 60)}h${m % 60 ? ` ${m % 60}m` : ""}`);
}

let _bellAudioCtx = null;

export function playBellChime(enabled) {
  if (!enabled) return;
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!_bellAudioCtx || _bellAudioCtx.state === "closed") {
      _bellAudioCtx = new Ctx();
    }
    const ctx = _bellAudioCtx;
    if (ctx.state === "suspended") {
      ctx.resume().catch(() => {});
    }
    const now = ctx.currentTime;
    [880, 1318.5, 1760].forEach((f, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = idx === 0 ? "sine" : "triangle";
      osc.frequency.setValueAtTime(f, now);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(0.08 / (idx + 1), now + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 1.15 - idx * 0.2);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 1.2);
    });
  } catch (_) {}
}

export function getBrowserNotificationPermission() {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  return Notification.permission || "default";
}

export async function requestBrowserNotificationPermission() {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  try {
    return await Notification.requestPermission();
  } catch (_) {
    return Notification.permission || "denied";
  }
}

export function notifyDesktop(enabled, title, body, opts = {}) {
  if (!enabled || typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission === "granted") {
    try {
      const n = new Notification(title, {
        body: String(body || "").slice(0, 220),
        icon: opts.icon || undefined,
        tag: opts.tag || undefined,
      });
      if (typeof opts.onClick === "function") {
        n.onclick = () => {
          try {
            window.focus();
          } catch (_) {}
          try {
            n.close();
          } catch (_) {}
          opts.onClick();
        };
      }
    } catch (_) {}
  }
}

export function sniffImageMimeFromBase64(b64, fallback = "image/png") {
  const s = String(b64 || "").trim();
  if (s.startsWith("iVBORw0KGgo")) return "image/png";
  if (s.startsWith("/9j/")) return "image/jpeg";
  if (s.startsWith("R0lGODdh") || s.startsWith("R0lGODlh")) return "image/gif";
  if (s.startsWith("UklGR") && s.length >= 16) {
    try {
      const hdr = atob(s.slice(0, 16));
      if (hdr.slice(0, 4) === "RIFF" && hdr.slice(8, 12) === "WEBP") return "image/webp";
    } catch (_) {}
  }
  if (s.startsWith("Qk")) {
    try {
      const hdr = atob(s.slice(0, 4));
      if (hdr.startsWith("BM")) return "image/bmp";
    } catch (_) {}
  }
  const norm = String(fallback || "image/png").split(";")[0].trim().toLowerCase();
  return norm === "image/jpg" ? "image/jpeg" : norm || "image/png";
}

const IMAGE_EXT_RE = /\.(png|jpe?g|webp|gif|bmp)$/i;

export function isImageFile(file) {
  if (!file) return false;
  if (file.type && file.type.startsWith("image/")) return true;
  return IMAGE_EXT_RE.test(String(file.name || ""));
}

export function formatFileSize(bytes) {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) {
    const kb = n / 1024;
    return kb < 10 ? `${kb.toFixed(1)} KB` : `${Math.round(kb)} KB`;
  }
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function fileKindIcon(name, mimeType = "") {
  const n = String(name || "").toLowerCase();
  const m = String(mimeType || "").toLowerCase();
  if (/\.(xlsx|xls|xlsm|ods|csv|tsv)$/i.test(n) || m.includes("spreadsheet") || m.includes("excel") || m.includes("csv")) {
    return "📊";
  }
  if (/\.pdf$/i.test(n) || m === "application/pdf") return "📕";
  if (/\.(docx|doc|odt|rtf)$/i.test(n) || m.includes("word")) return "📝";
  if (/\.(pptx|ppt|odp)$/i.test(n) || m.includes("presentation") || m.includes("powerpoint")) return "📽";
  if (/\.(zip|tar|gz|tgz|7z|rar)$/i.test(n) || m.includes("zip") || m.includes("compressed") || m.includes("tar")) {
    return "📦";
  }
  if (/\.(mp3|wav|m4a|flac|ogg|aac|opus)$/i.test(n) || m.startsWith("audio/")) return "🎵";
  if (/\.(py|js|jsx|mjs|cjs|ts|tsx|json|jsonl|yaml|yml|toml|xml|html|htm|css|sql|sh|bash|zsh|c|cc|cpp|h|hpp|go|rs|java|kt|swift|rb|php|vue|svelte)$/i.test(n)) {
    return "💻";
  }
  return "📄";
}

export const CHUNK_UPLOAD_THRESHOLD_BYTES = 16 * 1024 * 1024;
export const DEFAULT_CHUNK_SIZE_BYTES = 2 * 1024 * 1024;
export const DEFAULT_MAX_LARGE_UPLOAD_BYTES = 500 * 1024 * 1024;

async function _readErrorDetail(res) {
  let msg = `HTTP ${res.status}`;
  try {
    const j = await res.json();
    if (j && j.detail) msg = String(j.detail);
  } catch (_) {}
  return msg;
}

export async function uploadChunkedFile(file, { onProgress, signal, maxBytes } = {}) {
  if (!file) return null;
  if (file.size <= 0) {
    throw new Error("不能上传空文件");
  }
  const effectiveMax = Number(maxBytes) > 0 ? Number(maxBytes) : DEFAULT_MAX_LARGE_UPLOAD_BYTES;
  if (file.size > effectiveMax) {
    const maxMb = Math.round(effectiveMax / (1024 * 1024));
    throw new Error(`单文件超过 ${maxMb}MB 上限（本地超大文件可直接发送路径读取）`);
  }

  let uploadId = "";
  const abortRemote = () => {
    if (!uploadId) return;
    const uid = uploadId;
    uploadId = "";
    fetch(appUrl(`/api/chat/upload/abort?upload_id=${encodeURIComponent(uid)}`), {
      method: "POST",
    }).catch(() => {});
  };

  try {
    const startRes = await fetch(appUrl("/api/chat/upload/start"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        filename: file.name || "upload.bin",
        size: file.size,
        mime_type: file.type || "application/octet-stream",
      }),
      signal,
    });
    if (startRes.status === 401) {
      window.location.href = appUrl("login");
      return null;
    }
    if (!startRes.ok) {
      throw new Error(await _readErrorDetail(startRes));
    }
    const startData = await startRes.json();
    uploadId = String(startData.upload_id || "");
    if (!uploadId) {
      throw new Error("服务器未返回有效的分片上传会话");
    }
    const chunkSize = Math.max(
      256 * 1024,
      Math.min(4 * 1024 * 1024, Number(startData.chunk_size) || DEFAULT_CHUNK_SIZE_BYTES)
    );

    let offset = 0;
    let index = 0;
    onProgress?.({ name: file.name || "upload.bin", loaded: 0, total: file.size, percent: 0 });

    while (offset < file.size) {
      if (signal?.aborted) {
        abortRemote();
        const err = new Error("已取消上传");
        err.name = "AbortError";
        throw err;
      }
      const end = Math.min(offset + chunkSize, file.size);
      const slice = file.slice(offset, end);
      const qs = new URLSearchParams({
        upload_id: uploadId,
        index: String(index),
        offset: String(offset),
      });
      const chunkRes = await fetch(appUrl(`/api/chat/upload/chunk?${qs.toString()}`), {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body: slice,
        signal,
      });
      if (chunkRes.status === 401) {
        abortRemote();
        window.location.href = appUrl("login");
        return null;
      }
      if (!chunkRes.ok) {
        throw new Error(await _readErrorDetail(chunkRes));
      }
      offset = end;
      index += 1;
      const pct = Math.min(99, Math.round((offset / file.size) * 100));
      onProgress?.({ name: file.name || "upload.bin", loaded: offset, total: file.size, percent: pct });
    }

    const finRes = await fetch(appUrl(`/api/chat/upload/finish?upload_id=${encodeURIComponent(uploadId)}`), {
      method: "POST",
      signal,
    });
    if (finRes.status === 401) {
      abortRemote();
      window.location.href = appUrl("login");
      return null;
    }
    if (!finRes.ok) {
      throw new Error(await _readErrorDetail(finRes));
    }
    const finData = await finRes.json();
    uploadId = "";
    onProgress?.({ name: file.name || "upload.bin", loaded: file.size, total: file.size, percent: 100 });
    return finData.attachment || finData.file || null;
  } catch (err) {
    abortRemote();
    throw err;
  }
}

export async function uploadChatFile(file, opts = {}) {
  if (!file) return null;
  if (file.size <= 0) {
    throw new Error("不能上传空文件");
  }
  if (file.size > CHUNK_UPLOAD_THRESHOLD_BYTES) {
    return await uploadChunkedFile(file, opts);
  }
  const qs = new URLSearchParams({ filename: file.name || "upload.bin" });
  const res = await fetch(appUrl(`/api/chat/upload?${qs.toString()}`), {
    method: "POST",
    headers: { "Content-Type": file.type || "application/octet-stream" },
    body: file,
    signal: opts?.signal,
  });
  if (res.status === 401) {
    window.location.href = appUrl("login");
    return null;
  }
  if (!res.ok) {
    throw new Error(await _readErrorDetail(res));
  }
  const data = await res.json();
  return data.attachment || null;
}

export async function uploadSessionFile(file, opts = {}) {
  if (!file) return null;
  if (file.size <= 0) {
    throw new Error("不能上传空文件");
  }
  if (file.size > CHUNK_UPLOAD_THRESHOLD_BYTES) {
    return await uploadChunkedFile(file, opts);
  }
  const qs = new URLSearchParams({ filename: file.name || "upload.bin" });
  const res = await fetch(appUrl(`/api/uploads/file?${qs.toString()}`), {
    method: "POST",
    headers: { "Content-Type": file.type || "application/octet-stream" },
    body: file,
    signal: opts?.signal,
  });
  if (res.status === 401) {
    window.location.href = appUrl("login");
    return null;
  }
  if (!res.ok) {
    throw new Error(await _readErrorDetail(res));
  }
  const data = await res.json();
  return data.file || null;
}

export function readImageFileToPending(file) {
  return new Promise((resolve) => {
    if (!file || !isImageFile(file)) return resolve(null);
    if (file.size > 12 * 1024 * 1024) return resolve({ error: "单张图片不能超过 12MB" });
    const reader = new FileReader();
    reader.onload = () => {
      const rawDataUrl = String(reader.result || "");
      const idx = rawDataUrl.indexOf(",");
      if (idx === -1) return resolve(null);
      const base64 = rawDataUrl.slice(idx + 1);
      const realMime = sniffImageMimeFromBase64(base64, file.type || "image/png");
      const dataUrl = `data:${realMime};base64,${base64}`;
      resolve({
        id: `img-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        name: file.name || `粘贴图片.${(realMime.split("/")[1] || "png").replace("jpeg", "jpg")}`,
        mime_type: realMime,
        dataUrl,
        base64,
      });
    };
    reader.onerror = () => resolve(null);
    reader.readAsDataURL(file);
  });
}

/* OpenCode Custom API Provider Wizard APIs (all subpath-aware via api -> appUrl) */
export async function fetchOpenCodeProviders() {
  return api("/api/engines/opencode/providers");
}

export async function saveOpenCodeProvider(payload) {
  return api("/api/engines/opencode/providers", {
    method: "POST",
    body: JSON.stringify(payload || {}),
  });
}

export async function patchOpenCodeProvider(providerId, payload) {
  return api(`/api/engines/opencode/providers/${encodeURIComponent(String(providerId || ""))}`, {
    method: "PATCH",
    body: JSON.stringify(payload || {}),
  });
}

export async function deleteOpenCodeProvider(providerId) {
  return api(`/api/engines/opencode/providers/${encodeURIComponent(String(providerId || ""))}`, {
    method: "DELETE",
  });
}

export async function testOpenCodeProvider(payload) {
  return api("/api/engines/opencode/providers/test", {
    method: "POST",
    body: JSON.stringify(payload || {}),
  });
}
