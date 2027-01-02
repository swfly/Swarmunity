import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { EMOJI_TO_ICON, Icon } from "./components/Icons";
import { api, apiConditional, appUrl } from "./api";
import { CUSTOM_UI_SDK, isCustomUiSafeMode } from "./customUi";

export const PLUGIN_ID_RE = /^[a-z0-9][a-z0-9_-]{0,47}$/;

export function readPluginOnlyParams() {
  try {
    const sp = new URLSearchParams(window.location.search || "");
    if (!sp.has("plugin_only")) {
      return { active: false, rawId: "", pluginId: "", forcedTheme: "" };
    }
    const rawId = String(sp.get("plugin_only") || "").trim();
    const normId = rawId.toLowerCase();
    const pluginId = PLUGIN_ID_RE.test(normId) ? normId : "";
    const qt = String(sp.get("theme") || "").trim().toLowerCase();
    const forcedTheme = qt === "light" || qt === "dark" ? qt : "";
    return { active: true, rawId, pluginId, forcedTheme };
  } catch (_) {
    return { active: false, rawId: "", pluginId: "", forcedTheme: "" };
  }
}

export function makePluginSdk(pluginId) {
  const pid = encodeURIComponent(String(pluginId || ""));
  const getCache = new Map();
  return Object.freeze({
    ...CUSTOM_UI_SDK,
    pluginId: String(pluginId || ""),
    pluginApi: async (path = "/", options = {}) => {
      const clean = String(path || "").startsWith("/") ? String(path) : `/${String(path || "")}`;
      const fullPath = `/api/plugin-api/${pid}${clean}`;
      const method = String(options?.method || "GET").toUpperCase();
      const canUseEtag =
        method === "GET" &&
        !options?.body &&
        !options?.signal &&
        !options?.headers?.["If-None-Match"] &&
        !options?.headers?.["if-none-match"];
      if (!canUseEtag) {
        return api(fullPath, options);
      }
      const prev = getCache.get(fullPath);
      const etagBox = { current: prev?.etag || "" };
      const { notModified, data } = await apiConditional(fullPath, etagBox);
      if (notModified && prev) {
        return prev.data;
      }
      if (etagBox.current && data !== undefined) {
        if (getCache.size >= 32) {
          const oldestKey = getCache.keys().next().value;
          if (oldestKey !== undefined) getCache.delete(oldestKey);
        }
        getCache.set(fullPath, { etag: etagBox.current, data });
      }
      return data;
    },
    pluginAssetUrl: (relPath = "") => {
      const clean = String(relPath || "").replace(/^\/+/, "");
      return appUrl(`/api/plugins/files/${pid}/${clean}`);
    },
  });
}

export class PluginErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    try {
      console.error(`[Swarmunity Plugin:${this.props.pluginId}] Render error:`, error, info?.componentStack || "");
      this.props.onError?.(this.props.pluginId, String(error?.message || error || "插件渲染异常"));
    } catch (_) {}
  }

  componentDidUpdate(prevProps) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.error) {
      this.setState({ error: null });
    }
  }

  render() {
    if (this.state.error) {
      return this.props.fallback ?? null;
    }
    return this.props.children;
  }
}

export function usePlugins({ onlyPluginId = "", enabled = true } = {}) {
  const safeMode = isCustomUiSafeMode();
  const filterId = String(onlyPluginId || "").trim().toLowerCase();
  const [plugins, setPlugins] = useState([]);
  const [pluginsDir, setPluginsDir] = useState("");
  const [loadedMap, setLoadedMap] = useState({});
  const [runtimeErrors, setRuntimeErrors] = useState({});
  const [loading, setLoading] = useState(false);
  const [ready, setReady] = useState(false);

  const cleanupsRef = useRef({});
  const styleElsRef = useRef({});
  const loadedUrlsRef = useRef({});

  const cleanupPlugin = useCallback((pid) => {
    const fn = cleanupsRef.current[pid];
    if (typeof fn === "function") {
      try {
        fn();
      } catch (_) {}
    }
    delete cleanupsRef.current[pid];

    const el = styleElsRef.current[pid];
    if (el && el.parentNode) {
      try {
        el.parentNode.removeChild(el);
      } catch (_) {}
    }
    delete styleElsRef.current[pid];
    delete loadedUrlsRef.current[pid];
  }, []);

  const syncLoadedPlugins = useCallback(
    async (list) => {
      const arr = Array.isArray(list) ? list : [];
      if (safeMode || !enabled) {
        Object.keys(cleanupsRef.current).forEach(cleanupPlugin);
        Object.keys(styleElsRef.current).forEach(cleanupPlugin);
        setLoadedMap({});
        return;
      }

      const activeIds = new Set();
      for (const p of arr) {
        if (p?.enabled && !p.manifest_error && (!filterId || p.id === filterId)) {
          activeIds.add(p.id);
        }
      }

      // Unload disabled or removed plugins
      const currentIds = new Set([
        ...Object.keys(loadedUrlsRef.current),
        ...Object.keys(styleElsRef.current),
      ]);
      for (const pid of currentIds) {
        if (!activeIds.has(pid)) {
          cleanupPlugin(pid);
          setLoadedMap((prev) => {
            if (!(pid in prev)) return prev;
            const next = { ...prev };
            delete next[pid];
            return next;
          });
          setRuntimeErrors((prev) => {
            if (!(pid in prev)) return prev;
            const next = { ...prev };
            delete next[pid];
            return next;
          });
        }
      }

      // Load or update enabled plugins
      for (const p of arr) {
        if (!p?.enabled || p.manifest_error) continue;
        if (filterId && p.id !== filterId) continue;
        const pid = p.id;
        const sig = `${p.entry_url || ""}|${p.style_url || ""}`;
        if (loadedUrlsRef.current[pid] === sig) continue;

        cleanupPlugin(pid);

        if (p.has_style && p.style_url) {
          const link = document.createElement("link");
          link.rel = "stylesheet";
          link.dataset.swarmunityPlugin = pid;
          link.href = appUrl(p.style_url);
          document.head.appendChild(link);
          styleElsRef.current[pid] = link;
        }

        if (p.has_frontend && p.entry_url) {
          try {
            window.__SWARMUNITY_SDK__ = CUSTOM_UI_SDK;
            const sdk = makePluginSdk(pid);
            const mod = await import(/* @vite-ignore */ appUrl(p.entry_url));
            if (typeof mod?.init === "function") {
              const ret = await mod.init(sdk);
              if (typeof ret === "function") {
                cleanupsRef.current[pid] = ret;
              }
            }
            loadedUrlsRef.current[pid] = sig;
            setLoadedMap((prev) => ({
              ...prev,
              [pid]: { meta: p, mod, sdk, versionKey: sig },
            }));
            setRuntimeErrors((prev) => {
              if (!(pid in prev)) return prev;
              const next = { ...prev };
              delete next[pid];
              return next;
            });
          } catch (err) {
            const msg = String(err?.message || err || "加载插件前端失败");
            console.error(`[Swarmunity Plugin:${pid}] Load error:`, err);
            setRuntimeErrors((prev) => ({ ...prev, [pid]: msg }));
            setLoadedMap((prev) => {
              if (!(pid in prev)) return prev;
              const next = { ...prev };
              delete next[pid];
              return next;
            });
          }
        } else {
          loadedUrlsRef.current[pid] = sig;
        }
      }
    },
    [safeMode, enabled, filterId, cleanupPlugin]
  );

  const refreshPlugins = useCallback(
    async (overrideList = null, overrideDir = null) => {
      if (Array.isArray(overrideList)) {
        setPlugins(overrideList);
        if (typeof overrideDir === "string") setPluginsDir(overrideDir);
        await syncLoadedPlugins(overrideList);
        setReady(true);
        return overrideList;
      }
      setLoading(true);
      try {
        const res = await api("/api/plugins");
        const list = Array.isArray(res?.plugins) ? res.plugins : [];
        setPlugins(list);
        if (typeof res?.dir === "string") setPluginsDir(res.dir);
        await syncLoadedPlugins(list);
        return list;
      } catch (_) {
        return [];
      } finally {
        setLoading(false);
        setReady(true);
      }
    },
    [syncLoadedPlugins]
  );

  useEffect(() => {
    refreshPlugins();
    return () => {
      Object.keys(cleanupsRef.current).forEach(cleanupPlugin);
      Object.keys(styleElsRef.current).forEach(cleanupPlugin);
    };
  }, [refreshPlugins, cleanupPlugin]);

  const reportPluginError = useCallback((pid, msg) => {
    setRuntimeErrors((prev) => ({ ...prev, [pid]: msg }));
  }, []);

  const loadedList = Object.values(loadedMap);

  return {
    safeMode,
    plugins,
    pluginsDir,
    loadedPlugins: loadedList,
    loadedMap,
    runtimeErrors,
    loading,
    ready,
    refreshPlugins,
    reportPluginError,
  };
}

export function resolvePluginToolbarItems(loadedPlugins, sharedProps) {
  const out = [];
  for (const entry of loadedPlugins || []) {
    const { meta, mod, sdk } = entry || {};
    if (!meta?.id || !mod) continue;
    try {
      const raw =
        typeof mod.toolbarItems === "function"
          ? mod.toolbarItems({ ...sharedProps, sdk })
          : Array.isArray(mod.toolbarItems)
          ? mod.toolbarItems
          : [];
      for (let i = 0; i < (raw || []).length; i++) {
        const item = raw[i];
        if (!item || typeof item.onClick !== "function") continue;
        out.push({
          key: `${meta.id}:${item.id || i}`,
          pluginId: meta.id,
          pluginName: meta.name || meta.id,
          icon: item.icon || "plug",
          label: item.label || meta.name || meta.id,
          title: item.title || item.label || meta.name || meta.id,
          badge: item.badge ?? null,
          onClick: () => {
            try {
              item.onClick({ ...sharedProps, sdk });
            } catch (err) {
              console.error(`[Swarmunity Plugin:${meta.id}] toolbar click error:`, err);
            }
          },
        });
      }
    } catch (err) {
      console.error(`[Swarmunity Plugin:${meta.id}] toolbarItems error:`, err);
    }
  }
  return out;
}

export function PluginToolbarSlot({ items = [], compact = false }) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);

  useEffect(() => {
    if (!open) return;
    const onDoc = (e) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open]);

  if (!items || items.length === 0) return null;

  const renderPluginIcon = (rawIcon, size = 14) => {
    if (React.isValidElement(rawIcon)) return rawIcon;
    const s = String(rawIcon || "").trim();
    const mapped = EMOJI_TO_ICON[s] || EMOJI_TO_ICON[s.replace(/\uFE0F$/, "")];
    if (mapped) return <Icon name={mapped} size={size} />;
    if (/^[a-z][a-z0-9-]*$/.test(s)) return <Icon name={s} size={size} />;
    return <Icon name="plug" size={size} />;
  };

  if (items.length === 1) {
    const it = items[0];
    return (
      <button
        type="button"
        className={compact ? "m-icon-btn" : "topbar-flat-btn"}
        onClick={it.onClick}
        title={it.title}
      >
        {renderPluginIcon(it.icon, 14)}
        {!compact && <> {it.label}</>}
        {it.badge ? <span className="a2a-nav-badge">{it.badge}</span> : null}
      </button>
    );
  }

  return (
    <div className="plugin-toolbar-wrap" ref={wrapRef}>
      <button
        type="button"
        className={compact ? "m-icon-btn" : "topbar-flat-btn"}
        onClick={() => setOpen((v) => !v)}
        title="已启用的扩展插件"
      >
        <Icon name="plug" size={14} />{!compact ? " 插件" : ""}
      </button>
      {open && (
        <div className="plugin-toolbar-menu">
          {items.map((it) => (
            <button
              key={it.key}
              type="button"
              className="plugin-toolbar-item"
              onClick={() => {
                setOpen(false);
                it.onClick();
              }}
            >
              <span className="ui-inline">
                {renderPluginIcon(it.icon, 14)} {it.label}
              </span>
              {it.badge ? <span className="a2a-nav-badge">{it.badge}</span> : null}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function PluginOnlyStatusCard({ icon = "plug", title, detail = "", actionLabel = "", onAction = null }) {
  const iconName = EMOJI_TO_ICON[icon] || EMOJI_TO_ICON[String(icon || "").replace(/\uFE0F$/, "")] || (typeof icon === "string" && /^[a-z-]+$/.test(icon) ? icon : "plug");
  return (
    <main className="plugin-only-shell is-centered">
      <div className="plugin-only-status-card" role="status">
        <div className="plugin-only-status-icon" aria-hidden="true">
          <Icon name={iconName} size={32} />
        </div>
        <h2 className="plugin-only-status-title">{title}</h2>
        {detail ? <p className="plugin-only-status-detail">{detail}</p> : null}
        {actionLabel && typeof onAction === "function" ? (
          <button type="button" className="btn btn-primary" onClick={onAction}>
            {actionLabel}
          </button>
        ) : null}
      </div>
    </main>
  );
}

function PluginOnlyOverlayHost({ entry, sharedProps, onError }) {
  const OverlayComp = entry.mod.Overlay;
  const pluginProps = useMemo(
    () => ({ ...sharedProps, sdk: entry.sdk, plugin: entry.meta }),
    [sharedProps, entry]
  );
  const latestPropsRef = useRef(pluginProps);
  latestPropsRef.current = pluginProps;

  // Strictly-once guard: prevents toggle-style toolbarItems[0].onClick from firing twice
  // across React StrictMode double-mounts or snapshot/usageData re-renders.
  const autoTriggeredKeyRef = useRef("");
  const triggerKey = `${entry.meta.id}:${entry.versionKey}`;

  const invokePrimaryToolbar = useCallback(() => {
    try {
      const items = resolvePluginToolbarItems([entry], latestPropsRef.current);
      if (items.length > 0 && typeof items[0].onClick === "function") {
        items[0].onClick();
        return true;
      }
    } catch (err) {
      console.error(`[Swarmunity Plugin:${entry.meta.id}] plugin_only auto-open error:`, err);
      onError?.(entry.meta.id, String(err?.message || err || "打开插件面板失败"));
    }
    return false;
  }, [entry, onError]);

  useEffect(() => {
    if (autoTriggeredKeyRef.current === triggerKey) return;
    // Defer 1 macrotask so Overlay's own mount useEffect registers its open handler first,
    // and StrictMode's first-mount cleanup cancels this timer before it can fire twice.
    const timer = setTimeout(() => {
      if (autoTriggeredKeyRef.current === triggerKey) return;
      autoTriggeredKeyRef.current = triggerKey;
      invokePrimaryToolbar();
    }, 0);
    return () => clearTimeout(timer);
  }, [triggerKey, invokePrimaryToolbar]);

  return (
    <main className="plugin-only-shell">
      <div className="plugin-only-backdrop-hint">
        <div className="plugin-only-status-card is-subtle">
          <div className="plugin-only-status-icon" aria-hidden="true">
            <Icon name="plug" size={15} />
          </div>
          <h2 className="plugin-only-status-title">{entry.meta.name || entry.meta.id}</h2>
          {entry.meta.description ? (
            <p className="plugin-only-status-detail">{entry.meta.description}</p>
          ) : null}
          <button type="button" className="btn btn-primary" onClick={invokePrimaryToolbar}>
            打开插件面板
          </button>
        </div>
      </div>
      <PluginErrorBoundary
        pluginId={entry.meta.id}
        resetKey={entry.versionKey}
        fallback={
          <PluginOnlyStatusCard
            icon="alert"
            title={`插件「${entry.meta.name || entry.meta.id}」渲染异常`}
            detail="插件界面发生未捕获异常，已由隔离边界保护。"
          />
        }
        onError={onError}
      >
        <OverlayComp {...pluginProps} />
      </PluginErrorBoundary>
    </main>
  );
}

export function PluginOnlyView({
  pluginId,
  rawId,
  plugins,
  loadedMap,
  runtimeErrors,
  ready,
  loading,
  safeMode,
  sharedProps,
  reportPluginError,
  onRetry,
}) {
  if (safeMode) {
    return (
      <PluginOnlyStatusCard
        icon="shield"
        title="当前处于安全模式 (?safe=1)"
        detail="安全模式下已临时停用前端插件加载，请移除 safe=1 参数后重试。"
      />
    );
  }

  if (!pluginId) {
    return (
      <PluginOnlyStatusCard
        icon="alert"
        title="无效的插件标识"
        detail={rawId ? `参数 plugin_only="${rawId}" 不符合插件 ID 规范。` : "未指定要打开的插件 ID。"}
      />
    );
  }

  if (!ready || loading) {
    return (
      <PluginOnlyStatusCard
        icon="hourglass"
        title="正在载入插件…"
        detail={`正在准备「${pluginId}」独立视图`}
      />
    );
  }

  const meta = (plugins || []).find((p) => p?.id === pluginId) || null;
  if (!meta) {
    return (
      <PluginOnlyStatusCard
        icon="package"
        title={`未安装插件「${pluginId}」`}
        detail="请先在 Swarmunity 设置 → 社区插件中导入并启用该插件。"
        actionLabel="重新检查"
        onAction={onRetry}
      />
    );
  }

  if (meta.manifest_error) {
    return (
      <PluginOnlyStatusCard
        icon="alert"
        title={`插件「${meta.name || meta.id}」清单异常`}
        detail={meta.manifest_error}
      />
    );
  }

  if (!meta.enabled) {
    return (
      <PluginOnlyStatusCard
        icon="pause"
        title={`插件「${meta.name || meta.id}」未启用`}
        detail="请在 Swarmunity 设置 → 社区插件中开启该插件后再访问。"
        actionLabel="刷新状态"
        onAction={onRetry}
      />
    );
  }

  if (!meta.has_frontend) {
    return (
      <PluginOnlyStatusCard
        icon="plug"
        title={`插件「${meta.name || meta.id}」无前端界面`}
        detail="该插件仅提供后端接口或助理技能，不支持独立页面展示。"
      />
    );
  }

  const runtimeErr = runtimeErrors?.[pluginId] || "";
  const entry = loadedMap?.[pluginId] || null;
  if (runtimeErr && !entry) {
    return (
      <PluginOnlyStatusCard
        icon="alert"
        title={`插件「${meta.name || meta.id}」加载失败`}
        detail={runtimeErr}
        actionLabel="重试加载"
        onAction={onRetry}
      />
    );
  }

  if (!entry || !entry.mod) {
    return (
      <PluginOnlyStatusCard
        icon="hourglass"
        title={`正在载入「${meta.name || meta.id}」…`}
      />
    );
  }

  const mod = entry.mod;
  const pluginProps = { ...sharedProps, sdk: entry.sdk, plugin: entry.meta };
  const errFallback = (
    <PluginOnlyStatusCard
      icon="alert"
      title={`插件「${meta.name || meta.id}」渲染异常`}
      detail={runtimeErr || "插件界面发生未捕获异常，已由隔离边界保护。"}
      actionLabel="重新加载"
      onAction={onRetry}
    />
  );

  if (typeof mod.StandaloneView === "function") {
    const StandaloneComp = mod.StandaloneView;
    return (
      <main className="plugin-only-shell">
        <PluginErrorBoundary
          pluginId={entry.meta.id}
          resetKey={entry.versionKey}
          fallback={errFallback}
          onError={reportPluginError}
        >
          <StandaloneComp {...pluginProps} />
        </PluginErrorBoundary>
      </main>
    );
  }

  if (typeof mod.Overlay === "function") {
    return (
      <PluginOnlyOverlayHost
        entry={entry}
        sharedProps={sharedProps}
        onError={reportPluginError}
      />
    );
  }

  if (typeof mod.SettingsPanel === "function") {
    const SettingsComp = mod.SettingsPanel;
    return (
      <main className="plugin-only-shell">
        <div className="plugin-only-settings-wrap">
          <div className="plugin-only-settings-head">
            <h2>{meta.name || meta.id}</h2>
            {meta.version ? <span className="plugin-ver">v{meta.version}</span> : null}
          </div>
          <PluginErrorBoundary
            pluginId={entry.meta.id}
            resetKey={entry.versionKey}
            fallback={errFallback}
            onError={reportPluginError}
          >
            <SettingsComp {...pluginProps} />
          </PluginErrorBoundary>
        </div>
      </main>
    );
  }

  return (
    <PluginOnlyStatusCard
      icon="plug"
      title={`插件「${meta.name || meta.id}」暂无独立视图`}
      detail="该插件未导出 StandaloneView、Overlay 或 SettingsPanel 组件。"
    />
  );
}
