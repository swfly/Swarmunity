import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Icon, stripUiEmoji } from "./components/Icons";
import {
  api,
  apiConditional,
  appUrl,
  clearCachedSnapshot,
  engineDisplayName,
  getBrandAssets,
  getBrowserNotificationPermission,
  getHandoffSuggestion,
  getSnapshotEngines,
  loadCachedBrand,
  loadCachedSnapshot,
  notifyDesktop,
  playBellChime,
  requestBrowserNotificationPermission,
  saveCachedBrand,
  saveCachedSnapshot,
  setActiveBrandConfig,
  uploadChatFile,
  uploadSessionFile,
} from "./api";
import { DesktopApp } from "./components/DesktopApp";
import { MobileApp } from "./components/MobileApp";
import { AssistantGuestModal, CollabModal, HandoffModal, ManualTaskModal, NewSessionModal, SettingsModal } from "./components/Modals";
import { RoutinesModal } from "./components/RoutinesModal";
import { ResultViewerModal } from "./components/ResultViewerModal";
import { UsageModal } from "./components/UsageModal";
import { CUSTOM_UI_SDK, CustomUiErrorBanner, CustomUiErrorBoundary, useCustomUi } from "./customUi";
import { E2EE_GITHUB_PAGES_URL, createAppEventSource, isTrustedE2eeShell } from "./e2ee";
import { applyRemoteLangMode, getBrowserLang, setLangSyncHandler, useI18n } from "./i18n";
import {
  PluginErrorBoundary,
  PluginOnlyView,
  readPluginOnlyParams,
  resolvePluginToolbarItems,
  usePlugins,
} from "./plugins";
import { useIsMobile } from "./hooks/useMediaQuery";

function isStaleChunkError(err) {
  const msg = String(err?.message || err || "");
  return (
    /Failed to fetch dynamically imported module/i.test(msg) ||
    /Importing a module script failed/i.test(msg) ||
    /error loading dynamically imported module/i.test(msg) ||
    /Loading chunk [\w-]+ failed/i.test(msg) ||
    /ChunkLoadError/i.test(msg)
  );
}

function tryOneShotChunkReload() {
  try {
    const key = "zl_chunk_reload_at";
    const last = Number(sessionStorage.getItem(key) || 0);
    const now = Date.now();
    if (now - last > 15000) {
      sessionStorage.setItem(key, String(now));
      window.location.reload();
      return true;
    }
  } catch (_) {}
  return false;
}

function lazyWithReload(factory) {
  return React.lazy(() =>
    factory().catch((err) => {
      if (isStaleChunkError(err) && tryOneShotChunkReload()) {
        return new Promise(() => {});
      }
      throw err;
    })
  );
}

if (typeof window !== "undefined") {
  window.addEventListener("vite:preloadError", (event) => {
    event?.preventDefault?.();
    tryOneShotChunkReload();
  });
}

const CollabRoomView = lazyWithReload(() => import("./components/CollabRoomView"));
const A2AMailModal = lazyWithReload(() => import("./components/A2AMailModal").then((m) => ({ default: m.A2AMailModal })));
const PersonaModal = lazyWithReload(() => import("./components/PersonaModal").then((m) => ({ default: m.PersonaModal })));
const StyleMirrorModal = lazyWithReload(() =>
  import("./components/StyleMirrorModal").then((m) => ({ default: m.StyleMirrorModal }))
);
const VoiceCallOverlay = lazyWithReload(() =>
  import("./components/VoiceCallOverlay").then((m) => ({ default: m.VoiceCallOverlay }))
);

function mergeSnapshotDelta(prevSnap, delta) {
  if (!prevSnap || !delta || typeof delta !== "object") return null;
  const next = {
    ...prevSnap,
    ...(delta.patch && typeof delta.patch === "object" ? delta.patch : {}),
    generated_at: delta.generated_at || prevSnap.generated_at,
  };
  const prevItems = Array.isArray(prevSnap.items) ? prevSnap.items : [];
  const hasItemChanges =
    Array.isArray(delta.upsert) || Array.isArray(delta.removed) || Array.isArray(delta.order);
  if (!hasItemChanges) {
    return next;
  }
  const byId = new Map();
  const prevOrder = [];
  for (const it of prevItems) {
    if (it?.work_id) {
      byId.set(it.work_id, it);
      prevOrder.push(it.work_id);
    }
  }
  const removedSet = new Set(Array.isArray(delta.removed) ? delta.removed : []);
  for (const rid of removedSet) byId.delete(rid);
  const newIds = [];
  if (Array.isArray(delta.upsert)) {
    for (const it of delta.upsert) {
      if (!it?.work_id) continue;
      if (!byId.has(it.work_id)) newIds.push(it.work_id);
      byId.set(it.work_id, it);
    }
  }
  let nextItems = [];
  if (Array.isArray(delta.order)) {
    const seen = new Set();
    for (const wid of delta.order) {
      const it = byId.get(wid);
      if (it && !seen.has(wid)) {
        seen.add(wid);
        nextItems.push(it);
      }
    }
    for (const [wid, it] of byId.entries()) {
      if (!seen.has(wid)) nextItems.push(it);
    }
  } else {
    const seen = new Set();
    for (const wid of prevOrder) {
      if (removedSet.has(wid)) continue;
      const it = byId.get(wid);
      if (it) {
        seen.add(wid);
        nextItems.push(it);
      }
    }
    for (const wid of newIds) {
      if (seen.has(wid)) continue;
      const it = byId.get(wid);
      if (it) nextItems.push(it);
    }
  }
  next.items = nextItems;
  return next;
}

export default function App() {
  const { lang, setLang, tr } = useI18n();
  const isMobile = useIsMobile(768);
  const pluginOnly = useMemo(() => readPluginOnlyParams(), []);
  const { mod: customUiMod, loadError: customUiLoadErr, safeMode: customUiSafeMode } = useCustomUi({
    disabled: pluginOnly.active,
  });
  const {
    safeMode: pluginsSafeMode,
    plugins: installedPlugins,
    pluginsDir,
    loadedPlugins,
    loadedMap: loadedPluginMap,
    runtimeErrors: pluginRuntimeErrors,
    loading: pluginsLoading,
    ready: pluginsReady,
    refreshPlugins,
    reportPluginError,
  } = usePlugins({
    onlyPluginId: pluginOnly.active ? pluginOnly.pluginId : "",
    enabled: !pluginOnly.active || Boolean(pluginOnly.pluginId),
  });
  const [customUiRenderErr, setCustomUiRenderErr] = useState("");
  const [customUiErrDismissed, setCustomUiErrDismissed] = useState(false);
  const [snapshot, setSnapshot] = useState(() => loadCachedSnapshot());
  const [connected, setConnected] = useState(false);
  const [remoteMode, setRemoteMode] = useState(false);
  const [e2eeBlocked, setE2eeBlocked] = useState(null);
  const e2eeBlockedRef = useRef(false);
  const [healthInfo, setHealthInfo] = useState(null);
  const [otaStatus, setOtaStatus] = useState(null);
  const [relayNotice, setRelayNotice] = useState(null);
  const [otaDelegating, setOtaDelegating] = useState(false);
  const [dismissedNoticeKey, setDismissedNoticeKey] = useState(() => {
    try {
      return localStorage.getItem("zl_dismissed_relay_notice_v1") || "";
    } catch (_) {
      return "";
    }
  });
  const [syncText, setSyncText] = useState(() =>
    snapshot ? tr("同步最新状态…", "Syncing latest…") : tr("连接中…", "Connecting…")
  );

  const [theme, setTheme] = useState(() => {
    if (pluginOnly.forcedTheme) return pluginOnly.forcedTheme;
    try {
      const saved = localStorage.getItem("zl_theme");
      if (saved === "light" || saved === "dark") return saved;
    } catch (_) {}
    return "dark";
  });

  useEffect(() => {
    if (!pluginOnly.forcedTheme) return;
    document.documentElement.setAttribute("data-theme", pluginOnly.forcedTheme);
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.setAttribute("content", pluginOnly.forcedTheme === "light" ? "#f5f2eb" : "#0b0e13");
    }
  }, [pluginOnly.forcedTheme]);
  const [undercover, setUndercover] = useState(() => {
    try {
      return localStorage.getItem("zl_undercover") === "1";
    } catch {
      return false;
    }
  });
  const [soundEnabled, setSoundEnabled] = useState(true);
  const [agenticModel, setAgenticModel] = useState("");
  const [defaultModes, setDefaultModes] = useState({});
  const [engineSettings, setEngineSettings] = useState(null);
  const [engineDiagnostics, setEngineDiagnostics] = useState(null);
  const [engineSettingsLoading, setEngineSettingsLoading] = useState(false);
  const [sshHosts, setSshHosts] = useState([]);
  const [reloadingUi, setReloadingUi] = useState(false);

  const [selectedWorkId, setSelectedWorkId] = useState(null);
  const [sessionDetail, setSessionDetail] = useState(null);
  const [loadingOlderMessages, setLoadingOlderMessages] = useState(false);
  const [rollbackTarget, setRollbackTarget] = useState(null);
  const [rollbackInPlace, setRollbackInPlace] = useState(true);
  const [rollbackBusy, setRollbackBusy] = useState(false);
  const [rollbackPrefill, setRollbackPrefill] = useState(null);

  const [chatOpen, setChatOpen] = useState(false);
  const [chatEpoch, setChatEpoch] = useState(0);
  const [voiceCallOpen, setVoiceCallOpen] = useState(false);
  const [chatMessages, setChatMessages] = useState([]);
  const [chatBusy, setChatBusy] = useState(false);
  const [chatQueue, setChatQueue] = useState([]);
  const [chatUsage, setChatUsage] = useState({ used: 0, size: 0, slimPending: false });
  const [chatStreaming, setChatStreaming] = useState(null);
  const [chatStatusDetail, setChatStatusDetail] = useState("");
  const [chatPendingQuestion, setChatPendingQuestion] = useState(undefined);
  const prevChatBusyRef = useRef(false);
  const mountedRef = useRef(true);
  useEffect(() => {
    const syncToServer = ({ mode, browser_lang }) => {
      api("/api/language", {
        method: "PATCH",
        body: JSON.stringify({ mode, browser_lang }),
      }).catch(() => {});
    };
    setLangSyncHandler(syncToServer);

    let cancelled = false;
    api("/api/language")
      .then((res) => {
        if (cancelled || !res || typeof res !== "object") return;
        const serverMode = String(res.mode || "auto");
        const browserLang = getBrowserLang();
        if (serverMode === "zh" || serverMode === "en") {
          applyRemoteLangMode(serverMode);
        } else {
          // Server is in "auto" mode: sync browser locale so backend prompts match user's system/browser language
          applyRemoteLangMode("auto");
          if (res.browser_lang !== browserLang) {
            syncToServer({ mode: "auto", browser_lang: browserLang });
          }
        }
      })
      .catch(() => {});

    return () => {
      cancelled = true;
      setLangSyncHandler(null);
    };
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const [newModal, setNewModal] = useState({ open: false, tab: "fresh", prefill: null });
  const [manualOpen, setManualOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [styleOpen, setStyleOpen] = useState(false);
  const [a2aOpen, setA2AOpen] = useState(false);
  const [a2aInitialThreadId, setA2AInitialThreadId] = useState("");
  const [a2aState, setA2AState] = useState(null);
  const [bootReady, setBootReady] = useState(false);
  const [browserNotifPerm, setBrowserNotifPerm] = useState(() => getBrowserNotificationPermission());
  const [browserNotifEnabled, setBrowserNotifEnabled] = useState(() => {
    try {
      return localStorage.getItem("zl_browser_notif") !== "0";
    } catch (_) {
      return true;
    }
  });
  const [forkingWorkId, setForkingWorkId] = useState(null);
  const [handoffModalState, setHandoffModalState] = useState(null);
  const [handoffJobs, setHandoffJobs] = useState({});
  const handoffTimersRef = useRef({});
  const [collabMap, setCollabMap] = useState({});
  const [joinedCollabRooms, setJoinedCollabRooms] = useState([]);
  const [chatgroupRooms, setChatgroupRooms] = useState([]);
  const [chatgroupLocalOnly, setChatgroupLocalOnly] = useState(false);
  const [activeExternalCollab, setActiveExternalCollab] = useState(null);
  const [collabModalItem, setCollabModalItem] = useState(null);
  const [assistantGuestOpen, setAssistantGuestOpen] = useState(false);
  const [jumpAssistantSeq, setJumpAssistantSeq] = useState(0);
  const [personaOpen, setPersonaOpen] = useState(false);
  const [personaData, setPersonaData] = useState(null);
  const [usageOpen, setUsageOpen] = useState(false);
  const [usageData, setUsageData] = useState(null);
  const [usageLoading, setUsageLoading] = useState(false);
  const [drainState, setDrainState] = useState(null);
  const [watchers, setWatchers] = useState([]);
  const [routinesState, setRoutinesState] = useState({ paused_all: false, active_count: 0, routines: [], history: [] });
  const [routinesOpen, setRoutinesOpen] = useState(false);
  const lastRoutineHistIdRef = useRef("");
  const [brandConfig, setBrandConfig] = useState(() => {
    const cached = loadCachedBrand();
    if (cached) setActiveBrandConfig(cached);
    return cached;
  });
  const [assistantEngineCfg, setAssistantEngineCfg] = useState({
    engine: "auto",
    effective_engine: "agy",
    codex_model: "",
    codex_effort: "",
    opencode_model: "",
    available_engines: { agy: true, codex: true, opencode: false },
  });
  const [opencodeModels, setOpencodeModels] = useState([]);
  const [opencodeModelsLoading, setOpencodeModelsLoading] = useState(false);
  const opencodeModelsProbedRef = useRef(false);
  const prevDrainActiveRef = useRef(false);
  const [resultViewer, setResultViewer] = useState({ open: false, path: "", comparePath: "", extraPaths: [] });
  const [styleData, setStyleData] = useState(null);
  const [predictionsState, setPredictionsState] = useState({ predictions: {}, predicting_ids: [], learning: false, profile_version: 0 });
  const [toasts, setToasts] = useState([]);

  const seenAlertIdsRef = useRef(
    new Set((snapshot?.recent_alerts || []).map((a) => a?.id).filter(Boolean))
  );
  const lastSnapCacheTsRef = useRef(0);
  const soundEnabledRef = useRef(true);
  const browserNotifEnabledRef = useRef(browserNotifEnabled);
  const undercoverRef = useRef(undercover);
  const selectedWorkIdRef = useRef(null);
  const fetchingWorkRef = useRef(null);
  const pendingRefetchWorkRef = useRef(null);
  const loadedLimitRef = useRef({ workId: null, limit: 16 });
  const lastFetchedCountRef = useRef(-1);
  const lastSnapCountRef = useRef(-1);
  const hadStreamingRef = useRef(false);
  const latestSnapRef = useRef(snapshot);
  const sseClientIdRef = useRef(`c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`);
  const lastWatchedSentRef = useRef("");
  const sessionCacheRef = useRef(new Map());
  const prefetchInFlightRef = useRef(new Map());
  const inFlightSendRef = useRef(new Map());
  const chatSendingRef = useRef(false);
  const a2aEtagRef = useRef("");
  const a2aSummaryEtagRef = useRef("");
  const predEtagRef = useRef("");
  const chatStreamEtagRef = useRef("");
  const chatFullEtagRef = useRef("");
  const lastChatMsgCountRef = useRef(-1);
  const lastChatMsgIdRef = useRef("");
  const lastStreamResyncRef = useRef(0);
  const lastWatchersSigRef = useRef("");
  const lastA2ASigRef = useRef("");
  const seenA2AInIdsRef = useRef(null);
  const lastPredSigRef = useRef("");
  const lastChatMsgsSigRef = useRef("");
  const lastChatStreamSigRef = useRef("");

  useEffect(() => {
    soundEnabledRef.current = soundEnabled;
  }, [soundEnabled]);
  useEffect(() => {
    browserNotifEnabledRef.current = browserNotifEnabled;
  }, [browserNotifEnabled]);
  const a2aUnreadCount = Number(a2aState?.unread_count || 0);

  useEffect(() => {
    undercoverRef.current = undercover;
    setActiveBrandConfig(brandConfig);
    const brand = getBrandAssets(undercover, brandConfig);
    document.title = a2aUnreadCount > 0 ? `(${a2aUnreadCount}封新信) ${brand.docTitle}` : brand.docTitle;
    document.documentElement.setAttribute("data-undercover", undercover ? "1" : "0");
    try {
      const isSvgAvatar = /\.svg(?:$|[?#])/i.test(brand.avatar);
      document.querySelectorAll("link[rel='icon']").forEach((el) => {
        el.setAttribute("href", brand.avatar);
        if (isSvgAvatar) {
          el.setAttribute("type", "image/svg+xml");
          el.setAttribute("sizes", "any");
        } else {
          el.removeAttribute("type");
          el.removeAttribute("sizes");
        }
      });
      if (!isSvgAvatar) {
        document.querySelectorAll("link[rel='apple-touch-icon']").forEach((el) => {
          el.setAttribute("href", brand.avatar);
        });
      }
    } catch (_) {}
    try {
      if (a2aUnreadCount > 0 && typeof navigator.setAppBadge === "function") {
        navigator.setAppBadge(a2aUnreadCount).catch(() => {});
      } else if (a2aUnreadCount === 0 && typeof navigator.clearAppBadge === "function") {
        navigator.clearAppBadge().catch(() => {});
      }
    } catch (_) {}
  }, [undercover, brandConfig, a2aUnreadCount]);

  const handleToggleUndercover = useCallback(() => {
    setUndercover((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("zl_undercover", next ? "1" : "0");
      } catch (_) {}
      return next;
    });
  }, []);
  useEffect(() => {
    selectedWorkIdRef.current = selectedWorkId;
  }, [selectedWorkId]);

  // Tell 3721 SSE which session drawer is currently open so ONLY that 1 session streams live tokens over SSE
  useEffect(() => {
    const wid = selectedWorkId ? String(selectedWorkId) : "";
    const cid = sseClientIdRef.current;
    const sendWatch = (targetWid) => {
      lastWatchedSentRef.current = targetWid;
      api("/api/events/watch", {
        method: "POST",
        body: JSON.stringify({ work_id: targetWid, client_id: cid }),
      }).catch(() => {});
    };
    if (wid !== lastWatchedSentRef.current) {
      sendWatch(wid);
    }
    if (!wid) return;
    const hb = setInterval(() => {
      if (!document.hidden && selectedWorkIdRef.current === wid) {
        sendWatch(wid);
      }
    }, 120000);
    return () => clearInterval(hb);
  }, [selectedWorkId]);

  const toast = useCallback((msg, kind = "", opts = null) => {
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const onClick = typeof opts?.onClick === "function" ? opts.onClick : null;
    const duration = Number(opts?.duration || (onClick ? 6000 : 3500));
    setToasts((prev) => [...prev.slice(-3), { id, msg, kind, onClick }]);
    setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), duration);
  }, []);

  const openA2AThread = useCallback((threadId = "") => {
    setA2AInitialThreadId(String(threadId || ""));
    setA2AOpen(true);
  }, []);

  const triggerE2eeBlocked = useCallback((detailText = "") => {
    if (isTrustedE2eeShell()) return;
    if (e2eeBlockedRef.current) return;
    e2eeBlockedRef.current = true;
    clearCachedSnapshot();
    setSnapshot(null);
    setConnected(false);
    setE2eeBlocked({
      detail:
        String(detailText || "").trim() ||
        tr("本机已开启强制全加密模式，请通过 GitHub 公开可信前端加密访问", "Strict E2EE is enabled on this host"),
      handoffUrl: "",
      nodeId: "",
      relayUrl: "",
      loading: true,
      error: "",
    });
    fetch(appUrl("/api/e2ee/handoff"), {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    })
      .then(async (res) => {
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data?.url) {
          throw new Error(data?.detail || `HTTP ${res.status}`);
        }
        setE2eeBlocked((prev) =>
          prev
            ? {
                ...prev,
                handoffUrl: String(data.url),
                nodeId: String(data.node_id || ""),
                relayUrl: String(data.relay_url || ""),
                loading: false,
                error: "",
              }
            : prev
        );
      })
      .catch((err) => {
        setE2eeBlocked((prev) =>
          prev
            ? {
                ...prev,
                handoffUrl: "",
                loading: false,
                error: String(err?.message || ""),
              }
            : prev
        );
      });
  }, [tr]);

  useEffect(() => {
    if (isTrustedE2eeShell()) return;
    const onE2eeReq = (ev) => {
      triggerE2eeBlocked(ev?.detail?.detail || "");
    };
    window.addEventListener("swarmunity:e2ee-required", onE2eeReq);
    return () => window.removeEventListener("swarmunity:e2ee-required", onE2eeReq);
  }, [triggerE2eeBlocked]);

  const handleToggleBrowserNotif = useCallback(async () => {
    const cur = getBrowserNotificationPermission();
    setBrowserNotifPerm(cur);
    if (cur === "unsupported") {
      toast("当前浏览器不支持系统通知", "warn");
      return;
    }
    if (cur === "denied") {
      toast("浏览器通知已被系统拦截，请在地址栏左侧站点权限中允许通知", "warn");
      return;
    }
    if (cur === "granted") {
      const next = !browserNotifEnabledRef.current;
      browserNotifEnabledRef.current = next;
      setBrowserNotifEnabled(next);
      try {
        localStorage.setItem("zl_browser_notif", next ? "1" : "0");
      } catch (_) {}
      if (next) {
        const brand = getBrandAssets(undercoverRef.current);
        notifyDesktop(true, `${brand.name} 浏览器通知已开启`, "收到新站内信或任务提醒时会自动联动弹窗提示", {
          icon: brand.avatar,
          tag: "swarmunity-test-notif",
        });
 toast("已开启浏览器通知");
      } else {
 toast("已关闭浏览器通知（本机随时可再开启）");
      }
      return;
    }
    const perm = await requestBrowserNotificationPermission();
    setBrowserNotifPerm(perm);
    if (perm === "granted") {
      browserNotifEnabledRef.current = true;
      setBrowserNotifEnabled(true);
      try {
        localStorage.setItem("zl_browser_notif", "1");
      } catch (_) {}
      const brand = getBrandAssets(undercoverRef.current);
      notifyDesktop(true, `${brand.name} 浏览器通知已开启`, "后续有新站内信或任务待处理时会实时提醒你", {
        icon: brand.avatar,
        tag: "swarmunity-test-notif",
      });
 toast("已开启浏览器系统通知");
    } else if (perm === "denied") {
      toast("你拒绝了浏览器通知权限，后续可在浏览器站点设置中重新开启", "warn");
    }
  }, [toast]);

  const saveSessionCache = useCallback((workId, detail, etag, limit) => {
    if (!workId || !detail) return;
    const cache = sessionCacheRef.current;
    cache.delete(workId);
    cache.set(workId, {
      detail,
      etag: etag || "",
      limit: Number(limit || 0),
      ts: Date.now(),
    });
    while (cache.size > 24) {
      const oldestKey = cache.keys().next().value;
      if (oldestKey === undefined) break;
      cache.delete(oldestKey);
    }
  }, []);

  const applyDetailToOpenDrawer = useCallback((workId, detail, reqLimit) => {
    if (selectedWorkIdRef.current !== workId || !detail) return;
    loadedLimitRef.current = {
      workId,
      limit: !detail.has_more ? 0 : reqLimit,
    };
    lastFetchedCountRef.current = Number(detail.total_messages ?? (detail.messages || []).length);
    const snapItem = (latestSnapRef.current?.items || []).find((i) => i.work_id === workId);
    if (snapItem && typeof snapItem.message_count === "number") {
      lastSnapCountRef.current = snapItem.message_count;
    }
    // Preserve an in-flight optimistic user message if a stale pre-send fetch just resolved
    let nextDetail = detail;
    const inflight = inFlightSendRef.current.get(workId);
    if (inflight?.optMsg && Array.isArray(detail.messages)) {
      const msgs = detail.messages;
      const nonStream = msgs.filter((m) => !m.streaming);
      const streamTail = msgs.filter((m) => m.streaming);
      const serverTotal = Number(detail.total_messages ?? nonStream.length);
      const alreadyHasOpt = msgs.some((m) => m.id === inflight.optId);
      const serverCaughtUp =
        serverTotal > inflight.baseTotal &&
        nonStream.slice(-3).some((m) => m.role === "user");
      if (serverCaughtUp) {
        inFlightSendRef.current.delete(workId);
      } else if (!alreadyHasOpt) {
        nextDetail = { ...detail, messages: [...nonStream, inflight.optMsg, ...streamTail] };
      }
    }
    hadStreamingRef.current = Boolean((nextDetail.messages || []).some((m) => m.streaming));
    setSessionDetail(nextDetail);
  }, []);

  const fetchSessionMessages = useCallback(async (workId, opts = {}) => {
    if (!workId) return;
    const isLoadingOlder = Boolean(opts?.isLoadingOlder || opts?.loadAll);
    const reqLimit =
      typeof opts?.limit === "number"
        ? opts.limit
        : opts?.loadAll
        ? 0
        : loadedLimitRef.current.workId === workId
        ? loadedLimitRef.current.limit
        : 16;

    // Reuse an already in-flight hover/touchstart prefetch instead of firing a duplicate request!
    if (!isLoadingOlder && reqLimit === 16) {
      const inflight = prefetchInFlightRef.current.get(workId);
      if (inflight) {
        try {
          const prefetched = await inflight;
          if (prefetched && selectedWorkIdRef.current === workId) {
            applyDetailToOpenDrawer(workId, prefetched, 16);
            return;
          }
        } catch (_) {}
      }
    }

    if (fetchingWorkRef.current === workId && !isLoadingOlder) {
      pendingRefetchWorkRef.current = workId;
      return;
    }
    fetchingWorkRef.current = workId;
    if (isLoadingOlder) setLoadingOlderMessages(true);
    try {
      const qs = reqLimit > 0 ? `?limit=${reqLimit}` : "";
      const cached = sessionCacheRef.current.get(workId);
      const etagBox = { current: cached && cached.limit === reqLimit ? cached.etag : "" };
      const { notModified, data: detail } = await apiConditional(
        `/api/managed/${encodeURIComponent(workId)}/messages${qs}`,
        etagBox
      );
      if (notModified && cached?.detail) {
        saveSessionCache(workId, cached.detail, etagBox.current || cached.etag, cached.limit);
        applyDetailToOpenDrawer(workId, cached.detail, reqLimit);
        return;
      }
      if (!detail) return;
      saveSessionCache(workId, detail, etagBox.current, !detail.has_more ? 0 : reqLimit);
      applyDetailToOpenDrawer(workId, detail, reqLimit);
    } catch (err) {
      if (selectedWorkIdRef.current === workId) {
        toast(`加载消息失败: ${err.message}`, "warn");
      }
    } finally {
      if (isLoadingOlder) setLoadingOlderMessages(false);
      if (fetchingWorkRef.current === workId) fetchingWorkRef.current = null;
      if (pendingRefetchWorkRef.current === workId && selectedWorkIdRef.current === workId) {
        pendingRefetchWorkRef.current = null;
        setTimeout(() => {
          if (selectedWorkIdRef.current === workId) fetchSessionMessages(workId);
        }, 60);
      }
    }
  }, [applyDetailToOpenDrawer, saveSessionCache, toast]);

  const handlePrefetchWork = useCallback(
    (workId) => {
      if (!workId || selectedWorkIdRef.current === workId) return;
      if (prefetchInFlightRef.current.has(workId)) return;
      const cached = sessionCacheRef.current.get(workId);
      const snapItem = (latestSnapRef.current?.items || []).find((i) => i.work_id === workId);
      if (
        cached?.detail &&
        Date.now() - cached.ts < 15000 &&
        snapItem?.state !== "running" &&
        Number(cached.detail.total_messages ?? -1) === Number(snapItem?.message_count ?? -2)
      ) {
        return;
      }
      const etagBox = { current: cached && cached.limit === 16 ? cached.etag : "" };
      const p = apiConditional(`/api/managed/${encodeURIComponent(workId)}/messages?limit=16`, etagBox)
        .then(({ notModified, data }) => {
          const finalDetail = notModified ? cached?.detail || null : data || null;
          if (finalDetail) {
            const effLim = !finalDetail.has_more ? 0 : 16;
            saveSessionCache(workId, finalDetail, etagBox.current || cached?.etag || "", effLim);
            if (selectedWorkIdRef.current === workId) {
              applyDetailToOpenDrawer(workId, finalDetail, 16);
            }
          }
          return finalDetail;
        })
        .catch(() => null)
        .finally(() => {
          prefetchInFlightRef.current.delete(workId);
        });
      prefetchInFlightRef.current.set(workId, p);
    },
    [applyDetailToOpenDrawer, saveSessionCache]
  );

  const handleLoadOlderMessages = useCallback((requestedLimit) => {
    const wid = selectedWorkIdRef.current;
    if (!wid) return;
    const cur = loadedLimitRef.current.workId === wid ? loadedLimitRef.current.limit : 16;
    if (cur === 0) return;
    const nextLimit = Math.max(cur + 12, Number(requestedLimit || 0));
    fetchSessionMessages(wid, { limit: nextLimit, isLoadingOlder: true });
  }, [fetchSessionMessages]);

  const applySnapshot = useCallback(
    (snap, isInitial = false) => {
      if (!snap) return;
      latestSnapRef.current = snap;
      setSnapshot(snap);
      const nowMs = Date.now();
      if (isInitial || nowMs - lastSnapCacheTsRef.current >= 4000) {
        lastSnapCacheTsRef.current = nowMs;
        saveCachedSnapshot(snap);
      }

      const parts = [];
      if (snap.acp_alive) parts.push(`agy(${snap.acp_pid})`);
      if (snap.codex_alive) parts.push(`Codex(${snap.codex_pid})`);
      if (snap.opencode_alive) parts.push(`OpenCode(${snap.opencode_pid})`);
      if (snap.kiro_alive) parts.push(`Kiro(${snap.kiro_pid})`);
      setSyncText(
        parts.length
          ? `Swarm [${parts.join(" + ")}] · ${new Date(snap.generated_at).toLocaleTimeString()}`
          : "托管 agy / Codex 多 Agent 指挥台"
      );

      for (const al of snap.recent_alerts || []) {
        if (!seenAlertIdsRef.current.has(al.id)) {
          seenAlertIdsRef.current.add(al.id);
          if (!isInitial && Date.now() - Date.parse(al.at) < 15000) {
            playBellChime(soundEnabledRef.current);
 toast(`「${al.title}」${al.reason}`, "warn");
            notifyDesktop(
              browserNotifEnabledRef.current,
              `${getBrandAssets(undercoverRef.current).name}提醒：${al.title}`,
              al.reason,
              { icon: getBrandAssets(undercoverRef.current).avatar, tag: `alert-${al.id}` }
            );
          }
        }
      }

      // Live-sync open session streaming bubble or refetch when message count changes!
      const curWid = selectedWorkIdRef.current;
      if (curWid) {
        const item = (snap.items || []).find((i) => i.work_id === curWid);
        if (item) {
          const streamMsg = item.worker?.streaming_message;
          if (streamMsg) {
            hadStreamingRef.current = true;
            let needProgressResync = false;
            setSessionDetail((prev) => {
              if (!prev) return prev;
              const prevList = prev.messages || [];
              const prevStream = prevList.find((m) => m.streaming && m.id === streamMsg.id);
              let mergedStream = streamMsg;

              // Preserve progress_logs already split by 3721 if 3722 SSE hasn't restarted yet
              const incomingHasProg = Array.isArray(streamMsg.progress_logs) && streamMsg.progress_logs.length > 0;
              if (!incomingHasProg) {
                const prevProg = Array.isArray(prevStream?.progress_logs) ? prevStream.progress_logs : [];
                if (prevProg.length > 0) {
                  let rem = String(streamMsg.text || "");
                  const kept = [];
                  for (const seg of prevProg) {
                    const s = String(seg || "").trim();
                    if (s && rem.trimStart().startsWith(s)) {
                      rem = rem.trimStart().slice(s.length).trimStart();
                      kept.push(s);
                    } else {
                      break;
                    }
                  }
                  if (kept.length > 0) {
                    mergedStream = { ...streamMsg, progress_logs: kept, text: rem };
                  }
                }
                const prevTools = prevStream?.tools?.length || 0;
                const nextTools = streamMsg.tools?.length || 0;
                if (nextTools > prevTools && Date.now() - lastStreamResyncRef.current > 2800) {
                  needProgressResync = true;
                }
              }

              const base = prevList.filter((m) => !m.streaming);
              return { ...prev, messages: [...base, mergedStream] };
            });
            if (item.message_count > lastFetchedCountRef.current && Date.now() - lastStreamResyncRef.current > 1500) {
              needProgressResync = true;
            }
            if (needProgressResync) {
              lastStreamResyncRef.current = Date.now();
              fetchSessionMessages(curWid);
            }
          } else {
            const streamingEnded = hadStreamingRef.current;
            hadStreamingRef.current = false;
            // Always strip any lingering streaming bubble when worker has no active streaming_message
            // (e.g. interrupted mid-thought before text/tools arrived, where message_count returns to the prior value)
            setSessionDetail((prev) => {
              if (!prev) return prev;
              const prevList = prev.messages || [];
              if (!prevList.some((m) => m.streaming)) return prev;
              const cleaned = prevList
                .map((m) => (m.streaming ? { ...m, streaming: false } : m))
                .filter(
                  (m) =>
                    m.role !== "assistant" ||
                    String(m.text || "").trim() ||
                    (Array.isArray(m.tools) && m.tools.length > 0) ||
                    (Array.isArray(m.progress_logs) && m.progress_logs.length > 0) ||
                    String(m.thinking || "").trim()
                );
              return { ...prev, messages: cleaned };
            });
            const countChanged =
              lastSnapCountRef.current >= 0
                ? item.message_count !== lastSnapCountRef.current
                : item.message_count !== lastFetchedCountRef.current;
            if (streamingEnded || countChanged) {
              lastSnapCountRef.current = item.message_count;
              fetchSessionMessages(curWid);
            }
          }
        }
      }
    },
    [fetchSessionMessages, toast]
  );

  // Initial load + SSE connection
  useEffect(() => {
    let es = null;
    let cancelled = false;

    async function boot() {
      // Priority 0 (t=0): Fetch slim snapshot IMMEDIATELY in parallel with tiny health & preferences
      // so remote first-paint completes in 1 single RTT instead of a 6-stage serial waterfall!
      const snapPromise = api("/api/snapshot?slim=1");
      const healthPromise = api("/api/health")
        .then((h) => {
          if (cancelled || !h) return;
          setHealthInfo(h);
          if (h?.remote_mode) {
            setRemoteMode(true);
            if (h.node_online === false) setSyncText(`家里主机（${h.node_id || ""}）离线，等待重连…`);
          }
        })
        .catch(() => {});
      const prefsPromise = api("/api/preferences")
        .then((prefs) => {
          if (cancelled || !prefs) return;
          if (typeof prefs.sound_enabled === "boolean") setSoundEnabled(prefs.sound_enabled);
          if (prefs.theme && !pluginOnly.forcedTheme) {
            setTheme(prefs.theme);
            document.documentElement.setAttribute("data-theme", prefs.theme);
            const metaTheme = document.querySelector('meta[name="theme-color"]');
            if (metaTheme) metaTheme.setAttribute("content", prefs.theme === "light" ? "#f5f2eb" : "#0b0e13");
            try { localStorage.setItem("zl_theme", prefs.theme); } catch (_) {}
          }
          if (typeof prefs.agentic_model === "string") setAgenticModel(prefs.agentic_model);
          if (prefs.default_modes && typeof prefs.default_modes === "object") {
            setDefaultModes(prefs.default_modes);
          }
        })
        .catch(() => {});

      const bootFallbackTimer = setTimeout(() => {
        if (!cancelled) setBootReady(true);
      }, 600);
      try {
        const snap = await snapPromise;
        if (cancelled) return;
        applySnapshot(snap, true);
        setConnected(true);
        setBootReady(true);
        const reopen = sessionStorage.getItem("zl_reopen_work");
        if (reopen) {
          sessionStorage.removeItem("zl_reopen_work");
          if ((snap.items || []).some((i) => i.work_id === reopen)) {
            setSelectedWorkId(reopen);
            fetchSessionMessages(reopen);
          }
        }
      } catch (err) {
        setBootReady(true);
        if (err?.status === 426 || err?.e2eeRequired) {
          triggerE2eeBlocked(err.message);
        } else if (!cancelled) {
          toast(`初始化失败: ${err.message}`, "warn");
        }
      } finally {
        clearTimeout(bootFallbackTimer);
      }

      if (cancelled) return;

      // Priority 1 (non-blocking parallel): Secondary metadata & predictions after cards are painted
      api("/api/collab/sessions")
        .then((cm) => {
          if (!cancelled && cm) {
            if (cm?.sessions && typeof cm.sessions === "object") setCollabMap(cm.sessions);
            if (Array.isArray(cm?.joined)) setJoinedCollabRooms(cm.joined);
          }
        })
        .catch(() => {});
      api("/api/chatgroup", { method: "POST", body: JSON.stringify({ op: "list" }) })
        .then((cg) => {
          if (!cancelled && cg) {
            if (Array.isArray(cg.rooms)) setChatgroupRooms(cg.rooms);
            setChatgroupLocalOnly(Boolean(cg.local_only));
          }
        })
        .catch(() => {});
      api("/api/style/predictions")
        .then((ps) => {
          if (!cancelled && ps) setPredictionsState(ps);
        })
        .catch(() => {});
      api("/api/usage")
        .then((u) => {
          if (!cancelled && u) setUsageData(u);
        })
        .catch(() => {});
      api("/api/daemon/drain")
        .then((dr) => {
          if (!cancelled && dr) {
            setDrainState(dr);
            prevDrainActiveRef.current = Boolean(dr.armed || dr.phase === "restarting");
          }
        })
        .catch(() => {});
      api("/api/engines/settings?probe=0")
        .then((es) => {
          if (!cancelled && es && typeof es === "object") {
            if (es.engines) setEngineSettings(es.engines);
            if (es.diagnostics) setEngineDiagnostics(es.diagnostics);
          }
        })
        .catch(() => {});
      api("/api/ssh/hosts")
        .then((sh) => {
          if (!cancelled && Array.isArray(sh?.hosts)) setSshHosts(sh.hosts);
        })
        .catch(() => {});
      api("/api/update/status")
        .then((st) => {
          if (!cancelled && st && typeof st === "object") setOtaStatus(st);
        })
        .catch(() => {});
      api("/api/relay/notice")
        .then((rn) => {
          if (!cancelled && rn && typeof rn === "object") setRelayNotice(rn.notice || null);
        })
        .catch(() => {});
      void healthPromise;
      void prefsPromise;
      const cid = sseClientIdRef.current;
      es = createAppEventSource(`/api/events?delta=1&client_id=${encodeURIComponent(cid)}`);
      let pendingSnap = null;
      let snapTimer = null;
      let lastSnapTs = 0;
      const flushSnap = () => {
        snapTimer = null;
        if (cancelled || !pendingSnap) return;
        const s = pendingSnap;
        pendingSnap = null;
        lastSnapTs = Date.now();
        applySnapshot(s, false);
      };
      const scheduleFlush = () => {
        const elapsed = Date.now() - lastSnapTs;
        if (elapsed >= 160 && !snapTimer) {
          flushSnap();
        } else if (!snapTimer) {
          snapTimer = setTimeout(flushSnap, Math.max(40, 160 - elapsed));
        }
      };
      es.addEventListener("snapshot", (ev) => {
        setConnected(true);
        try {
          pendingSnap = JSON.parse(ev.data);
          scheduleFlush();
        } catch (_) {}
      });
      es.addEventListener("snapshot_delta", (ev) => {
        setConnected(true);
        try {
          const delta = JSON.parse(ev.data);
          const merged = mergeSnapshotDelta(pendingSnap || latestSnapRef.current, delta);
          if (merged) {
            pendingSnap = merged;
            scheduleFlush();
          }
        } catch (_) {}
      });
      es.addEventListener("daemon_status", (ev) => {
        try {
          const st = JSON.parse(ev.data);
          if (st.alive === false) {
            setConnected(false);
            setSyncText(st.remote_offline ? `家里主机（${st.node_id || ""}）离线，等待重连…` : "底层 Daemon 连接断开，重连中…");
          }
        } catch (_) {}
      });
      es.addEventListener("e2ee_required", (ev) => {
        try {
          const st = JSON.parse(ev.data || "{}");
          triggerE2eeBlocked(st?.detail || "");
        } catch (_) {
          triggerE2eeBlocked("");
        }
      });
      es.addEventListener("chat_refresh", () => {
        if (typeof window !== "undefined") {
          window.dispatchEvent(new CustomEvent("swarmunity:chat-refresh"));
        }
      });
      es.addEventListener("ota_update", (ev) => {
        try {
          const st = JSON.parse(ev.data || "{}");
          if (st && typeof st === "object") setOtaStatus(st);
        } catch (_) {}
      });
      es.addEventListener("relay_notice", (ev) => {
        try {
          const payload = JSON.parse(ev.data || "{}");
          setRelayNotice(payload?.notice || null);
        } catch (_) {}
      });
      es.onerror = () => setConnected(false);
      return () => {
        if (snapTimer) clearTimeout(snapTimer);
      };
    }

    let stopCoalesce = null;
    boot().then((fn) => {
      if (typeof fn === "function") stopCoalesce = fn;
    });
    return () => {
      cancelled = true;
      if (stopCoalesce) stopCoalesce();
      if (es) es.close();
    };
  }, [applySnapshot, fetchSessionMessages, toast]);

  // Poll pre-computed silent predictions (ETag/304 + pause when hidden)
  useEffect(() => {
    const fast = styleOpen || Boolean(predictionsState?.learning) || (predictionsState?.predicting_ids || []).length > 0;
    const ms = fast ? 3500 : 12000;
    const timer = setInterval(async () => {
      if (document.hidden && !styleOpen) return;
      try {
        if (styleOpen) {
          const full = await api("/api/style");
          setStyleData(full);
          setPredictionsState({
            predictions: full.predictions || {},
            predicting_ids: full.predicting_ids || [],
            learning: Boolean(full.learning),
            learn_status: full.learn_status || "",
            profile_version: full.profile?.version || 0,
          });
        } else {
          const { notModified, data: ps } = await apiConditional("/api/style/predictions", predEtagRef);
          if (notModified || !ps) return;
          const sig = JSON.stringify(ps);
          if (sig !== lastPredSigRef.current) {
            lastPredSigRef.current = sig;
            setPredictionsState(ps);
          }
        }
      } catch (_) {}
    }, ms);
    return () => clearInterval(timer);
  }, [styleOpen, predictionsState?.learning, (predictionsState?.predicting_ids || []).length]);

  // Polite 10-minute silent usage sync (matches backend 600s TTL; zero frequent polling)
  useEffect(() => {
    const timer = setInterval(() => {
      api("/api/usage")
        .then((u) => {
          if (u) setUsageData(u);
        })
        .catch(() => {});
    }, 10 * 60 * 1000);
    return () => clearInterval(timer);
  }, []);

  // Poll drain status ONLY while armed or restarting (zero idle traffic)
  useEffect(() => {
    const active = Boolean(drainState?.armed || drainState?.phase === "restarting");
    if (!active) return;
    const timer = setInterval(async () => {
      try {
        const dr = await api("/api/daemon/drain");
        const nowActive = Boolean(dr?.armed || dr?.phase === "restarting");
        if (prevDrainActiveRef.current && !nowActive) {
          if (dr?.last_error) {
 toast(`${dr.last_error}`, "warn");
          } else if (dr?.last_result) {
 toast(`${dr.last_result}`);
            try {
              const snap = await api("/api/snapshot");
              applySnapshot(snap, false);
            } catch (_) {}
          }
        }
        prevDrainActiveRef.current = nowActive;
        setDrainState(dr);
      } catch (_) {}
    }, 2500);
    return () => clearInterval(timer);
  }, [drainState?.armed, drainState?.phase, toast, applySnapshot]);

  // Layered global keyboard shortcuts (desktop)
  useEffect(() => {
    const onKey = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openChat();
        return;
      }
      const ae = document.activeElement;
      const inField =
        Boolean(ae) &&
        (["INPUT", "TEXTAREA", "SELECT"].includes(ae.tagName) || Boolean(ae.isContentEditable));
      if (e.isComposing || e.keyCode === 229) return;

      if (e.key === "Escape") {
        if (inField) return;
        // Layered dismissal: close ONLY the topmost open overlay
        if (resultViewer.open) {
          setResultViewer({ open: false, path: "", comparePath: "", extraPaths: [] });
        } else if (voiceCallOpen) {
          setVoiceCallOpen(false);
        } else if (a2aOpen) {
          setA2AOpen(false);
        } else if (personaOpen) {
          setPersonaOpen(false);
        } else if (usageOpen) {
          setUsageOpen(false);
        } else if (styleOpen) {
          setStyleOpen(false);
        } else if (settingsOpen) {
          setSettingsOpen(false);
        } else if (handoffModalState) {
          setHandoffModalState(null);
        } else if (collabModalItem) {
          setCollabModalItem(null);
        } else if (assistantGuestOpen) {
          setAssistantGuestOpen(false);
        } else if (routinesOpen) {
          setRoutinesOpen(false);
        } else if (manualOpen) {
          setManualOpen(false);
        } else if (newModal.open) {
          setNewModal({ open: false, tab: "fresh", prefill: null });
        } else if (chatOpen) {
          setChatOpen(false);
        } else if (selectedWorkId) {
          setSelectedWorkId(null);
          setSessionDetail(null);
        }
        return;
      }

      if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !inField) {
        const anyModalOpen =
          resultViewer.open ||
          voiceCallOpen ||
          a2aOpen ||
          personaOpen ||
          usageOpen ||
          styleOpen ||
          settingsOpen ||
          Boolean(handoffModalState) ||
          manualOpen ||
          newModal.open ||
          chatOpen ||
          Boolean(selectedWorkId);
        if (anyModalOpen) return;
        const searchEl = document.getElementById("desktop-search-input");
        if (searchEl) {
          e.preventDefault();
          searchEl.focus();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [
    resultViewer.open,
    voiceCallOpen,
    a2aOpen,
    personaOpen,
    usageOpen,
    styleOpen,
    settingsOpen,
    handoffModalState,
    manualOpen,
    newModal.open,
    chatOpen,
    selectedWorkId,
  ]);

  const refreshSnapshot = async () => {
    const snap = await api("/api/snapshot");
    applySnapshot(snap, false);
    return snap;
  };

  const handleSelectWork = (workId) => {
    setChatOpen(false);
    setActiveExternalCollab(null);
    setSelectedWorkId(workId);
    setLoadingOlderMessages(false);
    const snapItem = (latestSnapRef.current?.items || []).find((i) => i.work_id === workId);
    lastSnapCountRef.current = snapItem && typeof snapItem.message_count === "number" ? snapItem.message_count : -1;

    const cached = sessionCacheRef.current.get(workId);
    if (cached?.detail) {
      // Instant 0ms open from LRU cache; overlay live streaming_message from snapshot if running
      let hydrated = cached.detail;
      const liveStream = snapItem?.worker?.streaming_message;
      if (liveStream && Array.isArray(hydrated.messages)) {
        const base = hydrated.messages.filter((m) => !m.streaming);
        hydrated = { ...hydrated, messages: [...base, liveStream] };
      }
      setSessionDetail(hydrated);
      loadedLimitRef.current = { workId, limit: hydrated.has_more ? (cached.limit || 16) : 0 };
      lastFetchedCountRef.current = Number(hydrated.total_messages ?? (hydrated.messages || []).length);
      hadStreamingRef.current = Boolean((hydrated.messages || []).some((m) => m.streaming));
    } else {
      setSessionDetail(null);
      loadedLimitRef.current = { workId, limit: 16 };
      lastFetchedCountRef.current = -1;
      hadStreamingRef.current = false;
    }
    fetchSessionMessages(workId);
  };

  const applyChatState = useCallback((data) => {
    if (!data) return;
    if (Array.isArray(data.messages)) {
      const last = data.messages[data.messages.length - 1];
      lastChatMsgCountRef.current =
        typeof data.message_count === "number" ? data.message_count : data.messages.length;
      lastChatMsgIdRef.current = String(data.last_message_id || last?.id || "");
      const sig = `${lastChatMsgCountRef.current}:${data.messages.length}:${last?.id || ""}:${String(last?.content || "").length}:${last?.ask_questions?.length || 0}`;
      if (sig !== lastChatMsgsSigRef.current) {
        lastChatMsgsSigRef.current = sig;
        setChatMessages(data.messages);
      }
    }
    const running = Boolean(data.running);
    setChatBusy(running);
    if (running) {
      setChatPendingQuestion(null);
    } else if (Object.prototype.hasOwnProperty.call(data, "pending_question")) {
      setChatPendingQuestion(data.pending_question || null);
    }
    if (Array.isArray(data.queued_messages)) {
      setChatQueue(data.queued_messages);
    }
    if (typeof data.used_tokens === "number" || typeof data.slim_pending === "boolean") {
      setChatUsage((prev) => ({
        used: typeof data.used_tokens === "number" ? data.used_tokens : prev.used,
        size: typeof data.context_size === "number" ? data.context_size : prev.size,
        slimPending: typeof data.slim_pending === "boolean" ? data.slim_pending : prev.slimPending,
      }));
    }
    const sm = data.streaming_message || null;
    const smTools = Array.isArray(sm?.tools) ? sm.tools : [];
    const lastTool = smTools[smTools.length - 1];
    const smSig = sm
      ? `${sm.id || ""}:${String(sm.content || "").length}:${String(sm.thinking || "").length}:${sm.event_seq || 0}:${smTools.length}:${lastTool?.id || ""}:${lastTool?.status || ""}:${sm.created_at || ""}`
      : "";
    if (smSig !== lastChatStreamSigRef.current) {
      lastChatStreamSigRef.current = smSig;
      setChatStreaming(sm);
    }
    setChatStatusDetail(data.status_detail || "");
    prevChatBusyRef.current = running;
  }, []);

  const fetchChatFull = useCallback(
    async (force = false) => {
      if (force) chatFullEtagRef.current = "";
      const { notModified, data } = await apiConditional("/api/chat", chatFullEtagRef);
      if (!mountedRef.current || notModified || !data) return { notModified, data: null };
      applyChatState(data);
      return { notModified: false, data };
    },
    [applyChatState]
  );

  useEffect(() => {
    const onChatRefresh = () => {
      if (chatSendingRef.current) return;
      fetchChatFull().catch(() => {});
    };
    window.addEventListener("swarmunity:chat-refresh", onChatRefresh);
    return () => window.removeEventListener("swarmunity:chat-refresh", onChatRefresh);
  }, [fetchChatFull]);

  const refreshWatchers = useCallback(async () => {
    try {
      const res = await api("/api/watchers");
      if (Array.isArray(res?.watchers)) {
        const sig = JSON.stringify(res.watchers);
        if (sig !== lastWatchersSigRef.current) {
          lastWatchersSigRef.current = sig;
          setWatchers(res.watchers);
        }
      }
    } catch (_) {}
  }, []);

  const refreshRoutines = useCallback(async () => {
    try {
      const res = await api("/api/routines");
      if (res && typeof res === "object" && Array.isArray(res.routines)) {
        const latestHist = Array.isArray(res.history) && res.history.length > 0 ? res.history[0] : null;
        if (
          latestHist?.id &&
          lastRoutineHistIdRef.current &&
          latestHist.id !== lastRoutineHistIdRef.current &&
          latestHist.status === "ok"
        ) {
          fetchChatFull().catch(() => {});
          toast(`⏰ 定时提醒：${latestHist.title || "已触发"}`, "ok");
        }
        if (latestHist?.id) {
          lastRoutineHistIdRef.current = latestHist.id;
        }
        setRoutinesState({
          paused_all: Boolean(res.paused_all),
          active_count: Number(res.active_count || 0),
          routines: res.routines,
          history: Array.isArray(res.history) ? res.history : [],
        });
      }
    } catch (_) {}
  }, [applyChatState, toast]);

  const refreshBrandAndEngine = useCallback(async () => {
    await Promise.allSettled([
      api("/api/brand").then((b) => {
        if (b && typeof b === "object") {
          setActiveBrandConfig(b);
          setBrandConfig(b);
          saveCachedBrand(b);
        }
      }),
      api("/api/chat/config").then((ec) => {
        if (ec && typeof ec === "object") setAssistantEngineCfg(ec);
      }),
    ]);
  }, []);

  const formatAssistantEngineLabel = useCallback((eng) => {
    if (eng === "codex") return "Codex";
    if (eng === "opencode") return "OpenCode";
    return "agy";
  }, []);

  const refreshOpenCodeModels = useCallback(
    async (forceRefresh = false) => {
      setOpencodeModelsLoading(true);
      try {
        const data = await api(`/api/opencode/models?refresh=${forceRefresh ? "1" : "0"}`);
        const list = Array.isArray(data?.models) ? data.models : [];
        if (list.length > 0) {
          setOpencodeModels(list);
        } else if (forceRefresh) {
          toast("未探测到 OpenCode 模型，请确认本机已安装并配置 opencode", "warn");
        }
      } catch (err) {
        if (forceRefresh) toast(`刷新 OpenCode 模型失败: ${err.message}`, "warn");
      } finally {
        setOpencodeModelsLoading(false);
      }
    },
    [toast]
  );

  const mergedOpenCodeModels =
    opencodeModels.length > 0 ? opencodeModels : snapshot?.opencode_models || [];

  const selectedWorkEngine =
    (snapshot?.items || []).find((i) => i.work_id === selectedWorkId)?.source_type || "";

  useEffect(() => {
    const needOpenCode =
      assistantEngineCfg?.effective_engine === "opencode" ||
      assistantEngineCfg?.engine === "opencode" ||
      selectedWorkEngine === "opencode";
    if (!needOpenCode || mergedOpenCodeModels.length > 0 || opencodeModelsProbedRef.current) return;
    opencodeModelsProbedRef.current = true;
    refreshOpenCodeModels(false);
  }, [
    assistantEngineCfg?.effective_engine,
    assistantEngineCfg?.engine,
    selectedWorkEngine,
    mergedOpenCodeModels.length,
    refreshOpenCodeModels,
  ]);

  const handleChangeAssistantEngine = useCallback(
    async (patch) => {
      try {
        const res = await api("/api/chat/config", {
          method: "PATCH",
          body: JSON.stringify(patch),
        });
        setAssistantEngineCfg(res);
        if (patch && Object.prototype.hasOwnProperty.call(patch, "engine")) {
 toast(`助理引擎已切换为 ${formatAssistantEngineLabel(res.effective_engine)}`);
        } else if (patch && Object.prototype.hasOwnProperty.call(patch, "opencode_model")) {
 toast(`OpenCode 助理模型已更新${res.opencode_model ? `：${res.opencode_model}`: "（跟随默认）"}`);
        } else if (patch && Object.prototype.hasOwnProperty.call(patch, "codex_model")) {
 toast(`Codex 助理模型已更新${res.codex_model ? `：${res.codex_model}`: "（跟随默认）"}`);
        } else {
 toast(`助理引擎已切换为 ${formatAssistantEngineLabel(res.effective_engine)}`);
        }
      } catch (err) {
        toast(`切换助理引擎失败: ${err.message}`, "warn");
      }
    },
    [toast, formatAssistantEngineLabel]
  );

  // Sync brand identity & assistant engine config right after initial snapshot paints
  useEffect(() => {
    if (!bootReady) return;
    refreshBrandAndEngine();
  }, [bootReady, refreshBrandAndEngine]);

  const handleCancelWatcher = useCallback(
    async (watcherId) => {
      try {
        await api(`/api/watchers/${encodeURIComponent(watcherId)}`, { method: "DELETE" });
        await refreshWatchers();
        toast("已取消该后台盯盘任务");
      } catch (err) {
        toast(`取消失败: ${err.message}`, "warn");
      }
    },
    [refreshWatchers, toast]
  );

  // Sync active watchers & scheduled routines right after initial snapshot paints and gently poll while active
  useEffect(() => {
    if (!bootReady) return;
    refreshWatchers();
    refreshRoutines();
  }, [bootReady, refreshWatchers, refreshRoutines]);

  useEffect(() => {
    if (!routinesState.active_count || routinesState.paused_all) return;
    const timer = setInterval(() => {
      if (!document.hidden) refreshRoutines();
    }, 20000);
    return () => clearInterval(timer);
  }, [routinesState.active_count, routinesState.paused_all, refreshRoutines]);

  useEffect(() => {
    if (watchers.length === 0) return;
    const timer = setInterval(async () => {
      if (document.hidden) return;
      try {
        const res = await api("/api/watchers");
        const next = Array.isArray(res?.watchers) ? res.watchers : [];
        if (next.length < watchers.length) {
          fetchChatFull().catch(() => {});
          api("/api/snapshot").then((s) => applySnapshot(s, false)).catch(() => {});
        }
        const sig = JSON.stringify(next);
        if (sig !== lastWatchersSigRef.current) {
          lastWatchersSigRef.current = sig;
          setWatchers(next);
        }
      } catch (_) {}
    }, 6000);
    return () => clearInterval(timer);
  }, [watchers.length, fetchChatFull, applySnapshot]);

  const isChatTimerSleeping = String(chatStatusDetail || "").includes("定时等待");

  const hasChatQueue = chatQueue.length > 0;

  // Live streaming poll ONLY while Zhongling Assistant is actively generating (or has queued follow-ups):
  // Uses lightweight ?stream_only=1 + ETag/304 (1 KB or 0 B instead of full history!) and fetches full history ONCE on completion/new message.
  useEffect(() => {
    if (!chatBusy && !hasChatQueue) return;
    let alive = true;
    let pollingInFlight = false;
    chatStreamEtagRef.current = "";
    const viewingAssistant = chatOpen || (isMobile && !selectedWorkId && !activeExternalCollab);
    const intervalMs = voiceCallOpen ? 300 : !isChatTimerSleeping && viewingAssistant ? 400 : 2500;
    const poll = async () => {
      if (pollingInFlight || chatSendingRef.current || (document.hidden && !voiceCallOpen)) return;
      pollingInFlight = true;
      try {
        const { notModified, data } = await apiConditional("/api/chat?stream_only=1", chatStreamEtagRef);
        if (!mountedRef.current || notModified || !data) return;
        const wasRunning = prevChatBusyRef.current;
        const completed = wasRunning && !data.running;
        const countChanged =
          (typeof data.message_count === "number" &&
            lastChatMsgCountRef.current >= 0 &&
            data.message_count !== lastChatMsgCountRef.current) ||
          (Boolean(data.last_message_id) &&
            Boolean(lastChatMsgIdRef.current) &&
            data.last_message_id !== lastChatMsgIdRef.current);
        if (completed || countChanged) {
          let appliedFull = false;
          try {
            const res = await fetchChatFull();
            if (mountedRef.current && res.data) {
              appliedFull = true;
            }
          } catch (_) {}
          if (!appliedFull && mountedRef.current) {
            applyChatState(data);
          }
        } else if (alive) {
          applyChatState(data);
        }
        if (completed) {
          // Assistant may have executed ctl watch / brand-set / brand-image / assistant-engine; refresh smoothly
          refreshWatchers();
          refreshBrandAndEngine();
          try {
            const snap = await api("/api/snapshot");
            if (mountedRef.current) applySnapshot(snap, false);
          } catch (_) {}
        }
      } catch (_) {
      } finally {
        pollingInFlight = false;
      }
    };
    const timer = setInterval(poll, intervalMs);
    const onVis = () => {
      if (!document.hidden) poll();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      alive = false;
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [chatBusy, hasChatQueue, voiceCallOpen, chatOpen, isMobile, selectedWorkId, activeExternalCollab, isChatTimerSleeping, applyChatState, fetchChatFull, applySnapshot, refreshWatchers, refreshBrandAndEngine]);

  const openChat = async () => {
    setSelectedWorkId(null);
    setSessionDetail(null);
    setActiveExternalCollab(null);
    setChatOpen(true);
    refreshWatchers();
    try {
      await fetchChatFull();
    } catch (_) {}
  };

  const refreshA2A = useCallback(async (force = false, wantFull = false) => {
    const fetchFull = Boolean(wantFull || a2aOpen);
    if (!force && document.hidden && !fetchFull) return;
    try {
      const etagRef = fetchFull ? a2aEtagRef : a2aSummaryEtagRef;
      if (force) etagRef.current = "";
      const url = fetchFull ? "/api/a2a/state?slim=1" : "/api/a2a/state?summary_only=1";
      const { notModified, data } = await apiConditional(url, etagRef);
      if (notModified || !data) return;

      const inboundItems = [];
      if (data.summary_only && Array.isArray(data.recent_inbound)) {
        for (const it of data.recent_inbound) {
          if (it?.id) {
            inboundItems.push({
              id: it.id,
              threadId: it.thread_id || "",
              peerName: String(it.peer_name || "外部节点").trim(),
              preview: String(it.preview || "收到新站内信").trim().slice(0, 120),
            });
          }
        }
      } else {
        const threads = Array.isArray(data?.threads) ? data.threads : [];
        for (const t of threads) {
          const peerName = String(t.peer_alias || t.peer_key || "外部节点").trim();
          for (const m of t.messages || []) {
            if (!m?.id || m.direction !== "in") continue;
            if (m.local_status === "blocked") continue;
            if (m.envelope?.kind === "ack") continue;
            inboundItems.push({
              id: m.id,
              threadId: t.thread_id || "",
              peerName,
              preview: String(m.display_summary || m.summary || m.body || "收到新站内信")
                .replace(/\s+/g, " ")
                .trim()
                .slice(0, 120),
            });
          }
        }
      }

      const newlyArrived = [];
      if (seenA2AInIdsRef.current === null) {
        seenA2AInIdsRef.current = new Set(inboundItems.map((x) => x.id));
      } else {
        for (const item of inboundItems) {
          if (seenA2AInIdsRef.current.has(item.id)) continue;
          seenA2AInIdsRef.current.add(item.id);
          newlyArrived.push(item);
        }
      }

      if (newlyArrived.length > 0) {
        const latest = newlyArrived[newlyArrived.length - 1];
        const countTag = newlyArrived.length > 1 ? `（共 ${newlyArrived.length} 封）` : "";
        const brand = getBrandAssets(undercoverRef.current);
        playBellChime(soundEnabledRef.current);
 toast(`收到来自 ${latest.peerName} 的新站内信${countTag}：${latest.preview}`, "warn", {
          onClick: () => openA2AThread(latest.threadId),
          duration: 7000,
        });
 notifyDesktop(browserNotifEnabledRef.current, `${latest.peerName} 发来新站内信${countTag}`, latest.preview, {
          icon: brand.avatar,
          tag: `a2a-${latest.id}`,
          onClick: () => openA2AThread(latest.threadId),
        });
      }

      if (data.summary_only) {
        setA2AState((prev) => ({
          ...(prev || {}),
          ok: data.ok,
          proto: data.proto,
          configured: data.configured,
          self_node: data.self_node,
          relay_url: data.relay_url,
          unread_count: data.unread_count,
          last_sync_at: data.last_sync_at,
          last_sync_error: data.last_sync_error,
        }));
      } else {
        const sig = JSON.stringify(data);
        if (sig !== lastA2ASigRef.current) {
          lastA2ASigRef.current = sig;
          setA2AState(data);
        }
      }
    } catch (_) {}
  }, [a2aOpen, toast, openA2AThread]);

  useEffect(() => {
    if (!bootReady && !a2aOpen) return;
    refreshA2A(a2aOpen, a2aOpen);
    const timer = setInterval(() => refreshA2A(false, a2aOpen), a2aOpen ? 6000 : 15000);
    const onVis = () => {
      if (!document.hidden) refreshA2A(false, a2aOpen);
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [bootReady, a2aOpen, refreshA2A]);

  useEffect(() => {
    const needContacts =
      Boolean(collabModalItem) ||
      assistantGuestOpen ||
      (newModal.open && newModal.tab === "group");
    if (needContacts && !Array.isArray(a2aState?.contacts)) {
      refreshA2A(false, true);
    }
  }, [collabModalItem, assistantGuestOpen, newModal.open, newModal.tab, a2aState?.contacts, refreshA2A]);

  const loadChatHistory = async () => {
    refreshWatchers();
    try {
      await fetchChatFull();
    } catch (_) {}
  };

  const handleUploadSessionFile = async (file, opts = {}) => {
    if (!file) return null;
    try {
      return await uploadSessionFile(file, opts);
    } catch (err) {
      if (err?.name === "AbortError") {
        toast("已取消文件上传", "info");
        return null;
      }
      toast(`文件上传失败: ${err.message}`, "warn");
      return null;
    }
  };

  const handleUploadChatFile = async (file, opts = {}) => {
    if (!file) return null;
    try {
      return await uploadChatFile(file, opts);
    } catch (err) {
      if (err?.name === "AbortError") {
        toast("已取消文件上传", "info");
        return null;
      }
      toast(`上传失败: ${err.message}`, "warn");
      return null;
    }
  };

  const handleSendChat = async (text, attachments = [], opts = {}) => {
    const clean = String(text || "").trim();
    const atts = Array.isArray(attachments) ? attachments : [];
    const voiceMode = Boolean(opts?.voiceMode);
    const interruptIfRunning = Boolean(opts?.interruptIfRunning);
    if (!clean && atts.length === 0) return;
    const wasBusy = chatBusy;
    const showOptimistic = !wasBusy || interruptIfRunning;
    const optId = showOptimistic ? `opt-chat-${Date.now()}-${Math.random().toString(36).slice(2, 6)}` : "";
    if (showOptimistic) {
      const optMsg = {
        id: optId,
        role: "user",
        content: clean,
        attachments: atts,
        created_at: new Date().toISOString(),
        _optimistic: true,
      };
      lastChatMsgsSigRef.current = "";
      setChatMessages((prev) => [...(Array.isArray(prev) ? prev : []), optMsg]);
      setChatBusy(true);
      prevChatBusyRef.current = true;
      setChatStatusDetail(
        atts.some((a) => a.kind === "audio")
          ? voiceMode
            ? "正在听你的语音…"
            : "准备解析音频…"
          : voiceMode
          ? "正在组织回复…"
          : undercoverRef.current
          ? "系统正在思考…"
          : `${getBrandAssets(false).name}正在思考…`
      );
    }
    chatSendingRef.current = true;
    try {
      const res = await api("/api/chat", {
        method: "POST",
        body: JSON.stringify({
          message: clean,
          attachments: atts,
          voice_mode: voiceMode,
          interrupt_if_running: interruptIfRunning,
        }),
      });
      lastChatMsgsSigRef.current = "";
      applyChatState(res);
      if (res?.queued) {
        if (optId) {
          setChatMessages((prev) => (Array.isArray(prev) ? prev.filter((m) => m.id !== optId) : prev));
        }
 toast(`已加入排队（第 ${res.queue_pos || 1} 条），上一条完成后自动顺延执行`, "info");
      }
    } catch (err) {
      if (optId) {
        lastChatMsgsSigRef.current = "";
        setChatMessages((prev) => (Array.isArray(prev) ? prev.filter((m) => m.id !== optId) : prev));
      }
      if (!wasBusy) {
        setChatBusy(false);
        prevChatBusyRef.current = false;
        setChatStreaming(null);
        setChatStatusDetail("");
      }
      toast(`发送失败: ${err.message}`, "warn");
      if (voiceMode) throw err;
    } finally {
      chatSendingRef.current = false;
    }
  };

  const handleRemoveChatQueue = async (queueId) => {
    if (!queueId) return;
    try {
      const res = await api(`/api/chat/queue/${encodeURIComponent(queueId)}`, { method: "DELETE" });
      applyChatState(res);
    } catch (err) {
      toast(`取消排队失败: ${err.message}`, "warn");
    }
  };

  const handleSteerChatQueue = async (queueId) => {
    if (!queueId) return;
    try {
      const res = await api(`/api/chat/queue/${encodeURIComponent(queueId)}/steer`, { method: "POST" });
      applyChatState(res);
      const mode = res?.delivery_mode;
      if (mode === "sent") {
        toast("已立即发送", "ok");
      } else if (mode === "queued_interrupt") {
        toast("⚡ 正在打断当前轮次并插话…", "info");
      } else {
        toast("⚡ 已插话到当前轮次", "ok");
      }
    } catch (err) {
      toast(`插话失败: ${err.message}`, "warn");
    }
  };

  const handleCancelChat = async () => {
    try {
      const res = await api("/api/chat/cancel", { method: "POST" });
      applyChatState(res);
    } catch (err) {
      toast(`停止失败: ${err.message}`, "warn");
    }
  };

  const handleAnswerChatQuestion = async ({ messageId = "", text = "", answers = {}, cancel = false } = {}) => {
    if (cancel) {
      setChatPendingQuestion(null);
      try {
        const res = await api("/api/chat/ask-answer", {
          method: "POST",
          body: JSON.stringify({ message_id: messageId, cancel: true }),
        });
        lastChatMsgsSigRef.current = "";
        applyChatState(res);
      } catch (err) {
        toast(`关闭选项卡片失败: ${err.message}`, "warn");
      }
      return;
    }

    const clean = String(text || "").trim();
    if (!clean && (!answers || Object.keys(answers).length === 0)) return;
    const optId = `opt-chat-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    setChatPendingQuestion(null);
    if (!chatBusy) {
      const optMsg = {
        id: optId,
        role: "user",
        content: clean,
        attachments: [],
        created_at: new Date().toISOString(),
        _optimistic: true,
      };
      lastChatMsgsSigRef.current = "";
      setChatMessages((prev) => [...(Array.isArray(prev) ? prev : []), optMsg]);
      setChatBusy(true);
      prevChatBusyRef.current = true;
      setChatStatusDetail(
        undercoverRef.current ? "系统正在思考…" : `${getBrandAssets(false).name}正在思考…`
      );
    }
    chatSendingRef.current = true;
    try {
      const res = await api("/api/chat/ask-answer", {
        method: "POST",
        body: JSON.stringify({
          message_id: messageId,
          text: clean,
          answers: answers || {},
          cancel: false,
        }),
      });
      lastChatMsgsSigRef.current = "";
      applyChatState(res);
    } catch (err) {
      lastChatMsgsSigRef.current = "";
      setChatMessages((prev) => (Array.isArray(prev) ? prev.filter((m) => m.id !== optId) : prev));
      setChatBusy(false);
      prevChatBusyRef.current = false;
      setChatStatusDetail("");
      toast(`提交选择失败: ${err.message}`, "warn");
    } finally {
      chatSendingRef.current = false;
    }
  };

  const handleRunBriefing = async () => {
    if (!isMobile) setChatOpen(true);
    const wasBusy = chatBusy;
    if (!wasBusy) {
      setChatBusy(true);
      prevChatBusyRef.current = true;
      setChatStatusDetail("正在盘点托管与未托管工作…");
    }
    try {
      const res = await api("/api/briefing", { method: "POST", body: JSON.stringify({}) });
      applyChatState(res);
      if (res?.queued) {
 toast(`巡检简报已加入排队（第 ${res.queue_pos || 1} 条）`, "info");
      }
    } catch (err) {
      if (!wasBusy) {
        setChatBusy(false);
        prevChatBusyRef.current = false;
        setChatStreaming(null);
        setChatStatusDetail("");
      }
      toast(`巡检失败: ${err.message}`, "warn");
    }
  };

  const handleSlimChat = async () => {
    try {
      const res = await api("/api/chat/slim", { method: "POST" });
      applyChatState(res);
      const oldK = res?.old_used_tokens ? `${Math.round(res.old_used_tokens / 1000)}k` : "原上下文";
      toast(
        `已无损瘦身（${oldK} → 0 tokens）：保留全部 ${res?.retained_messages ?? 0} 条文字记忆，下轮发消息自动轻装续接`,
        "info"
      );
    } catch (err) {
      toast(`瘦身失败: ${err.message}`, "warn");
    }
  };

  const handleClearChat = async () => {
    try {
      const res = await api("/api/chat", { method: "DELETE" });
      setChatEpoch((ep) => ep + 1);
      applyChatState(res);
      toast(`已开启全新${getBrandAssets(undercoverRef.current).name}对话`);
    } catch (err) {
      toast(`清空失败: ${err.message}`, "warn");
    }
  };

  const handleSendPrompt = async (workId, payload) => {
    const optId = `opt-u-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
    const optImages = Array.isArray(payload?.images)
      ? payload.images
          .map((im) => {
            const url = im?.url || (im?.data ? `data:${im.mime_type || "image/png"};base64,${im.data}` : "");
            return url ? { url, mime_type: im.mime_type || "image/png", name: im.name || "image" } : null;
          })
          .filter(Boolean)
      : [];
    const optFiles = Array.isArray(payload?.files) ? payload.files : [];
    const optMsg = {
      id: optId,
      role: "user",
      text: String(payload?.prompt || "").trim(),
      images: optImages,
      files: optFiles,
      created_at: new Date().toISOString(),
      streaming: false,
      _optimistic: true,
    };

    const appendOpt = (detail) => {
      if (!detail || !Array.isArray(detail.messages)) return detail;
      const nonStream = detail.messages.filter((m) => !m.streaming);
      return { ...detail, messages: [...nonStream, optMsg] };
    };
    const removeOpt = (detail) => {
      if (!detail || !Array.isArray(detail.messages)) return detail;
      return { ...detail, messages: detail.messages.filter((m) => m.id !== optId) };
    };

    // Immediately show the user's message BEFORE any SSE "thinking..." bubble can arrive!
    const cachedEntry = sessionCacheRef.current.get(workId);
    const snapItemBefore = (latestSnapRef.current?.items || []).find((i) => i.work_id === workId);
    const baseTotal = Math.max(
      0,
      Number(
        cachedEntry?.detail?.total_messages ??
          (Array.isArray(cachedEntry?.detail?.messages)
            ? cachedEntry.detail.messages.filter((m) => !m.streaming && !m._optimistic).length
            : undefined) ??
          snapItemBefore?.message_count ??
          lastFetchedCountRef.current ??
          0
      )
    );
    inFlightSendRef.current.set(workId, { optId, optMsg, baseTotal });
    if (selectedWorkIdRef.current === workId) {
      setSessionDetail((prev) => appendOpt(prev));
    }
    if (cachedEntry?.detail) {
      saveSessionCache(workId, appendOpt(cachedEntry.detail), "", cachedEntry.limit);
    }

    try {
      const cur = (latestSnapRef.current?.items || []).find((i) => i.work_id === workId);
      await api(`/api/managed/${encodeURIComponent(workId)}/send`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      // Invalidate ETag so fetchSessionMessages gets authoritative server messages
      const latestCached = sessionCacheRef.current.get(workId);
      if (latestCached?.detail) {
        saveSessionCache(workId, latestCached.detail, "", latestCached.limit);
      }
      if (cur && (cur.memory?.user_stage || "active") !== "active") {
        await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
          method: "PATCH",
          body: JSON.stringify({ user_stage: "active" }),
        }).catch(() => {});
        await refreshSnapshot();
      }
      await fetchSessionMessages(workId);
      if (inFlightSendRef.current.get(workId)?.optId === optId) {
        inFlightSendRef.current.delete(workId);
      }
    } catch (err) {
      if (inFlightSendRef.current.get(workId)?.optId === optId) {
        inFlightSendRef.current.delete(workId);
      }
      if (selectedWorkIdRef.current === workId) {
        setSessionDetail((prev) => removeOpt(prev));
      }
      const latestCached = sessionCacheRef.current.get(workId);
      if (latestCached?.detail) {
        saveSessionCache(workId, removeOpt(latestCached.detail), "", latestCached.limit);
      }
      toast(`发送失败: ${err.message}`, "warn");
      throw err;
    }
  };

  const handleWake = async (workId) => {
    const cur = (snapshot?.items || []).find((i) => i.work_id === workId);
    const isManual = cur?.source_type === "manual";
 toast(isManual ? "正在恢复到活跃区…": "正在唤醒休眠会话…");
    try {
      if (!isManual) {
        await api(`/api/managed/${encodeURIComponent(workId)}/wake`, { method: "POST" });
      }
      if (!cur || (cur.memory?.user_stage || "active") !== "active") {
        await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
          method: "PATCH",
          body: JSON.stringify({ user_stage: "active" }),
        }).catch(() => {});
      }
      await refreshSnapshot();
      if (selectedWorkIdRef.current === workId) await fetchSessionMessages(workId);
 toast(isManual ? "已恢复到活跃区": "已唤醒并回到活跃区");
    } catch (err) {
      toast(`唤醒失败: ${err.message}`, "warn");
    }
  };

  const handleCancel = async (workId) => {
    try {
      const item = (snapshot?.items || []).find((i) => i.work_id === workId);
      const readyItems = (item?.memory?.ideas || []).filter((x) => x.status === "ready");
      await api(`/api/managed/${encodeURIComponent(workId)}/cancel`, { method: "POST" });
      if (readyItems.length > 0) {
        await Promise.all(
          readyItems.map((x) =>
            api(`/api/managed/${encodeURIComponent(workId)}/ideas/${encodeURIComponent(x.id)}`, {
              method: "PATCH",
              body: JSON.stringify({ status: "draft" }),
            }).catch(() => {})
          )
        );
        await refreshSnapshot();
 toast("已打断，排队消息已安全退回草稿");
      } else {
 toast("已发送打断信号");
      }
    } catch (err) {
      toast(`打断失败: ${err.message}`, "warn");
    }
  };

  const handleHibernate = async (workId) => {
    try {
      const cur = (snapshot?.items || []).find((i) => i.work_id === workId);
      if (cur?.source_type !== "manual") {
        await api(`/api/managed/${encodeURIComponent(workId)}/hibernate`, { method: "POST" }).catch(() => {});
      }
      await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
        method: "PATCH",
        body: JSON.stringify({ user_stage: "paused" }),
      });
 toast("已休眠并移出活跃区（随时发消息或点唤醒即可回来）");
      await refreshSnapshot();
      if (selectedWorkIdRef.current === workId) await fetchSessionMessages(workId);
    } catch (err) {
      toast(`休眠失败: ${err.message}`, "warn");
    }
  };

  const handleRemoveManaged = async (workId) => {
    try {
      await api(`/api/managed/${encodeURIComponent(workId)}`, { method: "DELETE" });
      setSelectedWorkId(null);
      setSessionDetail(null);
      await refreshSnapshot();
      toast("已移出托管列表（保留磁盘历史）");
    } catch (err) {
      toast(`移出失败: ${err.message}`, "warn");
    }
  };

  const handleForkManaged = async (item) => {
    if (!item?.work_id || item.source_type === "manual" || forkingWorkId) return;
    setForkingWorkId(item.work_id);
 toast("正在从当前会话分叉独立分支…");
    try {
      const rec = await api("/api/managed/fork", {
        method: "POST",
        body: JSON.stringify({
          session_id: item.work_id,
          engine: item.source_type || "agy",
          cwd: item.cwd || "",
          title: item.title || "",
          project: item.project || "",
          mode: item.mode || "auto",
        }),
      });
      await refreshSnapshot();
      if (rec?.work_id) {
        await handleSelectWork(rec.work_id);
      }
 toast(`已分叉出新会话「${rec?.title || "Fork"}」`);
    } catch (err) {
      toast(`Fork 失败: ${err.message}`, "warn");
    } finally {
      setForkingWorkId(null);
    }
  };

  const handleRequestRollback = useCallback(
    (msg, mode = "after") => {
      const wid = selectedWorkId;
      const curItem = (snapshot?.items || []).find((x) => x.work_id === wid) || null;
      if (!curItem || !msg?.id || curItem.source_type === "manual") return;
      if (curItem.state === "running" || curItem.state === "waiting_approval") {
        toast(tr("当前会话正在执行中，请先停止后再回滚", "Stop the active turn before rolling back"), "warn");
        return;
      }
      const list = sessionDetail?.messages || [];
      const idx = list.findIndex((m) => m?.id === msg.id);
      const cleanMode = mode === "before" ? "before" : "after";
      const droppedCount = idx >= 0 ? Math.max(0, list.length - (cleanMode === "before" ? idx : idx + 1)) : 0;
      setRollbackInPlace(true);
      setRollbackTarget({
        item: curItem,
        msg,
        mode: cleanMode,
        droppedCount,
      });
    },
    [selectedWorkId, snapshot?.items, sessionDetail?.messages, toast, tr]
  );

  const handleConsumeRollbackPrefill = useCallback(() => {
    setRollbackPrefill(null);
  }, []);

  const handleConfirmRollback = async () => {
    if (!rollbackTarget || rollbackBusy) return;
    const { item, msg, mode } = rollbackTarget;
    setRollbackBusy(true);
    try {
      const res = await api(`/api/managed/${encodeURIComponent(item.work_id)}/rollback`, {
        method: "POST",
        body: JSON.stringify({
          message_id: msg.id,
          turn_id: msg.turn_id || "",
          mode,
          in_place: rollbackInPlace,
        }),
      });
      setRollbackTarget(null);
      await refreshSnapshot();
      const nextWorkId = res?.new_work_id || item.work_id;
      if (nextWorkId) {
        await handleSelectWork(nextWorkId);
      }
      if (res?.prefill_text) {
        setRollbackPrefill({ workId: nextWorkId, text: res.prefill_text, tick: Date.now() });
      } else {
        setRollbackPrefill(null);
      }
      toast(
        tr(
          `已回滚${rollbackInPlace ? "" : "并新建分叉卡"}（本地文件未改动）`,
          `Rolled back${rollbackInPlace ? "" : " to new branch"} (local files untouched)`
        ),
        "ok"
      );
    } catch (err) {
      toast(tr(`回滚失败: ${err.message}`, `Rollback failed: ${err.message}`), "warn");
    } finally {
      setRollbackBusy(false);
    }
  };

  useEffect(() => {
    return () => {
      Object.values(handoffTimersRef.current).forEach((t) => clearInterval(t));
      handoffTimersRef.current = {};
    };
  }, []);

  const pollHandoffJob = useCallback(
    (workId, jobId) => {
      if (handoffTimersRef.current[jobId]) {
        clearInterval(handoffTimersRef.current[jobId]);
      }
      const timer = setInterval(async () => {
        try {
          const res = await api(`/api/handoff/jobs/${encodeURIComponent(jobId)}`);
          const job = res?.job;
          if (!job) return;
          setHandoffJobs((prev) => ({ ...prev, [workId]: job }));
          if (job.status === "done") {
            clearInterval(timer);
            delete handoffTimersRef.current[jobId];
            await refreshSnapshot();
            if (selectedWorkIdRef.current === workId && job.new_work_id) {
              await handleSelectWork(job.new_work_id);
            }
            const srcEng = String(job.source_engine || "").toLowerCase();
            const tgtEng = String(job.target_engine || "").toLowerCase();
            const isCross = Boolean(srcEng && tgtEng && srcEng !== tgtEng);
            const fbSuffix = job.fallback_used ? "（本地历史兜底）" : "";
            const doneMsg = isCross
              ? `已从 ${engineDisplayName(srcEng)} 切换至 ${engineDisplayName(tgtEng)} 接棒${fbSuffix}`
              : `交接完成，已开启新会话「${job.new_title || "新对话"}」${fbSuffix}`;
            toast(doneMsg, "", {
              duration: 7000,
              onClick: job.new_work_id ? () => handleSelectWork(job.new_work_id) : undefined,
            });
          } else if (job.status === "error") {
            clearInterval(timer);
            delete handoffTimersRef.current[jobId];
            toast(`交接未完成：${job.error || "未知错误"}（原会话未受影响）`, "warn", { duration: 7000 });
          }
        } catch (_) {}
      }, 2000);
      handoffTimersRef.current[jobId] = timer;
    },
    [toast]
  );

  const handleStartHandoff = async (
    item,
    {
      nextFocus = "",
      hibernateOld = true,
      targetEngine = "",
      targetModel = "",
      targetEffort = "",
      targetSshHost,
      targetCwd = "",
      directFallback = false,
    } = {}
  ) => {
    if (!item?.work_id) return;
    try {
      const payload = {
        next_focus: nextFocus,
        hibernate_old: hibernateOld,
        target_engine: targetEngine,
        target_model: targetModel,
        target_effort: targetEffort,
        direct_fallback: Boolean(directFallback),
      };
      if (targetSshHost !== undefined) {
        payload.target_ssh_host = targetSshHost;
      }
      if (targetCwd) {
        payload.target_cwd = targetCwd;
      }
      const res = await api(`/api/managed/${encodeURIComponent(item.work_id)}/handoff`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      const job = res?.job;
      setHandoffModalState(null);
      if (job?.job_id) {
        setHandoffJobs((prev) => ({ ...prev, [item.work_id]: job }));
        pollHandoffJob(item.work_id, job.job_id);
      }
      const srcEng = String(item.source_type || "agy").toLowerCase();
      const tgtEng = String(targetEngine || srcEng).toLowerCase();
      const srcHost = String(item.ssh_host || "").trim();
      const tgtHost = targetSshHost !== undefined ? String(targetSshHost || "").trim() : srcHost;
      if (tgtHost !== srcHost) {
        toast(
          `已启动跨环境交接：正从 ${srcHost || "本机"} 迁移至 ${tgtHost || "本机"} 接棒…`,
          "",
          { duration: 5000 }
        );
      } else if (tgtEng !== srcEng) {
        toast(
          `已启动跨引擎切换：正从 ${engineDisplayName(srcEng)} 切至 ${engineDisplayName(tgtEng)} 接棒…`,
          "",
          { duration: 5000 }
        );
      } else {
        toast(`已启动标准交接：正在请「${item.title}」整理交接文档…`, "", { duration: 5000 });
      }
    } catch (err) {
      toast(`启动交接失败: ${err.message}`, "warn");
    }
  };

  const handleDeletePermanent = async (item) => {
    try {
      const eng = item.source_type || "agy";
      await api(`/api/sessions/${encodeURIComponent(item.work_id)}?engine=${encodeURIComponent(eng)}`, { method: "DELETE" });
      setSelectedWorkId(null);
      setSessionDetail(null);
      await refreshSnapshot();
 toast("已永久删除该会话");
    } catch (err) {
      toast(`永久删除失败: ${err.message}`, "warn");
    }
  };

  const handleResolvePermission = async (workId, permId, optionId = "", answers = null) => {
    try {
      const payload = { perm_id: permId, option_id: optionId || "" };
      if (answers && typeof answers === "object") payload.answers = answers;
      await api(`/api/managed/${encodeURIComponent(workId)}/permission`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
 toast(answers ? "已提交选择": "已提交权限决定");
    } catch (err) {
      toast(`提交失败: ${err.message}`, "warn");
    }
  };

  const handlePatchMemory = async (workId, patch) => {
    try {
      await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      if (["paused", "archived", "done"].includes(patch?.user_stage)) {
        const cur = (snapshot?.items || []).find((x) => x.work_id === workId);
        const isAgent = cur && cur.source_type !== "manual";
        const isRunning = cur?.state === "running" || cur?.worker?.status === "running";
        const isAlreadyHibernated = cur?.state === "hibernated" && !cur?.worker?.connected;
        if (isAgent && !isRunning && !isAlreadyHibernated) {
          await api(`/api/managed/${encodeURIComponent(workId)}/hibernate`, { method: "POST" }).catch(() => {});
        }
      }
      await refreshSnapshot();
      if (selectedWorkIdRef.current === workId) await fetchSessionMessages(workId);
    } catch (err) {
      toast(`保存失败: ${err.message}`, "warn");
    }
  };

  const serializeIdeaImages = (imgs) =>
    (imgs || []).map((i) => ({
      mime_type: i.mime_type || "image/png",
      data: i.base64 || i.data || "",
      url: i.url || "",
      name: i.name || "",
    }));

  const serializeIdeaFiles = (files) =>
    (files || [])
      .filter((f) => f && f.url)
      .map((f) => ({
        id: f.id || "",
        kind: "file",
        name: f.name || "",
        url: f.url || "",
        mime_type: f.mime_type || "",
        size: Number(f.size || 0),
      }));

  const formatAttachmentSummary = (imgCount, fileCount) => {
    const parts = [];
    if (imgCount > 0) parts.push(`${imgCount} 张图`);
    if (fileCount > 0) parts.push(`${fileCount} 个文件`);
    return parts.join("、");
  };

  const handleAddIdea = async (workId, text, images = [], files = []) => {
    const clean = (text || "").trim();
    const imgPayload = serializeIdeaImages(images);
    const filePayload = serializeIdeaFiles(files);
    if (!clean && imgPayload.length === 0 && filePayload.length === 0) return false;
    try {
      const res = await api(`/api/managed/${encodeURIComponent(workId)}/ideas`, {
        method: "POST",
        body: JSON.stringify({ text: clean, status: "draft", images: imgPayload, files: filePayload }),
      });
      await refreshSnapshot();
      const attSummary = formatAttachmentSummary(imgPayload.length, filePayload.length);
      if (imgPayload.length > 0 && !(res?.idea?.images?.length)) {
 toast("文字已存草稿，但后台(3722)尚未重启，带图草稿需重启后生效", "warn");
      } else if (filePayload.length > 0 && !(res?.idea?.files?.length)) {
 toast("文字已存草稿，但后台(3722)尚未重启，带文件草稿需重启后生效", "warn");
      } else {
 toast(attSummary ? `已存为草稿（含 ${attSummary}）`: "已存为草稿");
      }
      return true;
    } catch (err) {
      if (imgPayload.length > 0 || filePayload.length > 0) {
        toast(`存草稿失败: ${err.message}`, "warn");
      } else {
        toast(`存草稿失败: ${err.message}`, "warn");
      }
      return false;
    }
  };

  const handlePopDraft = async (workId, idea, existingInput = "", existingImages = [], existingFiles = []) => {
    const prev = (existingInput || "").trim();
    const prevImgs = serializeIdeaImages(existingImages);
    const prevFiles = serializeIdeaFiles(existingFiles);
    if ((prev && prev !== (idea.text || "").trim()) || prevImgs.length > 0 || prevFiles.length > 0) {
      await api(`/api/managed/${encodeURIComponent(workId)}/ideas`, {
        method: "POST",
        body: JSON.stringify({ text: prev, status: "draft", images: prevImgs, files: prevFiles }),
      }).catch(() => {});
    }
    await api(`/api/managed/${encodeURIComponent(workId)}/ideas/${encodeURIComponent(idea.id)}`, { method: "DELETE" });
    await refreshSnapshot();
    const restoredImages = (idea.images || []).map((img, idx) => ({
      id: `draft-img-${Date.now()}-${idx}`,
      name: img.name || `图片${idx + 1}`,
      mime_type: img.mime_type || "image/png",
      url: img.url || "",
      dataUrl: appUrl(img.url || ""),
      base64: "",
    }));
    const restoredFiles = (idea.files || []).map((f, idx) => ({
      id: f.id || `draft-file-${Date.now()}-${idx}`,
      kind: "file",
      name: f.name || `文件${idx + 1}`,
      url: f.url || "",
      mime_type: f.mime_type || "",
      size: Number(f.size || 0),
    }));
    return { text: idea.text || "", images: restoredImages, files: restoredFiles };
  };

  const handleQueuePrompt = async (workId, text, images = [], files = []) => {
    const clean = (text || "").trim();
    const imgPayload = serializeIdeaImages(images);
    const filePayload = serializeIdeaFiles(files);
    if (!clean && imgPayload.length === 0 && filePayload.length === 0) return false;
    await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
      method: "PATCH",
      body: JSON.stringify({ auto_queue_ideas: true }),
    }).catch(() => {});
    try {
      const res = await api(`/api/managed/${encodeURIComponent(workId)}/ideas`, {
        method: "POST",
        body: JSON.stringify({ text: clean, status: "ready", images: imgPayload, files: filePayload }),
      });
      await refreshSnapshot();
      const attSummary = formatAttachmentSummary(imgPayload.length, filePayload.length);
      if (imgPayload.length > 0 && !(res?.idea?.images?.length)) {
 toast("文字已排队，但后台(3722)尚未重启，带图排队需重启后生效", "warn");
      } else if (filePayload.length > 0 && !(res?.idea?.files?.length)) {
 toast("文字已排队，但后台(3722)尚未重启，带文件排队需重启后生效", "warn");
      } else {
 toast(attSummary ? `已排队（含 ${attSummary}），本轮跑完自动发`: "已排队，本轮跑完自动发");
      }
      return true;
    } catch (err) {
      toast(`排队失败: ${err.message}`, "warn");
      return false;
    }
  };

  const handlePushDraftToQueue = async (workId, ideaId) => {
    await api(`/api/managed/${encodeURIComponent(workId)}/memory`, {
      method: "PATCH",
      body: JSON.stringify({ auto_queue_ideas: true }),
    }).catch(() => {});
    await api(`/api/managed/${encodeURIComponent(workId)}/ideas/${encodeURIComponent(ideaId)}`, {
      method: "PATCH",
      body: JSON.stringify({ status: "ready" }),
    });
    await refreshSnapshot();
 toast("已排入队列，本轮跑完自动发");
  };

  const handleRecallQueued = async (workId, ideaId) => {
    await api(`/api/managed/${encodeURIComponent(workId)}/ideas/${encodeURIComponent(ideaId)}`, {
      method: "PATCH",
      body: JSON.stringify({ status: "draft" }),
    });
    await refreshSnapshot();
    toast("↩ 已撤回为草稿");
  };

  const handleSteerQueuedIdea = async (workId, ideaId) => {
    if (!workId || !ideaId) return;
    try {
      const res = await api(`/api/managed/${encodeURIComponent(workId)}/steer`, {
        method: "POST",
        body: JSON.stringify({ idea_id: ideaId }),
      });
      await refreshSnapshot();
      if (selectedWorkIdRef.current === workId) {
        fetchSessionMessages(workId, { quiet: true });
      }
      const mode = res?.delivery_mode;
      if (mode === "sent") {
        toast("已立即发送", "ok");
      } else if (mode === "queued_interrupt") {
        toast("⚡ 正在打断当前轮次并插话…", "info");
      } else {
        toast("⚡ 已插话到当前轮次", "ok");
      }
    } catch (err) {
      const msg = String(err?.message || "");
      if (msg.includes("404") || msg.includes("Not Found") || msg.includes("405")) {
        toast("后台(3722)尚未重启，重启后即可使用工作卡插话", "warn");
      } else {
        toast(`插话失败: ${msg}`, "warn");
      }
    }
  };

  const handleDeleteIdea = async (workId, ideaId) => {
    await api(`/api/managed/${encodeURIComponent(workId)}/ideas/${encodeURIComponent(ideaId)}`, { method: "DELETE" });
    await refreshSnapshot();
  };

  const handleConvertManualToAgent = (item) => {
    if (!item) return;
    const mem = item.memory || {};
    const drafts = (mem.ideas || []).filter((x) => x.status === "draft" || x.status === "ready");
    const promptParts = [];
    if (mem.current_status_note) promptParts.push(`背景/现状：${mem.current_status_note}`);
    if (mem.recap_paragraph) promptParts.push(`前情：${mem.recap_paragraph}`);
    else if (mem.recap_one_line) promptParts.push(`前情：${mem.recap_one_line}`);
    if (mem.suggested_next) promptParts.push(`计划下一步：${mem.suggested_next}`);
    if (drafts.length > 0 && promptParts.length === 0) {
      promptParts.push(drafts[0].text);
    }
    setNewModal({
      open: true,
      tab: "fresh",
      prefill: {
        title: item.title || "",
        project: item.project || "",
        cwd: item.cwd || "",
        prompt: promptParts.join("\n\n"),
        convertManualItem: item,
      },
    });
  };

  const handleToggleTheme = () => {
    const next = theme === "light" ? "dark" : "light";
    setTheme(next);
    document.documentElement.setAttribute("data-theme", next);
    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) metaTheme.setAttribute("content", next === "light" ? "#f5f2eb" : "#0b0e13");
    try { localStorage.setItem("zl_theme", next); } catch (_) {}
    api("/api/preferences", { method: "PATCH", body: JSON.stringify({ theme: next }) }).catch(() => {});
  };

  const handleToggleSound = () => {
    const next = !soundEnabled;
    setSoundEnabled(next);
    api("/api/preferences", { method: "PATCH", body: JSON.stringify({ sound_enabled: next }) }).catch(() => {});
    if (next) playBellChime(true);
  };

  const handleChangeAgenticModel = async (val) => {
    setAgenticModel(val);
    try {
      await api("/api/preferences", { method: "PATCH", body: JSON.stringify({ agentic_model: val }) });
      const lbl = getBrandAssets(undercoverRef.current).name;
 toast(val ? `${lbl}总结模型已切换为 ${val}`: `${lbl}总结模型已恢复默认`);
    } catch (err) {
      toast(`切换失败: ${err.message}`, "warn");
    }
  };

  const refreshSshHosts = useCallback(async () => {
    try {
      const res = await api("/api/ssh/hosts");
      if (Array.isArray(res?.hosts)) setSshHosts(res.hosts);
      return res?.hosts || [];
    } catch (_) {
      return [];
    }
  }, []);

  const refreshEngineSettings = useCallback(async (forceProbe = false) => {
    setEngineSettingsLoading(true);
    try {
      const res = await api(`/api/engines/settings?probe=${forceProbe ? "1" : "0"}`);
      if (res && typeof res === "object") {
        if (res.engines) setEngineSettings(res.engines);
        if (res.diagnostics) setEngineDiagnostics(res.diagnostics);
      }
      return res;
    } catch (_) {
      return null;
    } finally {
      setEngineSettingsLoading(false);
    }
  }, []);

  const handleUpdateEngineSettings = useCallback(
    async (eng, patch) => {
      const cleanEng = String(eng || "").trim().toLowerCase();
      if (!cleanEng || !patch || typeof patch !== "object") return false;
      setEngineSettings((prev) => ({
        ...(prev || {}),
        [cleanEng]: {
          ...(prev?.[cleanEng] || {}),
          ...patch,
        },
      }));
      if (typeof patch.default_mode === "string" && patch.default_mode.trim()) {
        setDefaultModes((prev) => ({ ...(prev || {}), [cleanEng]: patch.default_mode.trim() }));
      }
      try {
        const res = await api("/api/engines/settings", {
          method: "PATCH",
          body: JSON.stringify({ [cleanEng]: patch }),
        });
        if (res?.engines) setEngineSettings(res.engines);
        if (res?.diagnostics) setEngineDiagnostics(res.diagnostics);
        return true;
      } catch (err) {
        toast(`保存引擎配置失败: ${err.message}`, "warn");
        refreshEngineSettings(false);
        return false;
      }
    },
    [refreshEngineSettings, toast]
  );

  const handleChangeDefaultMode = async (eng, modeVal) => {
    const cleanEng = String(eng || "").trim().toLowerCase();
    if (!cleanEng) return;
    setDefaultModes((prev) => {
      const next = { ...(prev || {}) };
      if (modeVal) next[cleanEng] = modeVal;
      else delete next[cleanEng];
      return next;
    });
    try {
      const res = await api("/api/preferences", {
        method: "PATCH",
        body: JSON.stringify({ default_modes: { [cleanEng]: modeVal } }),
      });
      if (res?.default_modes && typeof res.default_modes === "object") {
        setDefaultModes(res.default_modes);
      }
      toast(tr("新建会话默认权限已保存", "Default permission mode saved"));
    } catch (err) {
      toast(`保存失败: ${err.message}`, "warn");
    }
  };

  const handleReloadUi = async () => {
    setReloadingUi(true);
    try {
      const res = await api("/api/ui/reload", { method: "POST" });
      if (selectedWorkIdRef.current) sessionStorage.setItem("zl_reopen_work", selectedWorkIdRef.current);
      if (res && res.reloading) {
        const oldPid = res.old_pid;
        for (let i = 0; i < 32; i++) {
          await new Promise((r) => setTimeout(r, 250));
          try {
            const h = await fetch(appUrl("/api/health"), { cache: "no-store" });
            if (h.ok) {
              const info = await h.json();
              if (!oldPid || info.ui_pid !== oldPid) {
                window.location.reload();
                return;
              }
            }
          } catch (_) {}
        }
      }
      window.location.reload();
    } catch (err) {
      toast(err.message || "重新加载失败", "warn");
      setReloadingUi(false);
    }
  };

  const handleLogout = async () => {
    clearCachedSnapshot();
    sessionCacheRef.current.clear();
    prefetchInFlightRef.current.clear();
    try {
      await fetch(appUrl("/api/auth/logout"), { method: "POST" });
    } catch (_) {}
    window.location.href = appUrl("login");
  };

  const handleCopyText = useCallback(
    async (txt) => {
      try {
        await navigator.clipboard.writeText(txt);
 toast("已复制到剪贴板");
      } catch (_) {
        toast("复制失败", "warn");
      }
    },
    [toast]
  );

  const openResultViewer = useCallback((path, comparePath = "", extraPaths = []) => {
    const clean = String(path || "").trim();
    if (!clean) return;
    setResultViewer({
      open: true,
      path: clean,
      comparePath: String(comparePath || "").trim(),
      extraPaths: Array.isArray(extraPaths) ? extraPaths : [],
    });
  }, []);

  const openLocalSystem = useCallback(
    async (url, reveal) => {
      try {
        const res = await api("/api/local/open", {
          method: "POST",
          body: JSON.stringify({ url, reveal }),
        });
        const loc = res.line ? `${res.name}:${res.line}` : res.name;
        if (res.action === "remote_copy") {
          try {
            await navigator.clipboard.writeText(res.path || url);
          } catch (_) {}
 toast(`远程模式：已复制路径 ${res.name}`);
        } else if (res.action === "browser") toast(`已在浏览器打开 ${res.name}`);
 else if (res.action === "vscode") toast(`已在 VS Code 打开 ${loc}`);
 else if (res.action === "explorer") toast(`已在资源管理器定位 ${res.name}`);
 else toast(`已打开 ${loc}`);
      } catch (err) {
        toast(`无法打开链接：${err.message}`, "warn");
      }
    },
    [toast]
  );

  const handleLocalLink = useCallback(
    async (url, reveal) => {
      // On mobile or remote access, open the built-in Graphics/Media/Gallery Viewer directly!
      if (remoteMode || isMobile) {
        openResultViewer(url);
        return;
      }
      await openLocalSystem(url, reveal);
    },
    [remoteMode, isMobile, openResultViewer, openLocalSystem]
  );

  const handleOpenHandoff = useCallback((it, opts = {}) => {
    setHandoffModalState(
      it
        ? {
            item: it,
            targetEngine: opts?.targetEngine || "",
            directFallback: Boolean(opts?.directFallback),
          }
        : null
    );
  }, []);

  const handleOpenSettings = async () => {
    setSettingsOpen(true);
    try {
      const h = await api("/api/health");
      setHealthInfo(h);
    } catch (_) {}
  };

  // --- Long-Term Style Memory & Prediction Handlers ---
  const handleOpenStyleMirror = async () => {
    setStyleOpen(true);
    try {
      const full = await api("/api/style");
      setStyleData(full);
      setPredictionsState({
        predictions: full.predictions || {},
        predicting_ids: full.predicting_ids || [],
        learning: Boolean(full.learning),
        learn_status: full.learn_status || "",
        profile_version: full.profile?.version || 0,
      });
    } catch (err) {
      toast(`加载思维镜像失败: ${err.message}`, "warn");
    }
  };

  const handleTriggerStyleLearn = async (forceFull = false) => {
    try {
      const full = await api("/api/style/learn", { method: "POST", body: JSON.stringify({ force_full: forceFull }) });
      setStyleData(full);
      setPredictionsState((prev) => ({ ...prev, learning: Boolean(full.learning), learn_status: full.learn_status || "" }));
 toast(forceFull ? "已开始分批全量重学所有会话（不截断）…": "已开始分批增量提炼与复盘…");
    } catch (err) {
      toast(`触发学习失败: ${err.message}`, "warn");
    }
  };

  const handleTriggerStyleRollup = async () => {
    try {
      const full = await api("/api/style/rollup", { method: "POST" });
      setStyleData(full);
      setPredictionsState((prev) => ({ ...prev, learning: Boolean(full.learning), learn_status: full.learn_status || "" }));
 toast("已启动跨会话深度总复盘与规则归并…");
    } catch (err) {
      toast(`触发深度复盘失败: ${err.message}`, "warn");
    }
  };

  const handleRestoreStyleRule = async (ruleId) => {
    try {
      const res = await api(`/api/style/rules/${encodeURIComponent(ruleId)}/restore`, { method: "POST" });
      if (res?.style) setStyleData(res.style);
 toast("已从归档恢复该风格规则");
    } catch (err) {
      toast(`恢复失败: ${err.message}`, "warn");
    }
  };

  const handleSaveStyleConfig = async (patch) => {
    try {
      const full = await api("/api/style/config", { method: "PATCH", body: JSON.stringify(patch) });
      setStyleData(full);
 toast("长效风格设置已保存");
    } catch (err) {
      toast(`保存失败: ${err.message}`, "warn");
    }
  };

  const handleSaveStyleSummary = async (payload) => {
    const body = typeof payload === "string" ? { text: payload } : (payload || {});
    try {
      const full = await api("/api/style/summary", { method: "PATCH", body: JSON.stringify(body) });
      setStyleData(full);
      if (body.text !== undefined) {
 toast(full?.profile?.identity_summary_locked ? "已保存并锁定总体风格（自动复盘不再覆写）": "风格总览已更新");
      } else {
 toast(full?.profile?.identity_summary_locked ? "已锁定总体办事风格": "已解锁总体风格（总复盘仅高门槛微调）");
      }
    } catch (err) {
      toast(`保存失败: ${err.message}`, "warn");
    }
  };

  const handleAddStyleRule = async (payload) => {
    try {
      const res = await api("/api/style/rules", { method: "POST", body: JSON.stringify(payload) });
      if (res?.style) setStyleData(res.style);
 toast("已写入风格铁律");
    } catch (err) {
      toast(`添加失败: ${err.message}`, "warn");
    }
  };

  const handleUpdateStyleRule = async (ruleId, patch) => {
    try {
      const res = await api(`/api/style/rules/${encodeURIComponent(ruleId)}`, { method: "PATCH", body: JSON.stringify(patch) });
      if (res?.style) setStyleData(res.style);
    } catch (err) {
      toast(`更新失败: ${err.message}`, "warn");
    }
  };

  const handleDeleteStyleRule = async (ruleId) => {
    try {
      const res = await api(`/api/style/rules/${encodeURIComponent(ruleId)}`, { method: "DELETE" });
      if (res?.style) setStyleData(res.style);
      toast("已删除该风格规则");
    } catch (err) {
      toast(`删除失败: ${err.message}`, "warn");
    }
  };

  const handleDeleteStyleExemplar = async (exId) => {
    try {
      const res = await api(`/api/style/exemplars/${encodeURIComponent(exId)}`, { method: "DELETE" });
      if (res?.style) setStyleData(res.style);
    } catch (err) {
      toast(`删除失败: ${err.message}`, "warn");
    }
  };

  const handleRefreshPrediction = async (workId) => {
    try {
      const ps = await api(`/api/style/predict/${encodeURIComponent(workId)}`, { method: "POST" });
      setPredictionsState(ps);
    } catch (_) {}
  };

  const handleStyleFeedback = (workId, payload) => {
    // Optimistically hide current prediction card immediately for zero-lag UX
    setPredictionsState((prev) => {
      const cur = prev.predictions?.[workId];
      if (!cur) return prev;
      return {
        ...prev,
        predictions: {
          ...prev.predictions,
          [workId]: { ...cur, status: payload.outcome === "dismissed" ? "dismissed" : "used" },
        },
      };
    });
    api("/api/style/feedback", {
      method: "POST",
      body: JSON.stringify({ work_id: workId, ...payload }),
    })
      .then((res) => {
        if (res?.predictions) setPredictionsState(res.predictions);
      })
      .catch(() => {});
  };

  const handleOpenPersona = async () => {
    setPersonaOpen(true);
    try {
      const res = await api("/api/persona");
      setPersonaData(res);
    } catch (err) {
      toast(`加载回复风格失败: ${err.message}`, "warn");
    }
  };

  const handleSavePersona = async (payload) => {
    try {
      const res = await api("/api/persona", { method: "PUT", body: JSON.stringify(payload) });
      setPersonaData(res);
 toast("回复风格已保存并生效");
    } catch (err) {
      toast(`保存失败: ${err.message}`, "warn");
    }
  };

  const handleResetPersona = async () => {
    try {
      const res = await api("/api/persona/reset", { method: "POST" });
      setPersonaData(res);
      toast("已恢复默认回复风格");
    } catch (err) {
      toast(`重置失败: ${err.message}`, "warn");
    }
  };

  const handleOpenUsage = async () => {
    setUsageOpen(true);
    if (!usageData) {
      setUsageLoading(true);
      try {
        const u = await api("/api/usage");
        setUsageData(u);
      } catch (err) {
        toast(`读取用量失败: ${err.message}`, "warn");
      } finally {
        setUsageLoading(false);
      }
    }
  };

  const handleRefreshUsage = async () => {
    setUsageLoading(true);
    try {
      const u = await api("/api/usage/refresh", { method: "POST" });
      setUsageData(u);
      if (u?.cooldown_remaining_sec) {
        toast(`刚刷新过，${u.cooldown_remaining_sec} 秒后再试`);
      } else {
 toast("用量数据已刷新");
      }
    } catch (err) {
      toast(`刷新用量失败: ${err.message}`, "warn");
    } finally {
      setUsageLoading(false);
    }
  };

  const handleArmDrain = async () => {
    try {
      const dr = await api("/api/daemon/drain/arm", {
        method: "POST",
        body: JSON.stringify({ quiet_window_sec: 12 }),
      });
      prevDrainActiveRef.current = Boolean(dr?.armed || dr?.phase === "restarting");
      setDrainState(dr);
      if (dr?.busy_count > 0 || dr?.queued_count > 0) {
 toast(`已预约空闲重启：等当前 ${dr.busy_count} 个运行中任务结束自动重启 3722`);
      } else {
 toast("已预约空闲重启：12 秒内无新任务即自动重启 3722");
      }
    } catch (err) {
      toast(`预约重启失败: ${err.message}`, "warn");
    }
  };

  const handleCancelDrain = async () => {
    try {
      const dr = await api("/api/daemon/drain/cancel", { method: "POST" });
      prevDrainActiveRef.current = Boolean(dr?.armed || dr?.phase === "restarting");
      setDrainState(dr);
      toast("已取消预约空闲重启");
    } catch (err) {
      toast(`取消预约失败: ${err.message}`, "warn");
    }
  };

  const handleStopDaemon = async () => {
    if (!window.confirm("确定要关闭底层 Swarm Daemon (3722) 吗？所有正在运行的托管 agy/Codex 线程也会随之休眠。")) return;
    try {
      await api("/daemon/shutdown", { method: "POST" });
      toast("已关闭底层 Swarm Daemon");
      setSettingsOpen(false);
    } catch (err) {
      toast(`关闭失败: ${err.message}`, "warn");
    }
  };

  const appVersion = String(
    healthInfo?.release_version || (healthInfo?.version ? `v${healthInfo.version}` : "")
  ).trim();

  const updateAvailable = Boolean(otaStatus?.update_available);

  const dismissRelayNotice = useCallback((noticeObj) => {
    const key = String(noticeObj?.id || noticeObj?.target_version || "").trim();
    if (!key) return;
    setDismissedNoticeKey(key);
    try {
      localStorage.setItem("zl_dismissed_relay_notice_v1", key);
    } catch (_) {}
  }, []);

  const handleDelegateOtaToAssistant = useCallback(
    async (opts = {}) => {
      if (otaDelegating) return;
      setOtaDelegating(true);
      try {
        const res = await api("/api/update/delegate-assistant", {
          method: "POST",
          body: JSON.stringify({
            target_version: opts?.targetVersion || otaStatus?.remote?.version || relayNotice?.target_version || "",
            notes: opts?.notes || otaStatus?.remote?.notes || relayNotice?.body || "",
          }),
        });
        if (res?.chat) {
          lastChatMsgsSigRef.current = "";
          applyChatState(res.chat);
        }
        setSettingsOpen(false);
        if (relayNotice && relayNotice.kind === "ota_recommend") {
          dismissRelayNotice(relayNotice);
        }
        if (isMobile) {
          setJumpAssistantSeq((s) => s + 1);
        } else {
          setSelectedWorkId(null);
          setSessionDetail(null);
          setActiveExternalCollab(null);
          setChatOpen(true);
        }
        toast(
          tr(
            "已交给常驻助理检查本机改动并规划安全更新",
            "Delegated update check & safe upgrade to your resident assistant"
          ),
          "info"
        );
      } catch (err) {
        toast(
          tr(`交给助理更新失败：${err.message}`, `Failed to delegate update: ${err.message}`),
          "warn"
        );
      } finally {
        setOtaDelegating(false);
      }
    },
    [otaDelegating, otaStatus, relayNotice, applyChatState, dismissRelayNotice, isMobile, toast, tr]
  );

  const visibleRelayNotice = useMemo(() => {
    if (!relayNotice || typeof relayNotice !== "object") return null;
    const key = String(relayNotice.id || relayNotice.target_version || "").trim();
    if (key && dismissedNoticeKey === key) return null;
    if (relayNotice.expires_at) {
      const exp = Date.parse(relayNotice.expires_at);
      if (Number.isFinite(exp) && Date.now() >= exp) return null;
    }
    if (relayNotice.kind === "ota_recommend") {
      const curVer = String(otaStatus?.current?.version || appVersion || "").trim();
      const curSha = String(otaStatus?.current?.bundle_sha256 || "").trim().toLowerCase();
      const targetVer = String(relayNotice.target_version || "").trim();
      const targetSha = String(relayNotice.bundle_sha256 || "").trim().toLowerCase();
      if (targetSha && curSha && targetSha === curSha) return null;
      if (targetVer && curVer && targetVer === curVer) return null;
      if (otaStatus && otaStatus.update_available === false && otaStatus.remote?.version === targetVer) return null;
    }
    return relayNotice;
  }, [relayNotice, dismissedNoticeKey, otaStatus, appVersion]);

  const sharedProps = {
    snapshot,
    connected,
    remoteMode,
    appVersion,
    pluginToolbarItems: [],
    syncText,
    soundEnabled,
    theme,
    undercover,
    onToggleUndercover: handleToggleUndercover,
    agenticModel,
    reloadingUi,
    onToggleSound: handleToggleSound,
    onTestSound: () => playBellChime(true),
    browserNotifPerm,
    browserNotifEnabled,
    onRequestBrowserNotif: handleToggleBrowserNotif,
    onToggleTheme: handleToggleTheme,
    onChangeAgenticModel: handleChangeAgenticModel,
    onReloadUi: handleReloadUi,
    onLogout: handleLogout,
    onOpenNewModal: (tab = "fresh", prefill = null) => setNewModal({ open: true, tab, prefill }),
    onNewInSameCwd: (it) => {
      if (!it?.cwd) return;
      const entries = getSnapshotEngines(snapshot);
      const src = String(it.source_type || "agy").trim().toLowerCase();
      const matched = entries.find((e) => e.id === src);
      const eng = matched ? matched.id : "agy";
      setNewModal({
        open: true,
        tab: "fresh",
        prefill: {
          cwd: it.cwd,
          ssh_host: it.ssh_host || "",
          project: it.project || "",
          engine: eng,
          model: it.model || "",
          mode: it.mode || matched?.default_mode || "auto",
          reasoning_effort: it.reasoning_effort || "",
          sameCwdFrom: it.title || it.cwd,
        },
      });
    },
    refreshSnapshot,
    onOpenManualModal: () => setManualOpen(true),
    onConvertManualToAgent: handleConvertManualToAgent,
    onOpenSettings: handleOpenSettings,
    onOpenStyleMirror: handleOpenStyleMirror,
    onOpenA2A: () => {
      setA2AInitialThreadId("");
      setA2AOpen(true);
      refreshA2A(true, true);
    },
    a2aConfigured: Boolean(a2aState?.configured),
    a2aUnreadCount,
    jumpAssistantSeq,
    onOpenPersona: handleOpenPersona,
    onOpenAssistantGuest: () => setAssistantGuestOpen(true),
    usageData,
    onOpenUsage: handleOpenUsage,
    drainState,
    onArmDrain: handleArmDrain,
    onCancelDrain: handleCancelDrain,
    watchers,
    onCancelWatcher: handleCancelWatcher,
    routinesState,
    onOpenRoutines: () => setRoutinesOpen(true),
    brandConfig,
    assistantEngineCfg,
    onChangeAssistantEngine: handleChangeAssistantEngine,
    opencodeModels: mergedOpenCodeModels,
    opencodeModelsLoading,
    onRefreshOpenCodeModels: refreshOpenCodeModels,
    predictionsState,
    onRefreshPrediction: handleRefreshPrediction,
    onStyleFeedback: handleStyleFeedback,
    selectedWorkId,
    sessionDetail,
    loadingOlderMessages,
    onLoadOlderMessages: handleLoadOlderMessages,
    onSelectWork: handleSelectWork,
    onPrefetchWork: handlePrefetchWork,
    onCloseWork: () => {
      setSelectedWorkId(null);
      setSessionDetail(null);
      loadedLimitRef.current = { workId: null, limit: 16 };
      setLoadingOlderMessages(false);
    },
    onSendPrompt: handleSendPrompt,
    onWake: handleWake,
    onCancel: handleCancel,
    onHibernate: handleHibernate,
    forkingWorkId,
    onForkManaged: handleForkManaged,
    handoffJobs,
    onOpenHandoff: handleOpenHandoff,
    collabMap,
    joinedCollabRooms,
    chatgroupRooms,
    activeExternalCollab,
    onCloseExternalCollab: () => setActiveExternalCollab(null),
    onOpenCollab: (it) => setCollabModalItem(it || null),
    onOpenChatgroupRoom: (room) => {
      if (!room?.token) return;
      window.location.href = appUrl(`?chatgroup=${encodeURIComponent(room.token)}`);
    },
    onOpenJoinedCollab: (room) => {
      if (!room?.token) return;
      setSelectedWorkId(null);
      setSessionDetail(null);
      setChatOpen(false);
      setActiveExternalCollab(room);
    },
    onRemoveJoinedCollab: async (token) => {
      try {
        await api(`/api/collab/joined/${encodeURIComponent(token)}`, { method: "DELETE" });
        setJoinedCollabRooms((prev) => prev.filter((r) => r.token !== token));
        toast("已从工作区移出该外部协作卡片", "ok");
      } catch (err) {
        toast(`移出失败: ${err.message}`, "warn");
      }
    },
    onRemoveManaged: handleRemoveManaged,
    onDeletePermanent: handleDeletePermanent,
    onResolvePermission: handleResolvePermission,
    onPatchMemory: handlePatchMemory,
    onAddIdea: handleAddIdea,
    onPopDraft: handlePopDraft,
    onQueuePrompt: handleQueuePrompt,
    onPushDraftToQueue: handlePushDraftToQueue,
    onRecallQueued: handleRecallQueued,
    onSteerQueuedIdea: handleSteerQueuedIdea,
    onDeleteIdea: handleDeleteIdea,
    onRequestRollback: handleRequestRollback,
    rollbackPrefill,
    onConsumeRollbackPrefill: handleConsumeRollbackPrefill,
    chatOpen,
    chatEpoch,
    chatMessages,
    chatBusy,
    chatQueue,
    chatUsage,
    chatStreaming,
    chatStatusDetail,
    chatPendingQuestion,
    onOpenChat: openChat,
    onOpenChatTab: loadChatHistory,
    onCloseChat: () => setChatOpen(false),
    onOpenVoiceCall: () => {
      const eff = assistantEngineCfg?.effective_engine || "agy";
      if (eff === "codex" || eff === "opencode") {
        toast(`当前助理使用 ${eff === "codex" ? "Codex" : "OpenCode"} 引擎，暂不支持语音通话`, "info");
        return;
      }
      loadChatHistory();
      setVoiceCallOpen(true);
    },
    onSendChat: handleSendChat,
    onAnswerChatQuestion: handleAnswerChatQuestion,
    onRemoveChatQueue: handleRemoveChatQueue,
    onSteerChatQueue: handleSteerChatQueue,
    onCancelChat: handleCancelChat,
    onUploadChatFile: handleUploadChatFile,
    onUploadSessionFile: handleUploadSessionFile,
    onRunBriefing: handleRunBriefing,
    onSlimChat: handleSlimChat,
    onClearChat: handleClearChat,
    onCopyText: handleCopyText,
    onLocalLink: handleLocalLink,
    onPreviewMedia: openResultViewer,
    otaStatus,
    updateAvailable,
    onDelegateOtaToAssistant: handleDelegateOtaToAssistant,
    toast,
  };

  sharedProps.pluginToolbarItems = pluginsSafeMode
    ? []
    : resolvePluginToolbarItems(loadedPlugins, sharedProps);

  if (pluginOnly.active) {
    return (
      <>
        <PluginOnlyView
          pluginId={pluginOnly.pluginId}
          rawId={pluginOnly.rawId}
          plugins={installedPlugins}
          loadedMap={loadedPluginMap}
          runtimeErrors={pluginRuntimeErrors}
          ready={pluginsReady}
          loading={pluginsLoading}
          safeMode={pluginsSafeMode}
          sharedProps={sharedProps}
          reportPluginError={reportPluginError}
          onRetry={() => refreshPlugins()}
        />
        {resultViewer?.open && (
          <ResultViewerModal
            viewer={resultViewer}
            remoteMode={remoteMode}
            onClose={() => setResultViewer({ open: false, path: "", comparePath: "", extraPaths: [] })}
            onCopyText={handleCopyText}
            onLocalSystemOpen={openLocalSystem}
          />
        )}
        <div className="toast-stack">
          {toasts.map((t) => (
            <div
              key={t.id}
              className={`toast ${t.kind} ${t.onClick ? "is-clickable" : ""}`}
              onClick={() => {
                if (t.onClick) {
                  t.onClick();
                  setToasts((prev) => prev.filter((x) => x.id !== t.id));
                }
              }}
            >
              <span className="ui-inline">
                <Icon
                  name={t.kind === "warn" ? "alert" : t.kind === "error" ? "x-circle" : "check-circle"}
                  size={14}
                />
                <span>{stripUiEmoji(t.msg)}</span>
              </span>
            </div>
          ))}
        </div>
      </>
    );
  }

  if (e2eeBlocked) {
    const targetUrl = e2eeBlocked.handoffUrl || E2EE_GITHUB_PAGES_URL;
    return (
      <div className="e2ee-gate-screen">
        <div className="e2ee-gate-card">
          <div className="e2ee-gate-head">
            <div className="e2ee-gate-badge">
              <Icon name="shield" size={14} />
              <span>{tr("本机已开启强制端到端全加密 (Strict E2EE)", "Strict End-to-End Encryption Active")}</span>
            </div>
            <h1>{tr("需要前往全加密前端", "Continue in Trusted E2EE Frontend")}</h1>
            <p className="muted-sm">
              {tr(
                "明文入口已由你的本机主动拦截，聊天记录与操作不会经过中继明文传输。你已完成当前门户/中继登录，点下方按钮将免密带入登录凭证跳转到公开可信的 GitHub 前端，仅需输入本机加密口令即可进入。",
                "Plaintext relay access is blocked by your local PC. Since you are already signed in here, click below to hand off your session to the verifiable GitHub Pages frontend—only your local E2EE passphrase is required."
              )}
            </p>
          </div>

          {e2eeBlocked.nodeId && (
            <div className="card-block subtle" style={{ fontSize: 12.5 }}>
              {tr("节点：", "Node: ")}<code>{e2eeBlocked.nodeId}</code>
              {e2eeBlocked.relayUrl ? (
                <>
                  {" · "}
                  {tr("中继：", "Relay: ")}<code>{e2eeBlocked.relayUrl}</code>
                </>
              ) : null}
            </div>
          )}

          {e2eeBlocked.error && (
            <div className="e2ee-gate-err">
              <Icon name="alert" size={14} />{" "}
              <span>
                {tr(
                  `当前中继暂未返回免密直达凭证（${e2eeBlocked.error}），可点下方按钮手动打开全加密前端，或在本机 127.0.0.1:3721 复制直达链接。`,
                  `Passwordless handoff unavailable (${e2eeBlocked.error}). You can still open the GitHub E2EE frontend below or copy a handoff link from 127.0.0.1:3721.`
                )}
              </span>
            </div>
          )}

          <button
            type="button"
            className="btn btn-primary e2ee-submit-btn"
            disabled={e2eeBlocked.loading}
            onClick={() => {
              window.location.href = targetUrl;
            }}
          >
            <Icon name="shield" size={14} />{" "}
            {e2eeBlocked.loading
              ? tr("正在准备免密直达凭证…", "Preparing passwordless handoff…")
              : e2eeBlocked.handoffUrl
              ? tr("一键免密前往 GitHub 全加密前端", "Open Trusted GitHub E2EE Frontend (Passwordless)")
              : tr("前往 GitHub 全加密前端", "Open GitHub E2EE Frontend")}
          </button>

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => window.location.reload()}
            >
              <Icon name="refresh" size={13} /> {tr("重新检测", "Retry")}
            </button>
            <button type="button" className="btn btn-xs btn-ghost" onClick={handleLogout}>
              <Icon name="logout" size={13} /> {tr("退出登录", "Sign Out")}
            </button>
          </div>
        </div>
      </div>
    );
  }

  const defaultShell = isMobile ? <MobileApp {...sharedProps} /> : <DesktopApp {...sharedProps} />;
  const CustomShell = !customUiSafeMode
    ? isMobile
      ? typeof customUiMod?.MobileShell === "function"
        ? customUiMod.MobileShell
        : null
      : typeof customUiMod?.DesktopShell === "function"
      ? customUiMod.DesktopShell
      : null
    : null;
  const pluginShellEntry =
    !CustomShell && !pluginsSafeMode
      ? loadedPlugins.find((entry) => {
          if (isMobile) {
            if (entry?.meta?.ui_target === "desktop_only") return false;
            return typeof entry?.mod?.MobileShell === "function";
          }
          return typeof entry?.mod?.DesktopShell === "function";
        }) || null
      : null;
  const PluginShellComp = pluginShellEntry
    ? isMobile
      ? pluginShellEntry.mod.MobileShell
      : pluginShellEntry.mod.DesktopShell
    : null;
  const CustomOverlay = !customUiSafeMode && typeof customUiMod?.Overlay === "function" ? customUiMod.Overlay : null;
  const activeCustomUiErr = customUiErrDismissed ? "" : customUiRenderErr || customUiLoadErr;

  return (
    <>
      <CustomUiErrorBanner
        error={activeCustomUiErr}
        onDismiss={() => setCustomUiErrDismissed(true)}
        onCopy={handleCopyText}
      />

      {activeExternalCollab && isMobile ? (
        <React.Suspense
          fallback={
            <p role="status" style={{ padding: 24, textAlign: "center" }}>
              {tr("正在载入协作 Session…", "Loading Collab Session…")}
            </p>
          }
        >
          <CollabRoomView
            token={activeExternalCollab.token}
            initialRoom={activeExternalCollab}
            onBack={() => setActiveExternalCollab(null)}
            onCopyText={handleCopyText}
          />
        </React.Suspense>
      ) : CustomShell ? (
        <CustomUiErrorBoundary
          resetKey={isMobile ? "m" : "d"}
          fallback={defaultShell}
          onError={(msg) => {
            setCustomUiRenderErr(msg);
            setCustomUiErrDismissed(false);
          }}
        >
          <CustomShell {...sharedProps} sdk={CUSTOM_UI_SDK} />
        </CustomUiErrorBoundary>
      ) : PluginShellComp && pluginShellEntry ? (
        <PluginErrorBoundary
          key={`plg-shell-${pluginShellEntry.meta.id}-${isMobile ? "m" : "d"}`}
          pluginId={pluginShellEntry.meta.id}
          resetKey={`${pluginShellEntry.versionKey}:${isMobile ? "m" : "d"}`}
          fallback={defaultShell}
          onError={reportPluginError}
        >
          <PluginShellComp {...sharedProps} sdk={pluginShellEntry.sdk} plugin={pluginShellEntry.meta} />
        </PluginErrorBoundary>
      ) : (
        defaultShell
      )}

      {activeExternalCollab &&
        !isMobile &&
        !selectedWorkId &&
        ((CustomShell && !customUiMod?.handlesExternalCollab) ||
          (PluginShellComp && !pluginShellEntry?.mod?.handlesExternalCollab)) && (
          <>
            <div className="drawer-backdrop" onClick={() => setActiveExternalCollab(null)} />
            <React.Suspense fallback={null}>
              <CollabRoomView
                token={activeExternalCollab.token}
                initialRoom={activeExternalCollab}
                inDrawer={true}
                onBack={() => setActiveExternalCollab(null)}
                onCopyText={handleCopyText}
              />
            </React.Suspense>
          </>
        )}

      {CustomOverlay && (
        <CustomUiErrorBoundary
          resetKey="overlay"
          fallback={null}
          onError={(msg) => {
            setCustomUiRenderErr(msg);
            setCustomUiErrDismissed(false);
          }}
        >
          <CustomOverlay {...sharedProps} sdk={CUSTOM_UI_SDK} />
        </CustomUiErrorBoundary>
      )}

      {!pluginsSafeMode &&
        loadedPlugins.map((entry) => {
          const OverlayComp = typeof entry?.mod?.Overlay === "function" ? entry.mod.Overlay : null;
          if (!OverlayComp) return null;
          return (
            <PluginErrorBoundary
              key={`plg-overlay-${entry.meta.id}`}
              pluginId={entry.meta.id}
              resetKey={entry.versionKey}
              fallback={null}
              onError={reportPluginError}
            >
              <OverlayComp {...sharedProps} sdk={entry.sdk} plugin={entry.meta} />
            </PluginErrorBoundary>
          );
        })}

      <HandoffModal
        open={Boolean(handoffModalState?.item)}
        item={handoffModalState?.item || null}
        initialTargetEngine={handoffModalState?.targetEngine || ""}
        initialDirectFallback={Boolean(handoffModalState?.directFallback)}
        snapshot={snapshot}
        sshHosts={sshHosts}
        opencodeModels={mergedOpenCodeModels}
        opencodeModelsLoading={opencodeModelsLoading}
        onRefreshOpenCodeModels={refreshOpenCodeModels}
        suggestion={handoffModalState?.item ? getHandoffSuggestion(handoffModalState.item) : null}
        activeJob={handoffModalState?.item ? handoffJobs[handoffModalState.item.work_id] : null}
        onClose={() => setHandoffModalState(null)}
        onStart={handleStartHandoff}
      />

      <RoutinesModal
        open={routinesOpen}
        routinesState={routinesState}
        watchers={watchers}
        onClose={() => setRoutinesOpen(false)}
        onRefreshRoutines={refreshRoutines}
        onCancelWatcher={handleCancelWatcher}
        toast={toast}
      />

      <AssistantGuestModal
        open={assistantGuestOpen}
        assistantName={brandConfig?.name || ""}
        contacts={a2aState?.contacts || []}
        relayUrl={a2aState?.relay_url || ""}
        a2aConfigured={Boolean(a2aState?.configured)}
        onClose={() => setAssistantGuestOpen(false)}
        onCopyText={handleCopyText}
        onCreated={(res) => {
          const wid = res?.work_id;
          const rec = res?.collab;
          if (wid && rec?.mode === "collab") {
            setCollabMap((prev) => ({ ...prev, [wid]: rec }));
          }
          const sentCnt = res?.notifications?.sent?.length || 0;
          const failCnt = res?.notifications?.failed?.length || 0;
          const notifSuffix =
            sentCnt > 0 && failCnt > 0
              ? `；已通知 ${sentCnt} 人（${failCnt} 人发送失败）`
              : sentCnt > 0
              ? `；已发送站内信通知 ${sentCnt} 位联系人`
              : failCnt > 0
              ? `；但站内信通知发送失败（${failCnt} 人）`
              : "";
          toast(
            (rec?.share_url
              ? "助理会客厅已开启（只读记忆镜像），可复制链接分享给朋友"
              : "助理会客厅已创建（只读记忆镜像）") + notifSuffix,
            failCnt > 0 && sentCnt === 0 ? "warn" : "ok"
          );
          if (sentCnt > 0) refreshA2A(true, a2aOpen);
        }}
        onOpenWork={(wid) => {
          if (!wid) return;
          setChatOpen(false);
          handleSelectWork(wid);
        }}
      />

      <CollabModal
        open={Boolean(collabModalItem)}
        item={collabModalItem}
        collabInfo={collabModalItem ? collabMap[collabModalItem.work_id] || null : null}
        contacts={a2aState?.contacts || []}
        relayUrl={a2aState?.relay_url || ""}
        a2aConfigured={Boolean(a2aState?.configured)}
        onClose={() => setCollabModalItem(null)}
        onCopyText={handleCopyText}
        onSave={async (item, payload) => {
          try {
            const res = await api(`/api/managed/${encodeURIComponent(item.work_id)}/collab`, {
              method: "POST",
              body: JSON.stringify(payload),
            });
            const rec = res?.collab;
            setCollabMap((prev) => {
              const next = { ...prev };
              if (rec?.mode === "collab") next[item.work_id] = rec;
              else delete next[item.work_id];
              return next;
            });
            if (selectedWorkIdRef.current === item.work_id) {
              await fetchSessionMessages(item.work_id);
            }
            if (rec?.mode === "collab") {
              const sentCnt = res?.notifications?.sent?.length || 0;
              const failCnt = res?.notifications?.failed?.length || 0;
              const notifSuffix =
                sentCnt > 0 && failCnt > 0
                  ? `；已发站内信通知 ${sentCnt} 人（${failCnt} 人失败）`
                  : sentCnt > 0
                  ? `；已发站内信通知 ${sentCnt} 位联系人`
                  : failCnt > 0
                  ? `；但站内信通知发送失败（${failCnt} 人）`
                  : "";
              toast(
                (rec.share_url ? "已转换为协作 Session，可复制链接邀请好友" : "已转换为协作 Session") + notifSuffix,
                failCnt > 0 && sentCnt === 0 ? "warn" : "ok"
              );
              if (sentCnt > 0) refreshA2A(true, a2aOpen);
            } else {
              toast("已转换回普通 Session（原协作链接已失效）", "ok");
              setCollabModalItem(null);
            }
          } catch (err) {
            toast(`切换会话模式失败: ${err.message}`, "warn");
          }
        }}
      />

      <NewSessionModal
        open={newModal.open}
        initialTab={newModal.tab}
        prefill={newModal.prefill}
        snapshot={snapshot}
        defaultModes={defaultModes}
        engineSettings={engineSettings}
        sshHosts={sshHosts}
        chatgroupLocalOnly={chatgroupLocalOnly}
        contacts={a2aState?.contacts || []}
        relayUrl={a2aState?.relay_url || ""}
        onClose={() => setNewModal({ open: false, tab: "fresh", prefill: null })}
        onCreated={async (wid) => {
          const onAfterCreate = newModal.prefill?.onAfterCreate;
          const manualItem = newModal.prefill?.convertManualItem;
          if (typeof onAfterCreate === "function") {
            try {
              await onAfterCreate(wid);
            } catch (_) {}
          }
          if (manualItem && manualItem.work_id && manualItem.work_id !== wid) {
            try {
              const mem = manualItem.memory || {};
              const patch = {};
              if (mem.priority) patch.priority = mem.priority;
              if (mem.recap_one_line) patch.recap_one_line = mem.recap_one_line;
              if (mem.recap_paragraph) patch.recap_paragraph = mem.recap_paragraph;
              if (mem.current_status_note) patch.current_status_note = mem.current_status_note;
              if (mem.suggested_next) patch.suggested_next = mem.suggested_next;
              if (Object.keys(patch).length > 0) {
                await api(`/api/managed/${encodeURIComponent(wid)}/memory`, {
                  method: "PATCH",
                  body: JSON.stringify(patch),
                });
              }
              const oldDrafts = (mem.ideas || []).filter((x) => x.status === "draft" || x.status === "ready");
              for (const d of oldDrafts) {
                await api(`/api/managed/${encodeURIComponent(wid)}/ideas`, {
                  method: "POST",
                  body: JSON.stringify({ text: d.text || "", status: "draft", images: Array.isArray(d.images) ? d.images : [] }),
                }).catch(() => {});
              }
              await api(`/api/managed/${encodeURIComponent(manualItem.work_id)}`, { method: "DELETE" });
 toast("已将手动卡就地转为 Agent 会话（记忆与草稿已保留）");
            } catch (err) {
              toast(`已创建新会话，但迁移原手动卡时出错: ${err.message}`, "warn");
            }
          }
          await refreshSnapshot();
          handleSelectWork(wid);
        }}
        onOpenExisting={(wid) => handleSelectWork(wid)}
        toast={toast}
        onCopyText={handleCopyText}
        onLocalLink={handleLocalLink}
      />

      <ManualTaskModal
        open={manualOpen}
        onClose={() => setManualOpen(false)}
        onCreated={async (wid) => {
          await refreshSnapshot();
          handleSelectWork(wid);
        }}
        toast={toast}
      />

      <SettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        snapshot={snapshot}
        agenticModel={agenticModel}
        onChangeAgenticModel={handleChangeAgenticModel}
        defaultModes={defaultModes}
        onChangeDefaultMode={handleChangeDefaultMode}
        engineSettings={engineSettings}
        engineDiagnostics={engineDiagnostics}
        engineSettingsLoading={engineSettingsLoading}
        onRefreshEngineSettings={refreshEngineSettings}
        onUpdateEngineSettings={handleUpdateEngineSettings}
        onInstallAssistDispatched={(res) => {
          if (res?.chat) {
            lastChatMsgsSigRef.current = "";
            applyChatState(res.chat);
          }
          toast(
            tr(
              `已向常驻助理发送 ${engineDisplayName(res?.engine_id, snapshot)} 安装指令`,
              `Sent ${engineDisplayName(res?.engine_id, snapshot)} install instructions to assistant`
            ),
            "info"
          );
          setSettingsOpen(false);
          setJumpAssistantSeq((s) => s + 1);
        }}
        sshHosts={sshHosts}
        onRefreshSshHosts={refreshSshHosts}
        assistantEngineCfg={assistantEngineCfg}
        onChangeAssistantEngine={handleChangeAssistantEngine}
        opencodeModels={mergedOpenCodeModels}
        opencodeModelsLoading={opencodeModelsLoading}
        onRefreshOpenCodeModels={refreshOpenCodeModels}
        healthInfo={healthInfo}
        appVersion={appVersion}
        theme={theme}
        onToggleTheme={handleToggleTheme}
        onReloadUi={handleReloadUi}
        onLogout={handleLogout}
        browserNotifPerm={browserNotifPerm}
        browserNotifEnabled={browserNotifEnabled}
        onRequestBrowserNotif={handleToggleBrowserNotif}
        onStopDaemon={handleStopDaemon}
        onOpenStyleMirror={() => {
          setSettingsOpen(false);
          handleOpenStyleMirror();
        }}
        drainState={drainState}
        otaStatus={otaStatus}
        onOtaStatusChange={setOtaStatus}
        onDelegateOtaToAssistant={handleDelegateOtaToAssistant}
        otaDelegating={otaDelegating}
        onArmDrain={handleArmDrain}
        onCancelDrain={handleCancelDrain}
        remoteMode={remoteMode}
        undercover={undercover}
        pluginsState={{
          plugins: installedPlugins,
          pluginsDir,
          loadedMap: loadedPluginMap,
          runtimeErrors: pluginRuntimeErrors,
          loading: pluginsLoading,
          safeMode: pluginsSafeMode,
          refreshPlugins,
          reportPluginError,
          sharedProps,
        }}
        onPackApplied={(res) => {
          if (res?.brand) {
            setActiveBrandConfig(res.brand);
            setBrandConfig(res.brand);
            saveCachedBrand(res.brand);
          }
          if (res?.persona) {
            setPersonaData(res.persona);
          }
          if (res?.summary) {
 toast(`${res.summary}`);
          }
        }}
      />

      {styleOpen && (
        <React.Suspense fallback={null}>
          <StyleMirrorModal
            open={styleOpen}
            onClose={() => setStyleOpen(false)}
            styleData={styleData}
            models={snapshot?.available_models || []}
            onTriggerLearn={handleTriggerStyleLearn}
            onTriggerRollup={handleTriggerStyleRollup}
            onSaveConfig={handleSaveStyleConfig}
            onSaveSummary={handleSaveStyleSummary}
            onAddRule={handleAddStyleRule}
            onUpdateRule={handleUpdateStyleRule}
            onRestoreRule={handleRestoreStyleRule}
            onDeleteRule={handleDeleteStyleRule}
            onDeleteExemplar={handleDeleteStyleExemplar}
          />
        </React.Suspense>
      )}

      {personaOpen && (
        <React.Suspense fallback={null}>
          <PersonaModal
            open={personaOpen}
            personaData={personaData}
            onClose={() => setPersonaOpen(false)}
            onSavePersona={handleSavePersona}
            onResetPersona={handleResetPersona}
            undercover={undercover}
          />
        </React.Suspense>
      )}

      {a2aOpen && (
        <React.Suspense fallback={null}>
          <A2AMailModal
            open={a2aOpen}
            onClose={() => {
              setA2AOpen(false);
              setA2AInitialThreadId("");
            }}
            initialThreadId={a2aInitialThreadId}
            a2aState={a2aState}
            onRefreshA2A={refreshA2A}
            browserNotifPerm={browserNotifPerm}
            browserNotifEnabled={browserNotifEnabled}
            onRequestBrowserNotif={handleToggleBrowserNotif}
            undercover={undercover}
            brandConfig={brandConfig}
            onPreviewMedia={openResultViewer}
            onHandoffToAssistant={(chatSnap) => {
              if (chatSnap) applyChatState(chatSnap);
              setA2AOpen(false);
              if (isMobile) {
                setJumpAssistantSeq((s) => s + 1);
              } else {
                openChat();
              }
            }}
            onOpenCollabRoom={(room) => {
              const tok = String(room?.token || "").trim().toLowerCase();
              if (!tok) return;
              setA2AOpen(false);
              setA2AInitialThreadId("");
              const ownEntry = Object.entries(collabMap || {}).find(
                ([, c]) => c && c.mode === "collab" && String(c.room_token || "").toLowerCase() === tok
              );
              if (ownEntry) {
                handleSelectWork(ownEntry[0]);
                return;
              }
              setSelectedWorkId(null);
              setSessionDetail(null);
              setChatOpen(false);
              setActiveExternalCollab({
                token: tok,
                title: room.title || "",
                share_url: room.share_url || "",
                host_node_id: room.host_node || "",
                host_relay: room.host_relay || "",
                host_relay_id: room.host_relay_id || room.host_relay || "",
                guest_mirror: Boolean(room.guest_mirror),
                assistant_name: room.assistant_name || "",
              });
              api("/api/collab/sessions?refresh=1")
                .then((cm) => {
                  if (cm?.sessions && typeof cm.sessions === "object") setCollabMap(cm.sessions);
                  if (Array.isArray(cm?.joined)) setJoinedCollabRooms(cm.joined);
                })
                .catch(() => {});
            }}
            toast={toast}
          />
        </React.Suspense>
      )}

      {usageOpen && (
        <UsageModal
          open={usageOpen}
          usage={usageData}
          loading={usageLoading}
          snapshot={snapshot}
          onClose={() => setUsageOpen(false)}
          onRefresh={handleRefreshUsage}
        />
      )}

      {rollbackTarget && (() => {
        const eng = String(rollbackTarget.item?.source_type || "agy").toLowerCase();
        const cap = snapshot?.engine_capabilities?.[eng] || null;
        const isCodexNative = (cap?.rollback_mode || (eng === "codex" ? "native_turn_fork" : "handoff_replay")) === "native_turn_fork";
        const engLabel = cap?.label || engineDisplayName(eng, snapshot);
        const badgeText = isCodexNative
          ? tr("Codex 原生截断", "Codex Native Fork")
          : tr(`${engLabel} 软回滚`, `${engLabel} Context Rollback`);
        const summaryText = isCodexNative
          ? tr(
              "通过原生 thread/fork(lastTurnId) 截断后续轮次；仅撤回对话，不改本地文件，原线程保留在历史中。",
              "Truncates via native thread/fork(lastTurnId). Conversation only; local files stay untouched."
            )
          : tr(
              `新开 ${engLabel} 会话并在下条消息时带入截断历史；仅撤回对话，不改本地文件，原会话保留在历史中。`,
              `Opens a fresh ${engLabel} session and replays truncated history on your next turn. Local files stay untouched.`
            );
        const rawSnippet = String(rollbackTarget.msg?.text || "").replace(/\s+/g, " ").trim();
        const snippet = rawSnippet.length > 96 ? `${rawSnippet.slice(0, 96)}…` : rawSnippet || tr("（无正文）", "(No text)");
        return (
          <div
            className="modal-backdrop"
            onClick={(e) => {
              if (e.target === e.currentTarget && !rollbackBusy) setRollbackTarget(null);
            }}
          >
            <div className="modal rollback-modal-card" role="dialog" aria-modal="true">
              <div className="modal-head rollback-modal-head">
                <h3>
                  {rollbackTarget.mode === "before"
                    ? tr("从此重来", "Rewind & Edit")
                    : tr("回滚至此", "Roll Back Here")}
                </h3>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  disabled={rollbackBusy}
                  onClick={() => setRollbackTarget(null)}
                >
                  <Icon name="close" size={15} />
                </button>
              </div>
              <div className="modal-body rollback-modal-body">
                <div className="rollback-meta-row">
                  <span className={`rollback-cap-pill ${isCodexNative ? "is-native" : "is-soft"}`}>
                    {badgeText}
                  </span>
                  <span className="rollback-drop-hint">
                    {rollbackTarget.mode === "before"
                      ? tr(`撤回 ${rollbackTarget.droppedCount} 条 · 原文填回输入框`, `Drops ${rollbackTarget.droppedCount} · Restores text`)
                      : tr(`撤回后续 ${rollbackTarget.droppedCount} 条`, `Drops ${rollbackTarget.droppedCount} subsequent`)}
                  </span>
                </div>
                <div className="rollback-quote">{snippet}</div>
                <p className="rollback-summary">{summaryText}</p>
                <div className="rollback-seg" role="radiogroup" aria-label={tr("回滚方式", "Rollback mode")}>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={rollbackInPlace}
                    className={`rollback-seg-btn ${rollbackInPlace ? "is-active" : ""}`}
                    disabled={rollbackBusy}
                    onClick={() => setRollbackInPlace(true)}
                  >
                    {tr("原地切当前卡", "In place")}
                  </button>
                  <button
                    type="button"
                    role="radio"
                    aria-checked={!rollbackInPlace}
                    className={`rollback-seg-btn ${!rollbackInPlace ? "is-active" : ""}`}
                    disabled={rollbackBusy}
                    onClick={() => setRollbackInPlace(false)}
                  >
                    {tr("另开分叉卡", "New branch card")}
                  </button>
                </div>
                <div className="modal-actions rollback-modal-actions">
                  <button
                    type="button"
                    className="btn btn-ghost"
                    disabled={rollbackBusy}
                    onClick={() => setRollbackTarget(null)}
                  >
                    {tr("取消", "Cancel")}
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={rollbackBusy}
                    onClick={handleConfirmRollback}
                  >
                    {rollbackBusy ? tr("回滚中…", "Rolling back…") : tr("确认回滚", "Roll Back")}
                  </button>
                </div>
              </div>
            </div>
          </div>
        );
      })()}

      {resultViewer?.open && (
        <ResultViewerModal
          viewer={resultViewer}
          remoteMode={remoteMode}
          onClose={() => setResultViewer({ open: false, path: "", comparePath: "", extraPaths: [] })}
          onCopyText={handleCopyText}
          onLocalSystemOpen={openLocalSystem}
        />
      )}

      {voiceCallOpen && (
        <React.Suspense fallback={null}>
          <VoiceCallOverlay
            open={voiceCallOpen}
            onClose={() => setVoiceCallOpen(false)}
            undercover={undercover}
            availableModels={snapshot?.available_models || []}
            onApplyChatState={applyChatState}
            onRefreshAfterCall={() => {
              let polls = 0;
              const tick = async () => {
                polls += 1;
                try {
                  const d = await api("/api/chat");
                  applyChatState(d);
                  refreshWatchers();
                  api("/api/snapshot").then((s) => applySnapshot(s, false)).catch(() => {});
                  if (d?.voice_summarizing && polls < 60) {
                    setTimeout(tick, 2000);
                  }
                } catch (_) {
                  if (polls < 10) setTimeout(tick, 2500);
                }
              };
              setTimeout(tick, 1200);
            }}
            toast={toast}
          />
        </React.Suspense>
      )}

      {visibleRelayNotice && (
        <div className="relay-notice-float" role="status" aria-live="polite">
          <div className="relay-notice-head">
            <span className="relay-notice-badge">
              <span className="update-red-dot" aria-hidden="true" />
              <strong>
                {visibleRelayNotice.title ||
                  (visibleRelayNotice.kind === "ota_recommend"
                    ? tr("发现推荐更新", "Recommended Update")
                    : tr("系统公告", "Notice"))}
              </strong>
            </span>
            <button
              type="button"
              className="relay-notice-close"
              onClick={() => dismissRelayNotice(visibleRelayNotice)}
              title={tr("不再提示此通知", "Dismiss this notice")}
              aria-label={tr("关闭通知", "Dismiss")}
            >
              <Icon name="close" size={14} />
            </button>
          </div>
          {visibleRelayNotice.body && (
            <div className="relay-notice-body">{visibleRelayNotice.body}</div>
          )}
          <div className="relay-notice-actions">
            {visibleRelayNotice.action_type === "delegate_ota" && (
              <>
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  disabled={otaDelegating}
                  onClick={() =>
                    handleDelegateOtaToAssistant({
                      targetVersion: visibleRelayNotice.target_version,
                      notes: visibleRelayNotice.body,
                    })
                  }
                >
                  <Icon name="sparkle" size={13} />{" "}
                  {otaDelegating
                    ? tr("正在派发…", "Delegating…")
                    : visibleRelayNotice.action_label || tr("交给助理安全更新", "Update via Assistant")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => {
                    dismissRelayNotice(visibleRelayNotice);
                    setSettingsOpen(true);
                  }}
                >
                  {tr("打开设置", "Settings")}
                </button>
              </>
            )}
            {visibleRelayNotice.action_type === "open_settings" && (
              <button
                type="button"
                className="btn btn-xs btn-primary"
                onClick={() => {
                  dismissRelayNotice(visibleRelayNotice);
                  setSettingsOpen(true);
                }}
              >
                {visibleRelayNotice.action_label || tr("前往设置", "Open Settings")}
              </button>
            )}
            {visibleRelayNotice.action_type === "link" && visibleRelayNotice.action_url && (
              <a
                href={visibleRelayNotice.action_url}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-xs btn-primary"
                style={{ textDecoration: "none" }}
                onClick={() => dismissRelayNotice(visibleRelayNotice)}
              >
                {visibleRelayNotice.action_label || tr("查看详情", "Learn More")}
              </a>
            )}
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => dismissRelayNotice(visibleRelayNotice)}
            >
              {tr("稍后", "Later")}
            </button>
          </div>
        </div>
      )}

      <div className="toast-stack">
        {toasts.map((t) => (
          <div
            key={t.id}
            className={`toast ${t.kind} ${t.onClick ? "is-clickable" : ""}`}
            onClick={() => {
              if (t.onClick) {
                t.onClick();
                setToasts((prev) => prev.filter((x) => x.id !== t.id));
              }
            }}
          >
            <span className="ui-inline">
              <Icon
                name={t.kind === "warn" ? "alert" : t.kind === "error" ? "x-circle" : "check-circle"}
                size={14}
              />
              <span>{stripUiEmoji(t.msg)}</span>
            </span>
          </div>
        ))}
      </div>
    </>
  );
}
