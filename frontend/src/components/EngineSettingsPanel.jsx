import React, { useEffect, useMemo, useState } from "react";
import { Icon } from "./Icons";
import {
  api,
  deleteOpenCodeProvider,
  engineDisplayName,
  engineProtocolLabel,
  fetchOpenCodeProviders,
  getEngineEfforts,
  getEngineModels,
  getEngineModes,
  getSnapshotEngines,
  patchOpenCodeProvider,
  saveOpenCodeProvider,
  testOpenCodeProvider,
} from "../api";
import { useI18n } from "../i18n";

const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,127}$/;
const SHELL_UNSAFE_RE = /[|&;`$<>\\]/;
const CONTROL_CHARS_RE = /[\x00-\x1f\x7f]/;

function validateModelIdClient(raw, tr) {
  const s = String(raw || "").trim();
  if (!s) return tr("模型 ID 不能为空", "Model ID cannot be empty");
  if (CONTROL_CHARS_RE.test(s) || SHELL_UNSAFE_RE.test(s) || s.includes(" ")) {
    return tr("不能包含空格、控制字符或 Shell 符号", "Cannot contain spaces or unsafe symbols");
  }
  if (s.includes("..") || s.startsWith("/") || s.endsWith("/") || s.includes("//")) {
    return tr("不能包含 ..、// 或以 / 开头结尾", "Invalid path-like syntax (.. or //)");
  }
  if (!MODEL_ID_RE.test(s)) {
    return tr("仅允许字母、数字及 . _ : @ / + -（须以字母或数字开头）", "Only letters, digits, and . _ : @ / + - allowed");
  }
  return "";
}

function isLocalProviderEntry(prov) {
  const pid = String(prov?.preset_id || prov?.id || "").trim().toLowerCase();
  if (pid === "ollama" || pid === "lmstudio") return true;
  const rawUrl = String(prov?.base_url || "").trim();
  if (!rawUrl) return false;
  try {
    const u = new URL(rawUrl);
    const host = String(u.hostname || "").toLowerCase().replace(/^\[|\]$/g, "");
    if (
      host === "localhost" ||
      host.endsWith(".localhost") ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host.startsWith("127.") ||
      host.startsWith("192.168.") ||
      host.startsWith("10.") ||
      /^172\.(1[6-9]|2\d|3[0-1])\./.test(host)
    ) {
      return true;
    }
  } catch (_) {
    // Ignore partially typed URLs
  }
  return false;
}

/**
 * Refined monochrome-first geometric SVG emblems for engines.
 * Uses currentColor + subtle accent token class so Light (Xuan Paper) and Dark (Ink Obsidian)
 * themes stay crisp, restrained, and cohesive without emoji clutter.
 */
function EngineMark({ engineId, size = 16, large = false }) {
  const id = String(engineId || "agy").trim().toLowerCase();
  const glyphs = {
    agy: (
      <>
        <polygon points="12,2.6 20,7.2 20,16.8 12,21.4 4,16.8 4,7.2" fill="currentColor" fillOpacity="0.11" />
        <path d="M12 6.8 L13.4 10.6 L17.2 12 L13.4 13.4 L12 17.2 L10.6 13.4 L6.8 12 L10.6 10.6 Z" fill="currentColor" stroke="none" />
      </>
    ),
    codex: (
      <>
        <rect x="3.5" y="3.5" width="17" height="17" rx="4.5" fill="currentColor" fillOpacity="0.1" />
        <polyline points="8.5,9 11.5,12 8.5,15" />
        <line x1="13" y1="15" x2="16.2" y2="15" />
      </>
    ),
    opencode: (
      <>
        <path d="M8.5 7 L4.2 12 L8.5 17" />
        <path d="M15.5 7 L19.8 12 L15.5 17" />
        <line x1="13.6" y1="5.8" x2="10.4" y2="18.2" />
      </>
    ),
    kiro: (
      <>
        <path d="M6.5 19.5 V10.5 A5.5 5.5 0 0 1 17.5 10.5 V19.5 L14.8 17.3 L12 19.5 L9.2 17.3 Z" fill="currentColor" fillOpacity="0.11" />
        <circle cx="10" cy="10.6" r="1.15" fill="currentColor" stroke="none" />
        <circle cx="14" cy="10.6" r="1.15" fill="currentColor" stroke="none" />
      </>
    ),
    claude: (
      <>
        <line x1="12" y1="3.4" x2="12" y2="20.6" />
        <line x1="3.4" y1="12" x2="20.6" y2="12" />
        <line x1="5.9" y1="5.9" x2="18.1" y2="18.1" />
        <line x1="18.1" y1="5.9" x2="5.9" y2="18.1" />
        <circle cx="12" cy="12" r="2.6" fill="var(--bg-card)" stroke="currentColor" />
      </>
    ),
    gemini: (
      <>
        <path d="M12 3.2 C13.2 8.4 15.6 10.8 20.8 12 C15.6 13.2 13.2 15.6 12 20.8 C10.8 15.6 8.4 13.2 3.2 12 C8.4 10.8 10.8 8.4 12 3.2 Z" fill="currentColor" fillOpacity="0.14" />
      </>
    ),
    qwen: (
      <>
        <polygon points="12,3.4 20.2,8.1 12,12.8 3.8,8.1" fill="currentColor" fillOpacity="0.14" />
        <polyline points="4.4,12.6 12,17 19.6,12.6" />
        <polyline points="4.4,16.4 12,20.6 19.6,16.4" />
      </>
    ),
  };

  return (
    <span className={`eng-emblem is-${id} ${large ? "is-lg" : ""}`} aria-hidden="true">
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        {glyphs[id] || glyphs.opencode}
      </svg>
    </span>
  );
}

/**
 * Crisp inline vector emblem for OpenAI-compatible API & local model providers.
 */
function ProviderMark({ providerId, presetId, size = 14 }) {
  const key = String(presetId || providerId || "custom").trim().toLowerCase();
  const glyphs = {
    xai: (
      <>
        <line x1="5.2" y1="18.8" x2="18.8" y2="5.2" />
        <line x1="6.4" y1="5.8" x2="11.2" y2="10.6" />
        <line x1="13.2" y1="12.6" x2="18.2" y2="18.2" />
      </>
    ),
    openrouter: (
      <>
        <circle cx="5.5" cy="12" r="2.2" />
        <circle cx="18.5" cy="6.5" r="2.2" />
        <circle cx="18.5" cy="17.5" r="2.2" />
        <path d="M7.7 12 H11.5 C13.5 12 14.2 6.5 16.3 6.5" />
        <path d="M11.5 12 C13.5 12 14.2 17.5 16.3 17.5" />
      </>
    ),
    openai: (
      <>
        <polygon points="12,3.4 19.4,7.7 19.4,16.3 12,20.6 4.6,16.3 4.6,7.7" fill="currentColor" fillOpacity="0.1" />
        <circle cx="12" cy="12" r="3" />
      </>
    ),
    deepseek: (
      <>
        <path d="M4.2 14.2 C6.8 8.4 12.6 6.2 18.8 8.2 C16.6 11.4 16.4 14.8 18.6 17 C13.4 18.6 7.4 17.6 4.2 14.2 Z" fill="currentColor" fillOpacity="0.12" />
        <circle cx="12.6" cy="11.6" r="1.2" fill="currentColor" stroke="none" />
      </>
    ),
    qwen: (
      <>
        <circle cx="11.5" cy="11.5" r="6.8" fill="currentColor" fillOpacity="0.1" />
        <line x1="15.2" y1="15.2" x2="20" y2="20" />
        <circle cx="11.5" cy="11.5" r="2.3" />
      </>
    ),
    zhipu: <polyline points="5.5,6.2 18.5,6.2 5.5,17.8 18.5,17.8" />,
    moonshot: (
      <path d="M17.8 14.8 A7 7 0 1 1 10.6 4.4 A5.6 5.6 0 0 0 17.8 14.8 Z" fill="currentColor" fillOpacity="0.13" />
    ),
    minimax: <polyline points="4,16.5 7.5,7.5 12,14.5 16.5,7.5 20,16.5" />,
    ollama: (
      <>
        <rect x="4.8" y="6.8" width="14.4" height="12.2" rx="4.2" fill="currentColor" fillOpacity="0.1" />
        <line x1="9" y1="6.8" x2="8.2" y2="3.8" />
        <line x1="15" y1="6.8" x2="15.8" y2="3.8" />
        <circle cx="9.6" cy="12.6" r="1.15" fill="currentColor" stroke="none" />
        <circle cx="14.4" cy="12.6" r="1.15" fill="currentColor" stroke="none" />
      </>
    ),
    lmstudio: (
      <>
        <rect x="4" y="4.5" width="16" height="11.5" rx="2.5" fill="currentColor" fillOpacity="0.1" />
        <line x1="8.5" y1="19.5" x2="15.5" y2="19.5" />
        <line x1="12" y1="16" x2="12" y2="19.5" />
        <polyline points="8.8,8.5 11.2,10.3 8.8,12.1" />
        <line x1="12.8" y1="12.1" x2="15.4" y2="12.1" />
      </>
    ),
    custom: (
      <>
        <line x1="4.5" y1="8" x2="19.5" y2="8" />
        <circle cx="9" cy="8" r="2.1" fill="var(--bg-card)" />
        <line x1="4.5" y1="16" x2="19.5" y2="16" />
        <circle cx="15" cy="16" r="2.1" fill="var(--bg-card)" />
      </>
    ),
  };

  const matched = glyphs[key];
  if (matched) {
    return (
      <span className={`oc-prov-mark is-${key}`} aria-hidden="true">
        <svg
          width={size}
          height={size}
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="1.9"
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          {matched}
        </svg>
      </span>
    );
  }
  const monogram = String(providerId || "?").replace(/[^a-zA-Z0-9]/g, "").slice(0, 2).toUpperCase() || "AI";
  return (
    <span className="oc-prov-mark is-custom oc-prov-monogram" aria-hidden="true">
      {monogram}
    </span>
  );
}

/**
 * Refined pill toggle switch matching Swarmunity studio palette.
 */
function StudioSwitch({ checked, disabled = false, onChange, ariaLabel }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={Boolean(checked)}
      aria-label={ariaLabel}
      disabled={disabled}
      className={`eng-switch ${checked ? "is-on" : ""}`}
      onClick={(e) => {
        e.stopPropagation();
        if (!disabled) onChange?.(!checked);
      }}
    >
      <span className="eng-switch-thumb" />
    </button>
  );
}

const EMPTY_OC_DRAFT = {
  id: "",
  name: "",
  preset_id: "custom",
  base_url: "",
  api_key: "",
  clear_api_key: false,
  models: [],
  enabled: true,
  requires_api_key: false,
};

export function EngineSettingsPanel({
  snapshot,
  engineSettings,
  diagnostics,
  loading = false,
  opencodeModels = [],
  opencodeModelsLoading = false,
  onRefreshOpenCodeModels,
  onRefreshProbe,
  onUpdateEngine,
  onInstallAssistDispatched,
  sshHosts = [],
  onRefreshSshHosts,
}) {
  const { lang, tr } = useI18n();

  // Two-level navigation: null => Level 1 Grid Overview, engineId => Level 2 Engine Detail Page
  const [detailEng, setDetailEng] = useState(null);
  const [codexRefreshing, setCodexRefreshing] = useState(false);
  const [cwdDraft, setCwdDraft] = useState("");
  const [saveNotice, setSaveNotice] = useState("");
  const [saveError, setSaveError] = useState("");

  // Whitelisted "Ask Assistant to Install" preview state (never silently executes scripts)
  const [installGuide, setInstallGuide] = useState(null);
  const [installTargetEng, setInstallTargetEng] = useState("");
  const [installLoading, setInstallLoading] = useState(false);
  const [installSending, setInstallSending] = useState(false);
  const [installMsg, setInstallMsg] = useState({ ok: false, text: "" });
  const [installPreviewOpen, setInstallPreviewOpen] = useState(false);

  // Remote SSH hosts state (Level 1)
  const [sshFormOpen, setSshFormOpen] = useState(false);
  const [sshDraft, setSshDraft] = useState({
    id: "",
    label: "",
    target: "",
    port: "22",
    default_cwd: "",
    identity_file: "",
    proxy_jump: "",
  });
  const [sshBusy, setSshBusy] = useState(false);
  const [sshMsg, setSshMsg] = useState({ ok: false, text: "" });
  const [sshAliases, setSshAliases] = useState([]);
  const [sshAliasesOpen, setSshAliasesOpen] = useState(false);
  const [sshProbes, setSshProbes] = useState({});
  const [testingHostId, setTestingHostId] = useState("");

  // OpenCode Studio state ("Left Providers · Right Config & Editable Models")
  const [ocPresets, setOcPresets] = useState([]);
  const [ocProviders, setOcProviders] = useState([]);
  const [ocProvidersLoading, setOcProvidersLoading] = useState(false);
  // Right pane mode: "editor" | "picker" | "native"
  const [ocRightView, setOcRightView] = useState("picker");
  const [ocSelectedId, setOcSelectedId] = useState(""); // existing provider id being edited, or "" when creating new
  const [ocEditingKeyInfo, setOcEditingKeyInfo] = useState({ has_key: false, masked_key: "" });
  const [ocDraft, setOcDraft] = useState(EMPTY_OC_DRAFT);
  const [ocShowKey, setOcShowKey] = useState(false);
  const [ocHelpOpen, setOcHelpOpen] = useState(false);
  const [ocModelInput, setOcModelInput] = useState("");
  const [ocModelInputErr, setOcModelInputErr] = useState("");
  // Inline model editor state
  const [editingModelIdx, setEditingModelIdx] = useState(null);
  const [editingModelVal, setEditingModelVal] = useState("");
  const [editingModelErr, setEditingModelErr] = useState("");
  // Live `/models` probe & searchable checklist
  const [ocTesting, setOcTesting] = useState(false);
  const [ocTestResult, setOcTestResult] = useState(null);
  const [ocFetchedFilter, setOcFetchedFilter] = useState("");
  const [ocNativeFilter, setOcNativeFilter] = useState("");
  const [ocSaving, setOcSaving] = useState(false);
  const [ocNotice, setOcNotice] = useState({ ok: false, text: "" });

  const engineEntries = useMemo(() => getSnapshotEngines(snapshot), [snapshot]);
  const activeEng = detailEng || engineEntries[0]?.id || "agy";
  const meta = useMemo(
    () =>
      engineEntries.find((e) => e.id === activeEng) ||
      engineEntries[0] || { id: "agy", protocol: "acp", icon: "sparkle", default_mode: "auto" },
    [engineEntries, activeEng]
  );

  // Global overview metrics
  const overviewStats = useMemo(() => {
    let enabled = 0;
    let installed = 0;
    let running = 0;
    for (const e of engineEntries) {
      const d = diagnostics?.[e.id] || {};
      const cfg = engineSettings?.[e.id];
      const isEn = cfg ? cfg.enabled !== false : e.enabled !== false;
      const isAl = Boolean(d.alive ?? e.alive);
      const isIn = Boolean(d.installed ?? e.installed ?? isAl);
      if (isEn) enabled += 1;
      if (isIn) installed += 1;
      if (isAl && isEn) running += 1;
    }
    return {
      total: engineEntries.length,
      enabled,
      installed,
      running,
      providers: ocProviders.length,
    };
  }, [engineEntries, diagnostics, engineSettings, ocProviders.length]);

  const curCfg = engineSettings?.[activeEng] || {
    enabled: meta.enabled !== false,
    default_model: "",
    default_mode: meta.default_mode || "auto",
    default_effort: "",
    default_fast: false,
    default_auto_approve: true,
    default_cwd: "",
  };
  const curDiag = diagnostics?.[activeEng] || {};
  const curIsEnabled = engineSettings?.[activeEng]
    ? engineSettings[activeEng].enabled !== false
    : meta.enabled !== false;
  const curAlive = Boolean(curDiag.alive ?? meta.alive);
  const curInstalled = Boolean(curDiag.installed ?? meta.installed ?? curAlive);

  useEffect(() => {
    setCwdDraft(String(curCfg.default_cwd || ""));
    setSaveNotice("");
    setSaveError("");
  }, [activeEng, curCfg.default_cwd]);

  const hydrateDraftFromProvider = (prov) => {
    if (!prov) return;
    setOcSelectedId(prov.id);
    setOcEditingKeyInfo({
      has_key: Boolean(prov.has_key),
      masked_key: String(prov.masked_key || ""),
    });
    setOcDraft({
      id: prov.id,
      name: prov.name || prov.id,
      preset_id: prov.preset_id || "custom",
      base_url: prov.base_url || "",
      api_key: "",
      clear_api_key: false,
      models: Array.isArray(prov.models) ? [...prov.models] : [],
      enabled: prov.enabled !== false,
      requires_api_key: Boolean(prov.requires_api_key),
    });
    setOcShowKey(false);
    setOcHelpOpen(false);
    setOcModelInput("");
    setOcModelInputErr("");
    setEditingModelIdx(null);
    setEditingModelVal("");
    setEditingModelErr("");
    setOcTestResult(null);
    setOcFetchedFilter("");
    setOcNotice({ ok: false, text: "" });
    setOcRightView("editor");
  };

  const loadOpenCodeProviders = async ({ autoSelect = false } = {}) => {
    setOcProvidersLoading(true);
    try {
      const res = await fetchOpenCodeProviders();
      if (Array.isArray(res?.presets)) setOcPresets(res.presets);
      if (Array.isArray(res?.providers)) {
        setOcProviders(res.providers);
        if (autoSelect) {
          if (res.providers.length > 0) {
            hydrateDraftFromProvider(res.providers[0]);
          } else {
            setOcSelectedId("");
            setOcRightView("picker");
          }
        }
      }
    } catch (_) {
      // Silently ignore if backend is offline; never block EngineSettingsPanel
    } finally {
      setOcProvidersLoading(false);
    }
  };

  useEffect(() => {
    loadOpenCodeProviders();
  }, []);

  // When entering OpenCode detail page, pick the first configured provider or preset picker cleanly
  useEffect(() => {
    if (detailEng !== "opencode") return;
    if (ocProviders.length > 0) {
      const current = ocProviders.find((p) => p.id === ocSelectedId);
      if (current) {
        if (ocRightView === "picker" && ocSelectedId) {
          hydrateDraftFromProvider(current);
        }
      } else if (ocRightView !== "native" && ocRightView !== "picker") {
        hydrateDraftFromProvider(ocProviders[0]);
      } else if (ocRightView === "picker" && !ocSelectedId && !ocDraft.id) {
        hydrateDraftFromProvider(ocProviders[0]);
      }
    } else if (ocRightView !== "native" && ocRightView !== "editor") {
      setOcRightView("picker");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detailEng, ocProviders.length]);

  const models = useMemo(
    () => getEngineModels(snapshot, activeEng, null, opencodeModels),
    [snapshot, activeEng, opencodeModels]
  );
  const modes = useMemo(() => getEngineModes(snapshot, activeEng), [snapshot, activeEng]);
  const efforts = useMemo(
    () => getEngineEfforts(snapshot, activeEng, curCfg.default_model || ""),
    [snapshot, activeEng, curCfg.default_model]
  );

  // Separate OpenCode CLI native models (read-only) from Swarmunity-managed custom provider models
  const configuredProviderIds = useMemo(
    () => new Set(ocProviders.map((p) => String(p.id || "").trim().toLowerCase()).filter(Boolean)),
    [ocProviders]
  );
  const nativeOcModels = useMemo(() => {
    const all = getEngineModels(snapshot, "opencode", null, opencodeModels);
    return all.filter((m) => {
      const mid = String(m?.id || "");
      const slash = mid.indexOf("/");
      if (slash > 0) {
        const prefix = mid.slice(0, slash).trim().toLowerCase();
        if (configuredProviderIds.has(prefix)) return false;
      }
      return true;
    });
  }, [snapshot, opencodeModels, configuredProviderIds]);

  const filteredNativeOcModels = useMemo(() => {
    const q = ocNativeFilter.trim().toLowerCase();
    if (!q) return nativeOcModels;
    return nativeOcModels.filter(
      (m) => String(m?.id || "").toLowerCase().includes(q) || String(m?.name || "").toLowerCase().includes(q)
    );
  }, [nativeOcModels, ocNativeFilter]);

  const codexFastTier = useMemo(() => {
    if (activeEng !== "codex") return null;
    const list = Array.isArray(snapshot?.codex_models) ? snapshot.codex_models : [];
    const matched =
      (curCfg.default_model && list.find((m) => m?.id === curCfg.default_model)) ||
      list.find((m) => m?.is_default) ||
      list[0];
    if (!matched) return { id: "priority", name: "Fast" };
    const tiers = Array.isArray(matched.tiers) ? matched.tiers : [];
    const hit = tiers.find((t) => {
      const id = String(t?.id || "").toLowerCase();
      const nm = String(t?.name || "").toLowerCase();
      return id === "fast" || id === "priority" || nm.includes("fast");
    });
    return hit || null;
  }, [activeEng, snapshot?.codex_models, curCfg.default_model]);

  const roleTooltipText = tr(
    "表示 Swarmunity 当前已接入的运行角色，与本机 CLI 是否安装无关；未标“助理”的引擎暂未接入常驻助理适配层",
    "Indicates Swarmunity's integrated runtime roles, independent of local CLI installation; engines without \"Asst\" do not have a persistent assistant adapter yet"
  );

  const patchEngine = async (engId, patchObj) => {
    setSaveNotice("");
    setSaveError("");
    const d = diagnostics?.[engId] || {};
    const entry = engineEntries.find((e) => e.id === engId) || {};
    const runCnt = Number(d.running_sessions ?? entry.sessions?.running ?? 0);
    const ok = await onUpdateEngine?.(engId, patchObj);
    if (ok) {
      setSaveNotice(tr("已保存", "Saved"));
      setTimeout(() => setSaveNotice(""), 1800);
    } else if ("enabled" in patchObj && patchObj.enabled === false && runCnt > 0) {
      setSaveError(
        tr(
          `${engineDisplayName(engId, snapshot)} 当前有 ${runCnt} 个运行中会话，已阻止停用（HTTP 409）`,
          `Blocked: ${runCnt} running session(s) active on ${engineDisplayName(engId, snapshot)} (HTTP 409)`
        )
      );
    }
  };

  const patchCur = (patchObj) => patchEngine(activeEng, patchObj);

  const handleRefreshCatalog = async (engId = activeEng) => {
    if (engId === "codex") {
      if (codexRefreshing) return;
      setCodexRefreshing(true);
      try {
        const res = await api("/api/codex/models");
        if (res?.error) {
          setSaveError(tr(`刷新失败：${res.error}`, `Refresh failed: ${res.error}`));
        } else {
          setSaveNotice(
            tr(`已刷新 ${(res?.models || []).length} 个 Codex 模型`, `Refreshed ${(res?.models || []).length} Codex models`)
          );
          onRefreshProbe?.(false);
        }
      } catch (err) {
        setSaveError(err?.message || tr("刷新失败", "Refresh failed"));
      } finally {
        setCodexRefreshing(false);
      }
    } else if (engId === "opencode") {
      await onRefreshOpenCodeModels?.(true);
      setSaveNotice(tr("已刷新 OpenCode 模型目录", "OpenCode model catalog refreshed"));
      setTimeout(() => setSaveNotice(""), 2000);
    }
  };

  const handleEnterDetail = (engId) => {
    setInstallPreviewOpen(false);
    setInstallMsg({ ok: false, text: "" });
    setSaveNotice("");
    setSaveError("");
    setDetailEng(engId);
    if (engId === "opencode") {
      if (ocProviders.length > 0) {
        const cur = ocProviders.find((p) => p.id === ocSelectedId) || ocProviders[0];
        hydrateDraftFromProvider(cur);
      } else {
        setOcSelectedId("");
        setOcRightView("picker");
      }
    }
  };

  const handleOpenInstallPreview = async (targetEngId = activeEng) => {
    const engId = String(targetEngId || activeEng).trim().toLowerCase();
    if (installPreviewOpen && installGuide?.engine_id === engId) {
      setInstallPreviewOpen(false);
      return;
    }
    setInstallTargetEng(engId);
    setInstallLoading(true);
    setInstallMsg({ ok: false, text: "" });
    try {
      const uiLang = String(lang || "zh").toLowerCase().startsWith("en") ? "en" : "zh";
      const res = await api(
        `/api/engines/${encodeURIComponent(engId)}/install-guide?lang=${encodeURIComponent(uiLang)}`
      );
      setInstallGuide(res);
      setInstallPreviewOpen(true);
    } catch (err) {
      setInstallMsg({
        ok: false,
        text: err?.message || tr("读取官方安装指引失败", "Failed to load official install guide"),
      });
    } finally {
      setInstallLoading(false);
    }
  };

  const handleCopyInstallPrompt = async () => {
    const promptText = String(installGuide?.assistant_prompt || "").trim();
    if (!promptText) return;
    try {
      await navigator.clipboard.writeText(promptText);
      setInstallMsg({
        ok: true,
        text: tr("已复制官方白名单安装提示词，可粘贴到助理或终端参考。", "Copied official whitelisted prompt to clipboard."),
      });
    } catch (_) {
      setInstallMsg({
        ok: false,
        text: tr("浏览器未授予剪贴板权限，请手动选中上方提示词复制。", "Clipboard unavailable; please select and copy the text above."),
      });
    }
  };

  const handleDispatchInstallAssist = async () => {
    if (installSending || !installGuide) return;
    setInstallSending(true);
    setInstallMsg({ ok: false, text: "" });
    try {
      const uiLang = String(lang || "zh").toLowerCase().startsWith("en") ? "en" : "zh";
      const res = await api("/api/engines/install-assist", {
        method: "POST",
        body: JSON.stringify({
          engine_id: installGuide.engine_id || installTargetEng || activeEng,
          lang: uiLang,
          confirm: true,
        }),
      });
      setInstallMsg({
        ok: true,
        text: tr(
          "已将官方白名单安装指令发送给常驻助理！安装完成后点「重新检测」刷新状态。",
          "Sent whitelisted install instructions to the assistant! Click Re-probe once installed."
        ),
      });
      onInstallAssistDispatched?.(res);
    } catch (err) {
      setInstallMsg({
        ok: false,
        text: err?.message || tr("发送给常驻助理失败，可改用一键复制提示词。", "Failed to dispatch to assistant; try copying the prompt instead."),
      });
    } finally {
      setInstallSending(false);
    }
  };

  // --- OpenCode Studio Handlers ---
  const handleSelectOcPreset = (preset) => {
    if (!preset) return;
    const existing = !preset.is_custom_template ? ocProviders.find((p) => p.id === preset.id) : null;
    if (existing) {
      hydrateDraftFromProvider(existing);
      return;
    }
    setOcSelectedId("");
    setOcEditingKeyInfo({ has_key: false, masked_key: "" });
    setOcDraft({
      id: preset.is_custom_template ? "" : preset.id,
      name: preset.is_custom_template ? "" : preset.name,
      preset_id: preset.id,
      base_url: preset.base_url || "",
      api_key: "",
      clear_api_key: false,
      models: Array.isArray(preset.default_models) ? [...preset.default_models] : [],
      enabled: true,
      requires_api_key: Boolean(preset.requires_api_key),
    });
    setOcShowKey(false);
    setOcHelpOpen(false);
    setOcModelInput("");
    setOcModelInputErr("");
    setEditingModelIdx(null);
    setEditingModelVal("");
    setEditingModelErr("");
    setOcTestResult(null);
    setOcFetchedFilter("");
    setOcNotice({ ok: false, text: "" });
    setOcRightView("editor");
  };

  const handleAddOcModelRow = (rawOverride = null) => {
    const raw = String(rawOverride !== null ? rawOverride : ocModelInput || "").trim();
    if (!raw) return;
    const parts = raw
      .split(/[\r\n,]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!parts.length) return;
    for (const part of parts) {
      const err = validateModelIdClient(part, tr);
      if (err) {
        setOcModelInputErr(`${part}: ${err}`);
        return;
      }
    }
    setOcModelInputErr("");
    setOcDraft((prev) => {
      const next = [...(prev.models || [])];
      for (const m of parts) {
        if (!next.includes(m)) next.push(m);
      }
      return { ...prev, models: next };
    });
    if (rawOverride === null) setOcModelInput("");
  };

  const handleRemoveOcModel = (mid) => {
    setOcDraft((prev) => ({
      ...prev,
      models: (prev.models || []).filter((m) => m !== mid),
    }));
    if (editingModelIdx !== null) {
      setEditingModelIdx(null);
      setEditingModelVal("");
      setEditingModelErr("");
    }
  };

  const handleToggleDiscoveredModel = (mid) => {
    setOcDraft((prev) => {
      const list = [...(prev.models || [])];
      const idx = list.indexOf(mid);
      if (idx >= 0) {
        list.splice(idx, 1);
      } else {
        list.push(mid);
      }
      return { ...prev, models: list };
    });
  };

  const startInlineEditModel = (idx, currentVal) => {
    setEditingModelIdx(idx);
    setEditingModelVal(currentVal);
    setEditingModelErr("");
  };

  const cancelInlineEditModel = () => {
    setEditingModelIdx(null);
    setEditingModelVal("");
    setEditingModelErr("");
  };

  const validateInlineEditCandidate = (idx, candidate) => {
    const trimmed = String(candidate || "").trim();
    const fmtErr = validateModelIdClient(trimmed, tr);
    if (fmtErr) return fmtErr;
    const dupIdx = (ocDraft.models || []).findIndex((m, i) => i !== idx && m === trimmed);
    if (dupIdx >= 0) {
      return tr("该模型 ID 已存在于当前厂商列表中", "This model ID already exists in this provider");
    }
    return "";
  };

  const commitInlineEditModel = () => {
    if (editingModelIdx === null) return true;
    const trimmed = editingModelVal.trim();
    const err = validateInlineEditCandidate(editingModelIdx, trimmed);
    if (err) {
      setEditingModelErr(err);
      return false;
    }
    const targetIdx = editingModelIdx;
    setOcDraft((prev) => {
      const next = [...(prev.models || [])];
      if (targetIdx >= 0 && targetIdx < next.length) {
        next[targetIdx] = trimmed;
      }
      return { ...prev, models: next };
    });
    setEditingModelIdx(null);
    setEditingModelVal("");
    setEditingModelErr("");
    return true;
  };

  const handleTestOcProvider = async () => {
    if (ocTesting) return;
    setOcTesting(true);
    setOcTestResult(null);
    setOcFetchedFilter("");
    setOcNotice({ ok: false, text: "" });
    try {
      const res = await testOpenCodeProvider({
        provider_id: ocSelectedId || ocDraft.id.trim().toLowerCase() || "",
        base_url: ocDraft.base_url.trim(),
        api_key: ocDraft.api_key.trim(),
        use_stored_key: Boolean(ocSelectedId) && !ocDraft.clear_api_key,
        clear_api_key: Boolean(ocDraft.clear_api_key),
      });
      setOcTestResult(res);
    } catch (err) {
      setOcTestResult({
        ok: false,
        error: err?.message || tr("获取模型 / 连通测试失败", "Failed to fetch models / test connectivity"),
        models: [],
        models_preview: [],
      });
    } finally {
      setOcTesting(false);
    }
  };

  const handleSaveOcProvider = async (e) => {
    e?.preventDefault?.();
    if (ocSaving) return;

    // Commit any active inline model edit first
    let nextModels = [...(ocDraft.models || [])];
    if (editingModelIdx !== null) {
      const trimmed = editingModelVal.trim();
      const editErr = validateInlineEditCandidate(editingModelIdx, trimmed);
      if (editErr) {
        setEditingModelErr(editErr);
        return;
      }
      if (editingModelIdx >= 0 && editingModelIdx < nextModels.length) {
        nextModels[editingModelIdx] = trimmed;
      }
      setEditingModelIdx(null);
      setEditingModelVal("");
      setEditingModelErr("");
    }

    // Include any pending text in the manual-add input
    const extraInput = ocModelInput.trim();
    if (extraInput) {
      const parts = extraInput.split(/[\r\n,]+/).map((s) => s.trim()).filter(Boolean);
      for (const piece of parts) {
        const err = validateModelIdClient(piece, tr);
        if (err) {
          setOcModelInputErr(`${piece}: ${err}`);
          return;
        }
        if (!nextModels.includes(piece)) nextModels.push(piece);
      }
    }

    setOcSaving(true);
    setOcNotice({ ok: false, text: "" });
    try {
      const targetId = (ocSelectedId || ocDraft.id).trim().toLowerCase();
      const payload = {
        id: targetId,
        name: ocDraft.name.trim(),
        preset_id: ocDraft.preset_id || "custom",
        base_url: ocDraft.base_url.trim(),
        models: nextModels,
        enabled: ocDraft.enabled !== false,
        requires_api_key: Boolean(ocDraft.requires_api_key),
        clear_api_key: Boolean(ocDraft.clear_api_key),
      };
      if (ocDraft.api_key.trim()) {
        payload.api_key = ocDraft.api_key.trim();
      }
      const res = await saveOpenCodeProvider(payload);
      const nextList = Array.isArray(res?.providers) ? res.providers : null;
      if (nextList) {
        setOcProviders(nextList);
      } else {
        await loadOpenCodeProviders();
      }
      const savedEntry = res?.provider || (nextList || []).find((p) => p.id === targetId);
      if (savedEntry) {
        setOcSelectedId(savedEntry.id);
        setOcEditingKeyInfo({
          has_key: Boolean(savedEntry.has_key),
          masked_key: String(savedEntry.masked_key || ""),
        });
        setOcDraft({
          id: savedEntry.id,
          name: savedEntry.name || savedEntry.id,
          preset_id: savedEntry.preset_id || "custom",
          base_url: savedEntry.base_url || "",
          api_key: "",
          clear_api_key: false,
          models: Array.isArray(savedEntry.models) ? [...savedEntry.models] : [],
          enabled: savedEntry.enabled !== false,
          requires_api_key: Boolean(savedEntry.requires_api_key),
        });
      }
      setOcModelInput("");
      setOcModelInputErr("");
      setOcNotice({
        ok: true,
        text:
          res?.reload?.message ||
          tr("已保存配置并刷新 OpenCode 模型目录。", "Provider saved and OpenCode model catalog refreshed."),
      });
      await onRefreshOpenCodeModels?.(true);
    } catch (err) {
      setOcNotice({
        ok: false,
        text: err?.message || tr("保存厂商失败", "Failed to save provider"),
      });
    } finally {
      setOcSaving(false);
    }
  };

  const handleToggleOcProvider = async (prov, nextEnabled) => {
    if (ocSaving) return;
    setOcSaving(true);
    setOcNotice({ ok: false, text: "" });
    try {
      const res = await patchOpenCodeProvider(prov.id, { enabled: Boolean(nextEnabled) });
      if (Array.isArray(res?.providers)) {
        setOcProviders(res.providers);
      } else {
        await loadOpenCodeProviders();
      }
      if (ocSelectedId === prov.id) {
        setOcDraft((d) => ({ ...d, enabled: Boolean(nextEnabled) }));
      }
      setOcNotice({
        ok: true,
        text:
          res?.reload?.message ||
          (nextEnabled
            ? tr(`已启用 ${prov.name}`, `Enabled ${prov.name}`)
            : tr(`已停用 ${prov.name}`, `Disabled ${prov.name}`)),
      });
      await onRefreshOpenCodeModels?.(true);
    } catch (err) {
      setOcNotice({
        ok: false,
        text: err?.message || tr("切换启用状态失败", "Failed to toggle provider"),
      });
    } finally {
      setOcSaving(false);
    }
  };

  const handleDeleteOcProvider = async (prov) => {
    if (
      !window.confirm(
        tr(
          `确定删除自定义厂商「${prov.name || prov.id}」及其隔离存储的 API Key 吗？`,
          `Delete provider "${prov.name || prov.id}" and its stored API key?`
        )
      )
    ) {
      return;
    }
    setOcSaving(true);
    setOcNotice({ ok: false, text: "" });
    try {
      const res = await deleteOpenCodeProvider(prov.id);
      const remaining = Array.isArray(res?.providers)
        ? res.providers
        : ocProviders.filter((p) => p.id !== prov.id);
      setOcProviders(remaining);
      if (ocSelectedId === prov.id) {
        if (remaining.length > 0) {
          hydrateDraftFromProvider(remaining[0]);
        } else {
          setOcSelectedId("");
          setOcDraft(EMPTY_OC_DRAFT);
          setOcRightView("picker");
        }
      }
      setOcNotice({
        ok: true,
        text: res?.reload?.message || tr("已删除厂商配置并清除密钥。", "Provider and stored key deleted."),
      });
      await onRefreshOpenCodeModels?.(true);
    } catch (err) {
      setOcNotice({
        ok: false,
        text: err?.message || tr("删除厂商失败", "Failed to delete provider"),
      });
    } finally {
      setOcSaving(false);
    }
  };

  // --- Remote SSH Hosts Handlers ---
  const handleLoadSshAliases = async () => {
    setSshMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/ssh/config-aliases");
      const list = Array.isArray(res?.aliases) ? res.aliases : [];
      setSshAliases(list);
      setSshAliasesOpen(true);
      if (list.length === 0) {
        setSshMsg({
          ok: false,
          text: tr("未在本机 ~/.ssh/config 找到可导入的 Host 别名", "No importable Host aliases found in ~/.ssh/config"),
        });
      }
    } catch (err) {
      setSshMsg({
        ok: false,
        text: err?.message || tr("读取 ~/.ssh/config 失败", "Failed to read ~/.ssh/config"),
      });
    }
  };

  const handleSaveSshHost = async (e) => {
    e?.preventDefault?.();
    if (sshBusy) return;
    setSshBusy(true);
    setSshMsg({ ok: false, text: "" });
    try {
      await api("/api/ssh/hosts", {
        method: "POST",
        body: JSON.stringify({
          id: sshDraft.id || "",
          label: sshDraft.label.trim(),
          target: sshDraft.target.trim(),
          port: Number(sshDraft.port || 22) || 22,
          default_cwd: sshDraft.default_cwd.trim(),
          identity_file: sshDraft.identity_file.trim(),
          proxy_jump: sshDraft.proxy_jump.trim(),
        }),
      });
      await onRefreshSshHosts?.();
      setSshFormOpen(false);
      setSshAliasesOpen(false);
      setSshDraft({ id: "", label: "", target: "", port: "22", default_cwd: "", identity_file: "", proxy_jump: "" });
      setSshMsg({ ok: true, text: tr("远程主机已保存（新建对话可直接选择该环境）", "Remote SSH host saved") });
    } catch (err) {
      setSshMsg({ ok: false, text: err?.message || tr("保存失败", "Failed to save") });
    } finally {
      setSshBusy(false);
    }
  };

  const handleDeleteSshHost = async (h) => {
    if (!window.confirm(tr(`确定移除远程主机「${h.label || h.id}」吗？`, `Remove remote host "${h.label || h.id}"?`))) {
      return;
    }
    setSshBusy(true);
    setSshMsg({ ok: false, text: "" });
    try {
      await api(`/api/ssh/hosts/${encodeURIComponent(h.id)}`, { method: "DELETE" });
      await onRefreshSshHosts?.();
      setSshMsg({ ok: true, text: tr("已移除远程主机", "Remote host removed") });
    } catch (err) {
      setSshMsg({ ok: false, text: err?.message || tr("移除失败", "Failed to remove") });
    } finally {
      setSshBusy(false);
    }
  };

  const handleTestSshHost = async (h) => {
    if (testingHostId) return;
    setTestingHostId(h.id);
    setSshMsg({ ok: false, text: "" });
    try {
      const res = await api(`/api/ssh/hosts/${encodeURIComponent(h.id)}/test`, { method: "POST" });
      setSshProbes((prev) => ({ ...prev, [h.id]: res }));
    } catch (err) {
      setSshProbes((prev) => ({ ...prev, [h.id]: { ok: false, error: err?.message || "连接测试失败" } }));
    } finally {
      setTestingHostId("");
    }
  };

  const presetShortLabel = (preset) => {
    const id = String(preset?.id || "");
    const zhMap = {
      xai: "Grok (xAI)",
      openrouter: "OpenRouter",
      openai: "OpenAI",
      deepseek: "DeepSeek",
      qwen: "Qwen 通义千问",
      zhipu: "GLM 智谱",
      moonshot: "Kimi",
      minimax: "MiniMax",
      ollama: "Ollama",
      lmstudio: "LM Studio",
      custom: "自定义本地 / OpenAI 接口",
    };
    const enMap = {
      xai: "Grok (xAI)",
      openrouter: "OpenRouter",
      openai: "OpenAI",
      deepseek: "DeepSeek",
      qwen: "Qwen (DashScope)",
      zhipu: "GLM (Zhipu)",
      moonshot: "Kimi (Moonshot)",
      minimax: "MiniMax",
      ollama: "Ollama",
      lmstudio: "LM Studio",
      custom: "Custom Local / OpenAI API",
    };
    return tr(zhMap[id] || preset?.name || id, enMap[id] || preset?.name || id);
  };

  const cloudPresets = useMemo(
    () => ocPresets.filter((p) => p.category === "domestic" || p.category === "overseas"),
    [ocPresets]
  );
  const localAndCustomPresets = useMemo(
    () => ocPresets.filter((p) => p.category === "local" || p.category === "custom"),
    [ocPresets]
  );

  const fetchedDiscoveredModels = useMemo(() => {
    if (!ocTestResult?.ok) return [];
    const list = Array.isArray(ocTestResult.models)
      ? ocTestResult.models
      : Array.isArray(ocTestResult.models_preview)
      ? ocTestResult.models_preview
      : [];
    return list;
  }, [ocTestResult]);

  const filteredDiscoveredModels = useMemo(() => {
    const q = ocFetchedFilter.trim().toLowerCase();
    if (!q) return fetchedDiscoveredModels;
    return fetchedDiscoveredModels.filter((m) => String(m || "").toLowerCase().includes(q));
  }, [fetchedDiscoveredModels, ocFetchedFilter]);

  const activeError = String(curDiag.error || meta.error || "").trim();
  const curPid = curDiag.pid ?? meta.pid ?? null;
  const curVersion = String(curDiag.version || "").trim();

  let curStateKey = "missing";
  let curStateText = tr("未安装", "Not Installed");
  if (!curIsEnabled) {
    curStateKey = "disabled";
    curStateText = tr("已停用 · 只读", "Disabled");
  } else if (activeError) {
    curStateKey = "error";
    curStateText = tr("异常隔离", "Isolated Error");
  } else if (curAlive) {
    curStateKey = "alive";
    curStateText = curPid ? tr(`运行中 · PID ${curPid}`, `Running · PID ${curPid}`) : tr("运行中", "Running");
  } else if (curInstalled) {
    curStateKey = "ready";
    curStateText = curVersion ? tr(`已就绪 · ${curVersion}`, `Ready · ${curVersion}`) : tr("已就绪 · 待命", "Ready · Standby");
  }

  const draftIsLocal = isLocalProviderEntry(ocDraft);
  const activeSavedProvider = ocSelectedId ? ocProviders.find((p) => p.id === ocSelectedId) || null : null;

  const renderInstallDrawer = () =>
    installPreviewOpen && installGuide ? (
      <div className="eng-install-preview" role="region" aria-label={tr("安装指令确认预览", "Install Command Preview")}>
        <div className="eng-install-preview-head">
          <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap", minWidth: 0 }}>
            <EngineMark engineId={installGuide.engine_id} size={14} />
            <strong>
              {tr(
                `官方白名单安装确认 · ${installGuide.engine_name}`,
                `Whitelisted Install Preview · ${installGuide.engine_name}`
              )}
            </strong>
            <span className="eng-proto-badge">{installGuide.os_label}</span>
            <span className="tag-chip mono">{installGuide.package_name}</span>
          </div>
          <button type="button" className="btn btn-xs btn-ghost" onClick={() => setInstallPreviewOpen(false)}>
            <Icon name="close" size={12} />
          </button>
        </div>

        <div className="eng-install-meta-grid">
          <div className="eng-install-cmd-list">
            {(installGuide.install_commands || []).map((cmd, idx) => (
              <code key={idx} className="eng-install-cmd-line">
                {cmd}
              </code>
            ))}
          </div>
          <div className="eng-install-inline-meta">
            <span className="muted-sm">
              {tr("校验命令：", "Verify: ")}
              <code>{installGuide.verify_command}</code>
            </span>
            {installGuide.docs_url && (
              <a href={installGuide.docs_url} target="_blank" rel="noreferrer" className="eng-install-doc-link">
                <Icon name="external" size={11} /> {tr("官方文档", "Official Docs")}
              </a>
            )}
          </div>
        </div>

        <pre className="eng-install-prompt-pre">{installGuide.assistant_prompt}</pre>

        <div className="eng-install-preview-actions">
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={installSending}
            onClick={handleDispatchInstallAssist}
          >
            <Icon name="send" size={12} />
            <span>{installSending ? tr("发送中…", "Sending…") : tr("确认发给助理", "Confirm & Send")}</span>
          </button>
          <button type="button" className="btn btn-xs btn-ghost" onClick={handleCopyInstallPrompt}>
            <Icon name="copy" size={12} />
            <span>{tr("复制提示词", "Copy Prompt")}</span>
          </button>
          <button type="button" className="btn btn-xs btn-ghost" onClick={() => setInstallPreviewOpen(false)}>
            {tr("收起", "Close")}
          </button>
        </div>
      </div>
    ) : null;

  // =========================================================================
  // LEVEL 2: ENGINE DETAIL VIEW
  // =========================================================================
  if (detailEng) {
    const isOpenCode = detailEng === "opencode";
    const showNativeEntry = nativeOcModels.length > 0 || curInstalled || curAlive;

    return (
      <div className="eng-panel eng-detail-view">
        {/* Top Back Navigation + Engine Identity Header */}
        <div className="eng-detail-topbar">
          <button
            type="button"
            className="eng-back-btn"
            onClick={() => {
              setDetailEng(null);
              setInstallPreviewOpen(false);
              setOcHelpOpen(false);
            }}
          >
            <span aria-hidden="true">←</span>
            <span>{tr("返回底层引擎", "Back to Engines")}</span>
          </button>
          {(saveNotice || saveError) && (
            <span className={`eng-inline-feedback ${saveError ? "is-err" : "is-ok"}`}>
              <Icon name={saveError ? "alert" : "check"} size={12} />
              <span>{saveError || saveNotice}</span>
            </span>
          )}
        </div>

        <div className="eng-detail-hero">
          <div className="eng-detail-hero-left">
            <EngineMark engineId={activeEng} size={18} large />
            <div className="eng-detail-hero-meta">
              <div className="eng-detail-hero-title-row">
                <strong className="eng-detail-hero-name">{engineDisplayName(activeEng, snapshot)}</strong>
                <span className={`eng-proto-badge is-${String(curDiag.protocol || meta.protocol || "acp")}`}>
                  {engineProtocolLabel(String(curDiag.protocol || meta.protocol || "acp"))}
                </span>
                <span className={`eng-state-pill is-${curStateKey}`}>
                  <span
                    className={`eng-dot is-${curStateKey === "disabled" ? "missing" : curStateKey} ${
                      curStateKey === "alive" ? "is-breathing" : ""
                    }`}
                  />
                  <span>{curStateText}</span>
                </span>
              </div>
              <div className="eng-detail-hero-sub mono" title={curDiag.binary_path || ""}>
                {curDiag.binary_path || tr(meta.desc_zh || "本机未检测到可执行文件", meta.desc_en || "CLI not found in PATH")}
              </div>
            </div>
          </div>

          <div className="eng-detail-hero-actions">
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              disabled={loading}
              onClick={() => onRefreshProbe?.(true)}
            >
              <Icon name="radar" size={12} />
              <span>{loading ? tr("检测中…", "Probing…") : tr("重测本机", "Re-probe")}</span>
            </button>
            {(activeEng === "codex" || activeEng === "opencode") && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                disabled={codexRefreshing || opencodeModelsLoading}
                onClick={() => handleRefreshCatalog(activeEng)}
              >
                <Icon name="refresh" size={12} />
                <span>
                  {codexRefreshing || opencodeModelsLoading ? tr("刷新中…", "Refreshing…") : tr("刷新模型", "Refresh Models")}
                </span>
              </button>
            )}
            <StudioSwitch
              checked={curIsEnabled}
              ariaLabel={tr(`切换 ${engineDisplayName(activeEng, snapshot)} 启用状态`, `Toggle ${engineDisplayName(activeEng, snapshot)}`)}
              onChange={(nextVal) => patchEngine(activeEng, { enabled: nextVal })}
            />
          </div>
        </div>

        {/* Non-blocking install notice if CLI is missing */}
        {!curInstalled && !curAlive && (
          <div className="oc-uninstall-strip">
            <div style={{ minWidth: 0, flex: "1 1 200px" }}>
              <span className="oc-uninstall-title">
                <Icon name="alert" size={12} />{" "}
                {tr(`本机尚未安装 ${engineDisplayName(activeEng, snapshot)} CLI`, `${engineDisplayName(activeEng, snapshot)} CLI not installed yet`)}
              </span>
              {isOpenCode && (
                <span className="muted-sm">
                  {" · "}
                  {tr("现在即可预配云端 API / 本地模型，安装后自动生效。", "You can pre-configure providers now; active once installed.")}
                </span>
              )}
            </div>
            <button
              type="button"
              className="eng-install-link-btn"
              disabled={installLoading && installTargetEng === activeEng}
              onClick={() => handleOpenInstallPreview(activeEng)}
            >
              <Icon name="bot" size={11} />
              <span>{tr("让助理帮我安装", "Install via Asst")}</span>
            </button>
          </div>
        )}

        {renderInstallDrawer()}
        {installMsg.text && (
          <div className={`eng-inline-feedback ${installMsg.ok ? "is-ok" : "is-err"}`}>
            <Icon name={installMsg.ok ? "check" : "alert"} size={12} />
            <span>{installMsg.text}</span>
          </div>
        )}

        {activeError && (
          <div className="eng-error-banner" role="alert">
            <Icon name="alert" size={13} />
            <span>
              {tr("单引擎故障隔离：", "Isolated Notice: ")}
              {activeError}
            </span>
          </div>
        )}

        {/* Compact Single-Row Defaults Card */}
        <section className="eng-compact-defaults" aria-label={tr("新建会话默认参数", "Session Defaults")}>
          <div className="eng-compact-defaults-row">
            <div className="eng-compact-field">
              <label>{tr("默认模型", "Default Model")}</label>
              <select
                value={curCfg.default_model || ""}
                onChange={(e) => patchCur({ default_model: e.target.value, default_effort: "" })}
              >
                <option value="">
                  {tr(`跟随 ${engineDisplayName(activeEng, snapshot)} 默认`, `Follow ${engineDisplayName(activeEng, snapshot)} default`)}
                </option>
                {curCfg.default_model && !models.some((m) => m.id === curCfg.default_model) && (
                  <option value={curCfg.default_model}>{curCfg.default_model}</option>
                )}
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name || m.id}
                  </option>
                ))}
              </select>
            </div>

            <div className="eng-compact-field">
              <label>{tr("默认权限", "Permission")}</label>
              <select value={curCfg.default_mode || ""} onChange={(e) => patchCur({ default_mode: e.target.value })}>
                {modes.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
            </div>

            {efforts.length > 0 && (
              <div className="eng-compact-field is-narrow">
                <label>{tr("推理强度", "Effort")}</label>
                <select
                  value={curCfg.default_effort || ""}
                  onChange={(e) => patchCur({ default_effort: e.target.value })}
                >
                  <option value="">{tr("默认", "Default")}</option>
                  {efforts.map((ef) => (
                    <option key={ef.id} value={ef.id}>
                      {ef.name}
                    </option>
                  ))}
                </select>
              </div>
            )}

            <div className="eng-compact-field is-cwd">
              <label>{tr("默认工作目录", "Default CWD")}</label>
              <div className="eng-input-inline">
                <input
                  type="text"
                  value={cwdDraft}
                  onChange={(e) => setCwdDraft(e.target.value)}
                  onBlur={() => {
                    if (cwdDraft.trim() !== String(curCfg.default_cwd || "")) {
                      patchCur({ default_cwd: cwdDraft.trim() });
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && cwdDraft.trim() !== String(curCfg.default_cwd || "")) {
                      patchCur({ default_cwd: cwdDraft.trim() });
                    }
                  }}
                  placeholder={tr("留空沿用最近目录", "Follow recent path")}
                />
                {cwdDraft.trim() !== String(curCfg.default_cwd || "") && (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    onClick={() => patchCur({ default_cwd: cwdDraft.trim() })}
                  >
                    {tr("存", "Save")}
                  </button>
                )}
              </div>
            </div>

            <div className="eng-compact-toggle">
              <span className="eng-compact-toggle-label" title={tr("新建会话默认自动审批工具调用", "Auto-approve tool calls on new sessions")}>
                {tr("自动审批", "Auto-approve")}
              </span>
              <StudioSwitch
                checked={curCfg.default_auto_approve !== false}
                ariaLabel={tr("默认自动审批工具调用", "Auto-approve tool calls")}
                onChange={(v) => patchCur({ default_auto_approve: v })}
              />
            </div>

            {codexFastTier && (
              <div className="eng-compact-toggle">
                <span className="eng-compact-toggle-label" title={tr("默认开启 Fast 快速模式", "Enable Fast tier by default")}>
                  {codexFastTier.name || "Fast"}
                </span>
                <StudioSwitch
                  checked={Boolean(curCfg.default_fast)}
                  ariaLabel={tr("默认开启快速模式", "Enable fast mode")}
                  onChange={(v) => patchCur({ default_fast: v })}
                />
              </div>
            )}
          </div>
        </section>

        {/* OpenCode Exclusive Studio: Left Providers · Right Config & Editable Models */}
        {isOpenCode ? (
          <section className="oc-studio-shell" aria-label={tr("OpenCode 厂商与模型工作台", "OpenCode Provider & Model Studio")}>
            {/* LEFT SIDEBAR: Configured Providers + Add Button + Native CLI Read-Only Entry */}
            <aside className="oc-studio-sidebar">
              <div className="oc-sidebar-head">
                <span>{tr("厂商与本地模型", "Providers & Local")}</span>
                <span className="oc-count-pill">{ocProviders.length}</span>
              </div>

              <div className="oc-sidebar-list" role="listbox" aria-label={tr("已配置厂商列表", "Configured Providers")}>
                {ocProviders.length > 0 ? (
                  ocProviders.map((prov) => {
                    const enabled = prov.enabled !== false;
                    const isLocal = isLocalProviderEntry(prov);
                    const isActive = ocRightView === "editor" && ocSelectedId === prov.id;
                    const mCount = Array.isArray(prov.models) ? prov.models.length : 0;
                    return (
                      <button
                        key={prov.id}
                        type="button"
                        role="option"
                        aria-selected={isActive}
                        className={`oc-sidebar-item ${isActive ? "is-active" : ""} ${enabled ? "" : "is-disabled"}`}
                        onClick={() => hydrateDraftFromProvider(prov)}
                      >
                        <div className="oc-sidebar-item-top">
                          <ProviderMark providerId={prov.id} presetId={prov.preset_id} size={14} />
                          <span className="oc-sidebar-item-name" title={prov.name || prov.id}>
                            {prov.name || prov.id}
                          </span>
                          <span
                            className={`eng-dot ${enabled ? "is-alive" : "is-missing"}`}
                            title={enabled ? tr("已启用", "Enabled") : tr("已停用", "Disabled")}
                          />
                        </div>
                        <div className="oc-sidebar-item-meta">
                          <span className={`oc-type-tag ${isLocal ? "is-local" : "is-cloud"}`}>
                            {isLocal ? tr("本地模型", "Local") : tr("云端 API", "Cloud API")}
                          </span>
                          <span className="oc-sidebar-item-sub">
                            {tr(`${mCount} 模型`, `${mCount} models`)}
                            {" · "}
                            {prov.has_key
                              ? prov.masked_key
                              : isLocal || !prov.requires_api_key
                              ? tr("免 Key", "Keyless")
                              : tr("未设 Key", "No Key")}
                          </span>
                        </div>
                      </button>
                    );
                  })
                ) : (
                  <div className="oc-sidebar-empty">
                    {ocProvidersLoading
                      ? tr("正在读取厂商配置…", "Loading providers…")
                      : tr("尚未添加自定义厂商或本地模型", "No providers configured yet")}
                  </div>
                )}
              </div>

              <div className="oc-sidebar-foot">
                <button
                  type="button"
                  className={`oc-add-provider-btn ${ocRightView === "picker" ? "is-active" : ""}`}
                  onClick={() => {
                    setOcSelectedId("");
                    setOcTestResult(null);
                    setOcNotice({ ok: false, text: "" });
                    setOcRightView("picker");
                  }}
                >
                  <Icon name="plus" size={13} />
                  <span>{tr("添加厂商 / 本地模型", "Add Provider / Local")}</span>
                </button>

                {showNativeEntry && (
                  <button
                    type="button"
                    className={`oc-native-entry ${ocRightView === "native" ? "is-active" : ""}`}
                    onClick={() => {
                      setOcRightView("native");
                      setOcHelpOpen(false);
                    }}
                  >
                    <div className="oc-native-entry-left">
                      <Icon name="lock" size={11} />
                      <span>{tr("本机 CLI 自带模型", "Native CLI Models")}</span>
                    </div>
                    <span className="oc-readonly-tag">
                      {tr("只读", "RO")} · {nativeOcModels.length}
                    </span>
                  </button>
                )}
              </div>
            </aside>

            {/* RIGHT MAIN PANE */}
            <div className="oc-studio-main">
              {/* MODE 1: GROUPED PRESET PICKER */}
              {ocRightView === "picker" && (
                <div className="oc-picker-pane">
                  <div className="oc-pane-head">
                    <div>
                      <strong className="oc-pane-title">{tr("选择厂商或本地模型服务", "Choose a Provider or Local Server")}</strong>
                      <div className="oc-pane-sub">
                        {tr("支持主流云端 OpenAI 兼容接口与本地 127.0.0.1 模型服务，均可拉取并原地编辑模型", "Connect cloud OpenAI-compatible APIs or local 127.0.0.1 servers with full model editing")}
                      </div>
                    </div>
                    {ocProviders.length > 0 && (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => hydrateDraftFromProvider(ocProviders[0])}
                      >
                        {tr("返回已配厂商", "Back")}
                      </button>
                    )}
                  </div>

                  <div className="oc-preset-group">
                    <div className="oc-preset-group-title">
                      <span className="oc-type-tag is-cloud">{tr("云端 API", "Cloud API")}</span>
                      <span className="muted-sm">{tr("官方 HTTPS 接口 · 需 API Key", "Official HTTPS endpoints")}</span>
                    </div>
                    <div className="oc-preset-grid">
                      {cloudPresets.map((preset) => {
                        const saved = ocProviders.find((p) => p.id === preset.id);
                        return (
                          <button
                            key={preset.id}
                            type="button"
                            className={`oc-preset-card ${saved ? "is-configured" : ""}`}
                            onClick={() => handleSelectOcPreset(preset)}
                          >
                            <ProviderMark providerId={preset.id} presetId={preset.id} size={15} />
                            <div className="oc-preset-card-info">
                              <span className="oc-preset-card-name">{presetShortLabel(preset)}</span>
                              <span className="oc-preset-card-url mono">{preset.base_url.replace(/^https?:\/\//, "")}</span>
                            </div>
                            {saved && <span className="oc-preset-saved-tag">{tr("已配", "Added")}</span>}
                          </button>
                        );
                      })}
                    </div>
                  </div>

                  <div className="oc-preset-group">
                    <div className="oc-preset-group-title">
                      <span className="oc-type-tag is-local">{tr("本地模型 / 自定义", "Local / Custom")}</span>
                      <span className="muted-sm">{tr("免 Key 本地服务（Ollama / LM Studio / vLLM）或自建网关", "Keyless local services or custom gateways")}</span>
                    </div>
                    <div className="oc-preset-grid">
                      {localAndCustomPresets.map((preset) => {
                        const saved = !preset.is_custom_template
                          ? ocProviders.find((p) => p.id === preset.id)
                          : null;
                        return (
                          <button
                            key={preset.id}
                            type="button"
                            className={`oc-preset-card ${saved ? "is-configured" : ""}`}
                            onClick={() => handleSelectOcPreset(preset)}
                          >
                            <ProviderMark providerId={preset.id} presetId={preset.id} size={15} />
                            <div className="oc-preset-card-info">
                              <span className="oc-preset-card-name">{presetShortLabel(preset)}</span>
                              <span className="oc-preset-card-url mono">
                                {preset.base_url
                                  ? preset.base_url.replace(/^https?:\/\//, "")
                                  : tr("任意 HTTPS 或 127.0.0.1 兼容地址", "Any HTTPS or 127.0.0.1 /v1 URL")}
                              </span>
                            </div>
                            {saved && <span className="oc-preset-saved-tag">{tr("已配", "Added")}</span>}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </div>
              )}

              {/* MODE 2: NATIVE CLI READ-ONLY MODELS */}
              {ocRightView === "native" && (
                <div className="oc-native-pane">
                  <div className="oc-pane-head">
                    <div>
                      <div style={{ display: "flex", alignItems: "center", gap: 7, flexWrap: "wrap" }}>
                        <strong className="oc-pane-title">{tr("本机 OpenCode CLI 自带模型", "Native OpenCode CLI Models")}</strong>
                        <span className="oc-readonly-tag">{tr("只读", "Read-only")}</span>
                      </div>
                      <div className="oc-pane-sub">
                        {tr(
                          "来自本机 OpenCode CLI 自身探测的原生模型目录，仅作查看参考；若需增改模型或接入自定义/本地接口，请在左侧选择或添加厂商。",
                          "Detected directly from your local OpenCode CLI (read-only). Add or edit custom/local models via providers on the left."
                        )}
                      </div>
                    </div>
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      disabled={opencodeModelsLoading}
                      onClick={() => handleRefreshCatalog("opencode")}
                    >
                      <Icon name="refresh" size={12} />
                      <span>{opencodeModelsLoading ? tr("刷新中…", "Refreshing…") : tr("重新探测", "Refresh")}</span>
                    </button>
                  </div>

                  {nativeOcModels.length > 0 ? (
                    <>
                      <input
                        type="search"
                        className="oc-search-input"
                        value={ocNativeFilter}
                        onChange={(e) => setOcNativeFilter(e.target.value)}
                        placeholder={tr(`筛选 ${nativeOcModels.length} 个自带模型…`, `Filter ${nativeOcModels.length} native models…`)}
                      />
                      <div className="oc-native-list">
                        {filteredNativeOcModels.map((m) => (
                          <div key={m.id} className="oc-native-row">
                            <code className="mono">{m.id}</code>
                            {m.name && m.name !== m.id && <span className="muted-sm">{m.name}</span>}
                          </div>
                        ))}
                        {filteredNativeOcModels.length === 0 && (
                          <div className="oc-empty-hint">{tr("没有匹配的自带模型", "No matching native models")}</div>
                        )}
                      </div>
                    </>
                  ) : (
                    <div className="oc-empty-hint">
                      {tr(
                        "当前未从本机 OpenCode CLI 探测到原生自带模型（可先配置右侧自定义/本地厂商，或点右上角重新探测）。",
                        "No native models detected from local OpenCode CLI yet."
                      )}
                    </div>
                  )}
                </div>
              )}

              {/* MODE 3: PROVIDER EDITOR (CONNECTION + FETCHED CHECKLIST + EDITABLE MODELS) */}
              {ocRightView === "editor" && (
                <form className="oc-editor-pane" onSubmit={handleSaveOcProvider}>
                  {/* Top Header */}
                  <div className="oc-editor-head">
                    <div className="oc-editor-head-left">
                      <ProviderMark providerId={ocDraft.id || ocDraft.preset_id} presetId={ocDraft.preset_id} size={16} />
                      <div style={{ minWidth: 0 }}>
                        <div className="oc-editor-title-row">
                          <strong className="oc-editor-title">
                            {ocDraft.name || (ocSelectedId ? ocSelectedId : tr("新建自定义厂商", "New Custom Provider"))}
                          </strong>
                          <span className={`oc-type-tag ${draftIsLocal ? "is-local" : "is-cloud"}`}>
                            {draftIsLocal ? tr("本地模型", "Local") : tr("云端 API", "Cloud API")}
                          </span>
                          {ocSelectedId && <code className="oc-provider-id">{ocSelectedId}</code>}
                        </div>
                      </div>
                    </div>

                    <div className="oc-editor-head-actions">
                      <div className="oc-help-wrap">
                        <button
                          type="button"
                          className="eng-micro-btn oc-help-btn"
                          aria-label={tr("密钥安全存储说明", "Secret storage security info")}
                          title={tr(
                            "密钥以 0600 独立落盘至 data/engine_secrets.json，仅经环境变量注入进程，零改动 ~/.config/opencode/",
                            "API keys are isolated at 0600 in data/engine_secrets.json and injected via env only; ~/.config/opencode/ is never modified"
                          )}
                          onClick={() => setOcHelpOpen((v) => !v)}
                        >
                          <Icon name="help" size={12} />
                        </button>
                        {ocHelpOpen && (
                          <div className="oc-help-popover" role="tooltip">
                            <div className="oc-help-popover-title">
                              <Icon name="shield" size={12} />
                              <span>{tr("隔离存储与零侵入注入", "Isolated Storage & Zero-Touch Injection")}</span>
                            </div>
                            <p>
                              {tr(
                                "API Key 以 0600 权限独立保存在 Swarmunity 的 data/engine_secrets.json，仅经子进程环境变量（OPENCODE_CONFIG_CONTENT + {env:...}）注入，绝不改动本机 ~/.config/opencode/。",
                                "API keys are isolated (0600) in Swarmunity's data/engine_secrets.json and injected via subprocess env only, never touching ~/.config/opencode/."
                              )}
                            </p>
                          </div>
                        )}
                      </div>

                      <StudioSwitch
                        checked={ocDraft.enabled !== false}
                        disabled={ocSaving}
                        ariaLabel={tr("启停该厂商", "Toggle provider")}
                        onChange={(nextVal) => {
                          if (activeSavedProvider) {
                            handleToggleOcProvider(activeSavedProvider, nextVal);
                          } else {
                            setOcDraft((d) => ({ ...d, enabled: nextVal }));
                          }
                        }}
                      />

                      {activeSavedProvider && (
                        <button
                          type="button"
                          className="eng-micro-btn is-danger"
                          title={tr("删除厂商", "Delete provider")}
                          disabled={ocSaving}
                          onClick={() => handleDeleteOcProvider(activeSavedProvider)}
                        >
                          <Icon name="trash" size={12} />
                        </button>
                      )}
                    </div>
                  </div>

                  {/* Connection Settings */}
                  <div className="oc-conn-block">
                    <div className="oc-conn-grid">
                      <div className="eng-field">
                        <label className="field-label">{tr("厂商名称 *", "Display Name *")}</label>
                        <input
                          type="text"
                          required
                          value={ocDraft.name}
                          onChange={(e) => setOcDraft((d) => ({ ...d, name: e.target.value }))}
                          placeholder={tr("如：Ollama 本地 / DeepSeek", "e.g. Ollama Local / DeepSeek")}
                        />
                      </div>
                      <div className="eng-field">
                        <label className="field-label">{tr("厂商 ID（前缀）*", "Provider ID *")}</label>
                        <input
                          type="text"
                          required
                          disabled={Boolean(ocSelectedId)}
                          value={ocDraft.id}
                          onChange={(e) =>
                            setOcDraft((d) => ({
                              ...d,
                              id: e.target.value.toLowerCase().replace(/[^a-z0-9_-]/g, ""),
                            }))
                          }
                          placeholder="ollama / deepseek / my-local"
                          className="mono"
                        />
                      </div>

                      <div className="eng-field is-span-2">
                        <label className="field-label">{tr("Base URL（云端 HTTPS 或本地服务地址）*", "Base URL *")}</label>
                        <input
                          type="url"
                          required
                          value={ocDraft.base_url}
                          onChange={(e) => setOcDraft((d) => ({ ...d, base_url: e.target.value }))}
                          placeholder="https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1"
                          className="mono"
                        />
                        <div className="oc-field-hint">
                          {tr(
                            "支持云端 HTTPS 与本地 127.0.0.1 白名单端口模型服务（Ollama :11434 · LM Studio :1234 · vLLM :8000 / :8080 等）",
                            "Supports cloud HTTPS & local 127.0.0.1 model ports (Ollama :11434, LM Studio :1234, vLLM :8000/:8080, etc.)"
                          )}
                        </div>
                      </div>

                      <div className="eng-field is-span-2">
                        <div className="oc-key-label-bar">
                          <label className="field-label" style={{ margin: 0 }}>
                            {tr("API Key", "API Key")}
                            {(draftIsLocal || !ocDraft.requires_api_key) && (
                              <span className="oc-field-opt">{tr(" · 本地免 Key 可留空", " · Optional / Keyless")}</span>
                            )}
                          </label>
                          {ocEditingKeyInfo.has_key && (
                            <span className="oc-key-pill is-saved">
                              <Icon name="shield" size={10} />
                              <span>{tr(`已存 ${ocEditingKeyInfo.masked_key}`, `Saved ${ocEditingKeyInfo.masked_key}`)}</span>
                            </span>
                          )}
                        </div>
                        <div className="eng-input-inline">
                          <input
                            type={ocShowKey ? "text" : "password"}
                            autoComplete="new-password"
                            value={ocDraft.api_key}
                            disabled={Boolean(ocDraft.clear_api_key)}
                            onChange={(e) =>
                              setOcDraft((d) => ({ ...d, api_key: e.target.value, clear_api_key: false }))
                            }
                            placeholder={
                              ocEditingKeyInfo.has_key
                                ? tr(`已保存 (${ocEditingKeyInfo.masked_key})，留空保留原密钥`, `Saved (${ocEditingKeyInfo.masked_key}); leave blank to keep`)
                                : draftIsLocal || !ocDraft.requires_api_key
                                ? tr("本地免 Key，可留空", "Optional for local servers")
                                : "sk-..."
                            }
                          />
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            title={ocShowKey ? tr("隐藏密钥", "Hide key") : tr("显示密钥", "Show key")}
                            onClick={() => setOcShowKey((v) => !v)}
                          >
                            <Icon name={ocShowKey ? "eye-off" : "eye"} size={13} />
                          </button>
                          <button
                            type="button"
                            className="btn btn-xs btn-accent oc-fetch-models-btn"
                            disabled={ocTesting || !ocDraft.base_url.trim()}
                            onClick={handleTestOcProvider}
                          >
                            <Icon name="radar" size={12} />
                            <span>
                              {ocTesting
                                ? tr("拉取中…", "Fetching…")
                                : tr("获取模型 / 测试连通", "Fetch Models / Test")}
                            </span>
                          </button>
                        </div>
                        {ocEditingKeyInfo.has_key && (
                          <div className="oc-clear-key-bar">
                            <span className="muted-sm">{tr("保存时显式清空已存储密钥", "Clear stored API key on save")}</span>
                            <StudioSwitch
                              checked={Boolean(ocDraft.clear_api_key)}
                              ariaLabel={tr("清空已保存密钥", "Clear stored API key")}
                              onChange={(checked) =>
                                setOcDraft((d) => ({
                                  ...d,
                                  clear_api_key: checked,
                                  api_key: checked ? "" : d.api_key,
                                }))
                              }
                            />
                          </div>
                        )}
                      </div>
                    </div>

                    {/* Live `/models` Fetch Result & Searchable Checklist */}
                    {ocTestResult && (
                      <div className={`oc-test-result ${ocTestResult.ok ? "is-ok" : "is-err"}`}>
                        <div className="oc-test-result-head">
                          <Icon name={ocTestResult.ok ? "check" : "alert"} size={13} />
                          <span className="oc-test-result-msg">
                            {ocTestResult.ok ? ocTestResult.message : ocTestResult.error}
                          </span>
                          {ocTestResult.ok && typeof ocTestResult.latency_ms === "number" && (
                            <span className="oc-latency-pill mono">{ocTestResult.latency_ms}ms</span>
                          )}
                        </div>

                        {ocTestResult.ok && fetchedDiscoveredModels.length > 0 && (
                          <div className="oc-discovered-wrap">
                            <div className="oc-discovered-toolbar">
                              <input
                                type="search"
                                className="oc-search-input is-compact"
                                value={ocFetchedFilter}
                                onChange={(e) => setOcFetchedFilter(e.target.value)}
                                placeholder={tr(
                                  `搜索已拉取的 ${fetchedDiscoveredModels.length} 个模型…`,
                                  `Filter ${fetchedDiscoveredModels.length} fetched models…`
                                )}
                              />
                              <span className="oc-discovered-stat">
                                {tr(
                                  `已勾选 ${fetchedDiscoveredModels.filter((m) => (ocDraft.models || []).includes(m)).length}/${fetchedDiscoveredModels.length}`,
                                  `${fetchedDiscoveredModels.filter((m) => (ocDraft.models || []).includes(m)).length}/${fetchedDiscoveredModels.length} selected`
                                )}
                              </span>
                            </div>

                            <div className="oc-fetched-checklist" role="list" aria-label={tr("拉取到的模型清单", "Fetched Models")}>
                              {filteredDiscoveredModels.map((mid) => {
                                const checked = (ocDraft.models || []).includes(mid);
                                return (
                                  <label
                                    key={mid}
                                    role="listitem"
                                    className={`oc-fetched-row ${checked ? "is-checked" : ""}`}
                                  >
                                    <input
                                      type="checkbox"
                                      checked={checked}
                                      onChange={() => handleToggleDiscoveredModel(mid)}
                                    />
                                    <code className="mono oc-fetched-id">{mid}</code>
                                    <span className="oc-fetched-state">
                                      {checked ? tr("已加入", "Added") : tr("点击加入", "Add")}
                                    </span>
                                  </label>
                                );
                              })}
                              {filteredDiscoveredModels.length === 0 && (
                                <div className="oc-empty-hint">{tr("没有匹配的模型", "No matching models")}</div>
                              )}
                            </div>
                          </div>
                        )}
                      </div>
                    )}
                  </div>

                  {/* Editable Models Manager (Both Cloud API & Local Models) */}
                  <div className="oc-models-section">
                    <div className="oc-models-head">
                      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <strong className="oc-models-title">{tr("已配置模型", "Configured Models")}</strong>
                        <span className="oc-count-pill">{(ocDraft.models || []).length}</span>
                      </div>
                      <span className="oc-models-tip">
                        {tr("点击铅笔或双击模型 ID 原地修改", "Click pencil or double-click ID to edit inline")}
                      </span>
                    </div>

                    {(ocDraft.models || []).length > 0 ? (
                      <div className="oc-model-list" role="list" aria-label={tr("已配置模型列表", "Configured Models List")}>
                        {ocDraft.models.map((mid, idx) => {
                          const isEditingRow = editingModelIdx === idx;
                          return (
                            <div
                              key={`${mid}-${idx}`}
                              role="listitem"
                              className={`oc-model-row ${isEditingRow ? "is-editing" : ""}`}
                            >
                              {isEditingRow ? (
                                <div className="oc-model-edit-wrap">
                                  <div className="oc-model-edit-line">
                                    <input
                                      type="text"
                                      className="mono oc-model-inline-input"
                                      autoFocus
                                      value={editingModelVal}
                                      aria-label={tr("编辑模型 ID", "Edit model ID")}
                                      onChange={(e) => {
                                        const val = e.target.value;
                                        setEditingModelVal(val);
                                        setEditingModelErr(validateInlineEditCandidate(idx, val));
                                      }}
                                      onKeyDown={(e) => {
                                        if (e.key === "Enter") {
                                          e.preventDefault();
                                          commitInlineEditModel();
                                        } else if (e.key === "Escape") {
                                          e.preventDefault();
                                          cancelInlineEditModel();
                                        }
                                      }}
                                    />
                                    <button
                                      type="button"
                                      className="eng-micro-btn is-confirm"
                                      title={tr("确认修改 (Enter)", "Save (Enter)")}
                                      disabled={Boolean(editingModelErr)}
                                      onClick={commitInlineEditModel}
                                    >
                                      <Icon name="check" size={12} />
                                    </button>
                                    <button
                                      type="button"
                                      className="eng-micro-btn"
                                      title={tr("取消 (Esc)", "Cancel (Esc)")}
                                      onClick={cancelInlineEditModel}
                                    >
                                      <Icon name="close" size={12} />
                                    </button>
                                  </div>
                                  {editingModelErr && <div className="oc-model-err">{editingModelErr}</div>}
                                </div>
                              ) : (
                                <>
                                  <div
                                    className="oc-model-row-main"
                                    title={tr("双击原地编辑模型 ID", "Double-click to edit model ID")}
                                    onDoubleClick={() => startInlineEditModel(idx, mid)}
                                  >
                                    <code className="mono oc-model-row-id">{mid}</code>
                                    {(ocSelectedId || ocDraft.id) && (
                                      <span className="oc-model-row-ref mono">
                                        {(ocSelectedId || ocDraft.id).trim()}/{mid}
                                      </span>
                                    )}
                                  </div>
                                  <div className="oc-model-row-actions">
                                    <button
                                      type="button"
                                      className="eng-micro-btn"
                                      title={tr("编辑模型 ID", "Edit model ID")}
                                      aria-label={tr(`编辑模型 ${mid}`, `Edit model ${mid}`)}
                                      onClick={() => startInlineEditModel(idx, mid)}
                                    >
                                      <Icon name="edit" size={12} />
                                    </button>
                                    <button
                                      type="button"
                                      className="eng-micro-btn is-danger"
                                      title={tr("移除模型", "Remove model")}
                                      aria-label={tr(`移除模型 ${mid}`, `Remove model ${mid}`)}
                                      onClick={() => handleRemoveOcModel(mid)}
                                    >
                                      <Icon name="trash" size={12} />
                                    </button>
                                  </div>
                                </>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    ) : (
                      <div className="oc-empty-hint">
                        {tr(
                          "暂无已加入模型。可点击上方「获取模型 / 测试连通」一键勾选，或在下方手动输入添加。",
                          "No models yet. Click 'Fetch Models / Test' above or enter a model ID below."
                        )}
                      </div>
                    )}

                    {/* Manual Add Row */}
                    <div className="oc-model-add-wrap">
                      <div className="eng-input-inline">
                        <input
                          type="text"
                          className="mono"
                          value={ocModelInput}
                          onChange={(e) => {
                            setOcModelInput(e.target.value);
                            if (ocModelInputErr) setOcModelInputErr("");
                          }}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              handleAddOcModelRow();
                            }
                          }}
                          placeholder={tr(
                            "手动输入模型 ID 回车添加（支持逗号分隔），如 qwen2.5-coder:14b",
                            "Type model ID and press Enter (comma-separated)"
                          )}
                        />
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handleAddOcModelRow()}>
                          <Icon name="plus" size={12} />
                          <span>{tr("添加", "Add")}</span>
                        </button>
                      </div>
                      {ocModelInputErr && <div className="oc-model-err">{ocModelInputErr}</div>}
                    </div>
                  </div>

                  {/* Sticky Editor Footer */}
                  <div className="oc-editor-foot">
                    <div className="oc-editor-foot-status">
                      {ocNotice.text && (
                        <span className={`eng-inline-feedback ${ocNotice.ok ? "is-ok" : "is-err"}`}>
                          <Icon name={ocNotice.ok ? "check" : "alert"} size={12} />
                          <span>{ocNotice.text}</span>
                        </span>
                      )}
                    </div>
                    <div className="oc-wizard-foot-right">
                      {!ocSelectedId && (
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          onClick={() => {
                            if (ocProviders.length > 0) {
                              hydrateDraftFromProvider(ocProviders[0]);
                            } else {
                              setOcRightView("picker");
                            }
                          }}
                        >
                          {tr("取消", "Cancel")}
                        </button>
                      )}
                      <button type="submit" className="btn btn-sm btn-primary" disabled={ocSaving}>
                        <Icon name="save" size={12} />
                        <span>{ocSaving ? tr("保存中…", "Saving…") : tr("保存并刷新模型", "Save & Refresh Models")}</span>
                      </button>
                    </div>
                  </div>
                </form>
              )}
            </div>
          </section>
        ) : (
          /* Non-OpenCode Engine Detail Summary Card */
          <section className="eng-studio-card">
            <div className="eng-detail-info-grid">
              <div className="eng-detail-info-item">
                <span className="eng-detail-info-label">{tr("已接入运行角色", "Integrated Roles")}</span>
                <div className="eng-card-roles" title={roleTooltipText}>
                  <span className="eng-role-pill">{tr("会话", "Chat")}</span>
                  {meta.supports_assistant && <span className="eng-role-pill">{tr("助理", "Asst")}</span>}
                  {meta.supports_usage_monitor && <span className="eng-role-pill">{tr("额度", "Usage")}</span>}
                </div>
                <span className="muted-sm">{roleTooltipText}</span>
              </div>
              <div className="eng-detail-info-item">
                <span className="eng-detail-info-label">{tr("可用模型目录", "Available Models")}</span>
                <strong style={{ fontSize: 14 }}>
                  {tr(`${models.length} 个模型`, `${models.length} models`)}
                </strong>
                {models.length > 0 && (
                  <div className="oc-provider-models" style={{ marginTop: 4 }}>
                    {models.slice(0, 8).map((m) => (
                      <span key={m.id} className="oc-model-badge mono">
                        {m.name || m.id}
                      </span>
                    ))}
                    {models.length > 8 && <span className="oc-model-more">+{models.length - 8}</span>}
                  </div>
                )}
              </div>
            </div>
          </section>
        )}
      </div>
    );
  }

  // =========================================================================
  // LEVEL 1: CLEAN 2-COLUMN ENGINE OVERVIEW GRID + REMOTE SSH HOSTS
  // =========================================================================
  return (
    <div className="eng-panel">
      {/* 1. Compact Studio Overview Bar */}
      <div className="eng-overview-bar">
        <div className="eng-overview-metrics">
          <div className="eng-metric">
            <span className="eng-metric-label">{tr("已启用", "Enabled")}</span>
            <strong className="eng-metric-val">
              <span>
                {overviewStats.enabled}
                <span className="eng-metric-sub">/{overviewStats.total}</span>
              </span>
            </strong>
          </div>
          <span className="eng-metric-sep" aria-hidden="true" />
          <div className="eng-metric">
            <span className="eng-metric-label">{tr("已安装", "Installed")}</span>
            <strong className="eng-metric-val">{overviewStats.installed}</strong>
          </div>
          <span className="eng-metric-sep" aria-hidden="true" />
          <div className="eng-metric">
            <span className="eng-metric-label">{tr("运行中", "Running")}</span>
            <strong className={`eng-metric-val ${overviewStats.running > 0 ? "is-live" : ""}`}>
              {overviewStats.running > 0 && <span className="eng-dot is-alive is-breathing" />}
              {overviewStats.running}
            </strong>
          </div>
          <span className="eng-metric-sep" aria-hidden="true" />
          <div className="eng-metric">
            <span className="eng-metric-label">{tr("API / 本地厂商", "Providers")}</span>
            <strong className="eng-metric-val">{overviewStats.providers}</strong>
          </div>
        </div>
        <button
          type="button"
          className="btn btn-xs btn-ghost eng-reprobe-btn"
          disabled={loading}
          onClick={() => onRefreshProbe?.(true)}
        >
          <Icon name="radar" size={12} />
          <span>{loading ? tr("检测中…", "Probing…") : tr("重新检测", "Re-probe")}</span>
        </button>
      </div>

      {/* 2. Local Engines 2-Column Studio Card Grid */}
      <section className="eng-section">
        <div className="eng-section-head">
          <div className="eng-section-title">
            <span>{tr("本机托管引擎", "Local Managed Engines")}</span>
            <span className="eng-section-hint">
              {tr("点击引擎卡片进入专属配置 · 开关免重启即时生效", "Click a card to configure · toggles apply live")}
            </span>
          </div>
          {(saveNotice || saveError) && (
            <span className={`eng-inline-feedback ${saveError ? "is-err" : "is-ok"}`}>
              <Icon name={saveError ? "alert" : "check"} size={12} />
              <span>{saveError || saveNotice}</span>
            </span>
          )}
        </div>

        <div className="eng-card-grid" role="list" aria-label={tr("托管引擎网格", "Managed Engines Grid")}>
          {engineEntries.map((e) => {
            const d = diagnostics?.[e.id] || {};
            const cfg = engineSettings?.[e.id];
            const isEnabled = cfg ? cfg.enabled !== false : e.enabled !== false;
            const alive = Boolean(d.alive ?? e.alive);
            const installed = Boolean(d.installed ?? e.installed ?? alive);
            const pid = d.pid ?? e.pid ?? null;
            const version = String(d.version || "").trim();
            const errText = String(d.error || e.error || "").trim();
            const proto = String(d.protocol || e.protocol || "acp");
            const activeSess = Number(d.active_sessions ?? e.sessions?.active ?? 0);
            const runningSess = Number(d.running_sessions ?? e.sessions?.running ?? 0);
            const modelCount = getEngineModels(snapshot, e.id, null, e.id === "opencode" ? opencodeModels : null).length;
            const isOpenCodeCard = e.id === "opencode";
            const canEnterDetail = installed || alive || isOpenCodeCard;

            let stateKey = "missing";
            let stateText = tr("未安装", "Not Installed");
            if (!isEnabled) {
              stateKey = "disabled";
              stateText = tr("已停用 · 只读", "Disabled");
            } else if (errText) {
              stateKey = "error";
              stateText = tr("异常隔离", "Isolated Error");
            } else if (alive) {
              stateKey = "alive";
              stateText = pid ? tr(`运行中 · PID ${pid}`, `Running · PID ${pid}`) : tr("运行中", "Running");
            } else if (installed) {
              stateKey = "ready";
              stateText = version ? tr(`已就绪 · ${version}`, `Ready · ${version}`) : tr("已就绪 · 待命", "Ready · Standby");
            }

            return (
              <div
                key={e.id}
                role="listitem"
                tabIndex={0}
                className={`eng-card is-state-${stateKey}`}
                onClick={() => {
                  if (canEnterDetail) {
                    handleEnterDetail(e.id);
                  } else {
                    handleOpenInstallPreview(e.id);
                  }
                }}
                onKeyDown={(ev) => {
                  if (ev.key === "Enter" || ev.key === " ") {
                    ev.preventDefault();
                    if (canEnterDetail) {
                      handleEnterDetail(e.id);
                    } else {
                      handleOpenInstallPreview(e.id);
                    }
                  }
                }}
              >
                <div className="eng-card-body">
                  <div className="eng-card-top">
                    <div className="eng-card-id">
                      <EngineMark engineId={e.id} size={16} />
                      <div className="eng-card-name-wrap">
                        <div className="eng-card-name-row">
                          <strong className="eng-card-name">{engineDisplayName(e.id, snapshot)}</strong>
                          <span className={`eng-proto-badge is-${proto}`}>{engineProtocolLabel(proto)}</span>
                        </div>
                        <div className={`eng-state-line is-${stateKey}`}>
                          <span
                            className={`eng-dot is-${stateKey === "disabled" ? "missing" : stateKey} ${
                              stateKey === "alive" ? "is-breathing" : ""
                            }`}
                          />
                          <span className="eng-state-text" title={stateText}>
                            {stateText}
                          </span>
                        </div>
                      </div>
                    </div>
                    <StudioSwitch
                      checked={isEnabled}
                      ariaLabel={tr(`切换 ${engineDisplayName(e.id, snapshot)} 启用状态`, `Toggle ${engineDisplayName(e.id, snapshot)}`)}
                      onChange={(nextVal) => patchEngine(e.id, { enabled: nextVal })}
                    />
                  </div>

                  <div className="eng-card-stats">
                    <span>
                      {tr(`活跃会话 ${activeSess}`, `${activeSess} active`)}
                      {runningSess > 0 ? tr(` (${runningSess} 运行)`, ` (${runningSess} live)`) : ""}
                    </span>
                    <span className="eng-stat-dot" aria-hidden="true">·</span>
                    <span>{tr(`模型 ${modelCount}`, `${modelCount} models`)}</span>
                    {isOpenCodeCard && ocProviders.length > 0 && (
                      <>
                        <span className="eng-stat-dot" aria-hidden="true">·</span>
                        <span>{tr(`${ocProviders.length} 厂商`, `${ocProviders.length} providers`)}</span>
                      </>
                    )}
                  </div>

                  {errText && (
                    <div className="eng-card-err" title={errText}>
                      <Icon name="alert" size={11} />
                      <span>{errText}</span>
                    </div>
                  )}
                </div>

                <div className="eng-card-foot">
                  <div className="eng-card-roles" title={roleTooltipText}>
                    <span className="eng-role-prefix">{tr("支持：", "Roles:")}</span>
                    <span className="eng-role-pill">{tr("会话", "Chat")}</span>
                    {e.supports_assistant && <span className="eng-role-pill">{tr("助理", "Asst")}</span>}
                    {e.supports_usage_monitor && <span className="eng-role-pill">{tr("额度", "Usage")}</span>}
                  </div>
                  <div className="eng-card-actions">
                    {!installed && !alive && !isOpenCodeCard ? (
                      <button
                        type="button"
                        className="eng-install-link-btn"
                        disabled={installLoading && installTargetEng === e.id}
                        onClick={(ev) => {
                          ev.stopPropagation();
                          handleOpenInstallPreview(e.id);
                        }}
                      >
                        <Icon name="bot" size={11} />
                        <span>
                          {installLoading && installTargetEng === e.id
                            ? tr("读取中…", "Loading…")
                            : tr("让助理帮我安装", "Install via Asst")}
                        </span>
                      </button>
                    ) : (
                      <span className="eng-enter-link">
                        {isOpenCodeCard ? tr("管理 ›", "Manage ›") : tr("配置 ›", "Configure ›")}
                      </span>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>

        {/* Whitelisted Assistant Install Confirmation Drawer */}
        {renderInstallDrawer()}

        {installMsg.text && (
          <div className={`eng-inline-feedback ${installMsg.ok ? "is-ok" : "is-err"}`}>
            <Icon name={installMsg.ok ? "check" : "alert"} size={12} />
            <span>{installMsg.text}</span>
          </div>
        )}
      </section>

      {/* 3. Remote SSH Hosts Card (Cohesive Studio Style) */}
      <section className="eng-studio-card">
        <div className="eng-studio-head">
          <div className="eng-studio-head-left">
            <span className="eng-emblem is-ssh" aria-hidden="true">
              <Icon name="remote-host" size={15} />
            </span>
            <div style={{ minWidth: 0 }}>
              <div className="eng-studio-title">
                <strong>{tr("远程 SSH 主机", "Remote SSH Hosts")}</strong>
                {Array.isArray(sshHosts) && sshHosts.length > 0 && (
                  <span className="eng-proto-badge">{sshHosts.length}</span>
                )}
              </div>
              <div className="eng-studio-sub">
                {tr(
                  "免密 SSH 远程拉起 agy / Codex / OpenCode / Kiro 会话，远程机无需装 Swarmunity",
                  "Launch remote agy / Codex / OpenCode / Kiro sessions over passwordless SSH"
                )}
              </div>
            </div>
          </div>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap", flexShrink: 0 }}>
            <button type="button" className="btn btn-xs btn-ghost" disabled={sshBusy} onClick={handleLoadSshAliases}>
              {tr("导入 ~/.ssh/config", "Import Config")}
            </button>
            <button
              type="button"
              className={`btn btn-xs ${sshFormOpen ? "btn-ghost" : "btn-primary"}`}
              onClick={() => {
                setSshDraft({ id: "", label: "", target: "", port: "22", default_cwd: "", identity_file: "", proxy_jump: "" });
                setSshFormOpen((v) => !v);
                setSshMsg({ ok: false, text: "" });
              }}
            >
              {sshFormOpen ? (
                tr("收起", "Close")
              ) : (
                <>
                  <Icon name="plus" size={12} />
                  <span>{tr("添加主机", "Add Host")}</span>
                </>
              )}
            </button>
          </div>
        </div>

        {sshAliasesOpen && sshAliases.length > 0 && (
          <div className="ssh-alias-box">
            <div className="muted-sm" style={{ marginBottom: 5 }}>
              {tr("点选 ~/.ssh/config 别名自动填入：", "Click an alias from ~/.ssh/config:")}
            </div>
            <div className="ssh-alias-chips">
              {sshAliases.map((a) => (
                <button
                  key={a.alias}
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => {
                    setSshDraft({
                      id: "",
                      label: a.alias,
                      target: a.alias,
                      port: String(a.port || 22),
                      default_cwd: "",
                      identity_file: "",
                      proxy_jump: "",
                    });
                    setSshFormOpen(true);
                  }}
                >
                  <Icon name="remote-host" size={11} /> {a.alias}
                  {a.hostname ? <span className="muted-sm"> ({a.hostname})</span> : null}
                </button>
              ))}
            </div>
          </div>
        )}

        {sshFormOpen && (
          <form className="oc-wizard-form" onSubmit={handleSaveSshHost}>
            <div className="eng-form-grid">
              <div className="eng-field">
                <label className="field-label">{tr("显示名称", "Label")}</label>
                <input
                  type="text"
                  value={sshDraft.label}
                  onChange={(e) => setSshDraft((d) => ({ ...d, label: e.target.value }))}
                  placeholder={tr("如：实验室 4090", "e.g. Lab GPU")}
                />
              </div>
              <div className="eng-field">
                <label className="field-label">{tr("SSH 目标 *", "SSH Target *")}</label>
                <input
                  type="text"
                  required
                  value={sshDraft.target}
                  onChange={(e) => setSshDraft((d) => ({ ...d, target: e.target.value }))}
                  placeholder="user@192.168.1.50"
                  className="mono"
                />
              </div>
              <div className="eng-field">
                <label className="field-label">{tr("默认远程目录", "Default Remote Path")}</label>
                <input
                  type="text"
                  value={sshDraft.default_cwd}
                  onChange={(e) => setSshDraft((d) => ({ ...d, default_cwd: e.target.value }))}
                  placeholder="/home/user/workspace"
                  className="mono"
                />
              </div>
              <div className="eng-field">
                <label className="field-label">{tr("端口", "Port")}</label>
                <input
                  type="text"
                  value={sshDraft.port}
                  onChange={(e) => setSshDraft((d) => ({ ...d, port: e.target.value }))}
                  placeholder="22"
                  className="mono"
                />
              </div>
              <div className="eng-field">
                <label className="field-label">{tr("私钥路径（可选）", "Identity File")}</label>
                <input
                  type="text"
                  value={sshDraft.identity_file}
                  onChange={(e) => setSshDraft((d) => ({ ...d, identity_file: e.target.value }))}
                  placeholder="~/.ssh/id_ed25519"
                  className="mono"
                />
              </div>
              <div className="eng-field">
                <label className="field-label">{tr("跳板机 ProxyJump", "ProxyJump")}</label>
                <input
                  type="text"
                  value={sshDraft.proxy_jump}
                  onChange={(e) => setSshDraft((d) => ({ ...d, proxy_jump: e.target.value }))}
                  placeholder="bastion@jump-host"
                  className="mono"
                />
              </div>
            </div>
            <div className="oc-wizard-form-foot" style={{ justifyContent: "flex-end" }}>
              <button type="button" className="btn btn-xs btn-ghost" onClick={() => setSshFormOpen(false)}>
                {tr("取消", "Cancel")}
              </button>
              <button type="submit" className="btn btn-xs btn-primary" disabled={sshBusy}>
                {sshBusy ? tr("保存中…", "Saving…") : tr("保存远程主机", "Save Host")}
              </button>
            </div>
          </form>
        )}

        {Array.isArray(sshHosts) && sshHosts.length > 0 ? (
          <div className="oc-provider-list">
            {sshHosts.map((h) => {
              const probe = sshProbes[h.id];
              const testing = testingHostId === h.id;
              return (
                <div key={h.id} className="oc-provider-row">
                  <div className="oc-provider-main">
                    <span className="oc-prov-mark is-custom" aria-hidden="true">
                      <Icon name="remote-host" size={13} />
                    </span>
                    <div className="oc-provider-info">
                      <div className="oc-provider-title-line">
                        <strong className="oc-provider-name">{h.label || h.id}</strong>
                        <code className="oc-provider-id">
                          {h.target}
                          {h.port && Number(h.port) !== 22 ? `:${h.port}` : ""}
                        </code>
                      </div>
                      {h.default_cwd && <div className="oc-provider-url mono">{h.default_cwd}</div>}
                      {probe && (
                        <div className={`eng-inline-feedback ${probe.ok ? "is-ok" : "is-err"}`} style={{ marginTop: 4 }}>
                          <Icon name={probe.ok ? "check" : "alert"} size={11} />
                          <span>
                            {probe.ok
                              ? `${probe.os_name || "Remote"} · ${probe.home_dir || "~"} · ${
                                  Object.entries(probe.engines || {})
                                    .filter(([, p]) => Boolean(p))
                                    .map(([k]) => engineDisplayName(k, snapshot))
                                    .join(" / ") || tr("未检测到引擎 CLI", "No CLI found")
                                }`
                              : probe.error || tr("连接失败", "Connection failed")}
                          </span>
                        </div>
                      )}
                    </div>
                  </div>
                  <div className="oc-provider-controls">
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      disabled={testing || sshBusy}
                      onClick={() => handleTestSshHost(h)}
                    >
                      {testing ? tr("测试中…", "Testing…") : tr("测试", "Test")}
                    </button>
                    <button
                      type="button"
                      className="eng-micro-btn"
                      title={tr("编辑", "Edit")}
                      disabled={sshBusy}
                      onClick={() => {
                        setSshDraft({
                          id: h.id,
                          label: h.label || "",
                          target: h.target || "",
                          port: String(h.port || 22),
                          default_cwd: h.default_cwd || "",
                          identity_file: h.identity_file || "",
                          proxy_jump: h.proxy_jump || "",
                        });
                        setSshFormOpen(true);
                      }}
                    >
                      <Icon name="edit" size={12} />
                    </button>
                    <button
                      type="button"
                      className="eng-micro-btn is-danger"
                      title={tr("删除", "Delete")}
                      disabled={sshBusy}
                      onClick={() => handleDeleteSshHost(h)}
                    >
                      <Icon name="trash" size={12} />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="oc-empty-hint">
            {tr("暂未配置远程 SSH 主机。添加后可在新建对话中选择远程环境。", "No remote SSH hosts configured yet.")}
          </div>
        )}

        {sshMsg.text && (
          <div className={`eng-inline-feedback ${sshMsg.ok ? "is-ok" : "is-err"}`}>
            <Icon name={sshMsg.ok ? "check" : "alert"} size={12} />
            <span>{sshMsg.text}</span>
          </div>
        )}
      </section>
    </div>
  );
}
