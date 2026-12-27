import React, { useEffect, useLayoutEffect, useState } from "react";
import { Icon } from "./components/Icons";
import htm from "htm";
import {
  BASE_PATH,
  IDEA_STATUS_LABELS,
  STATE_LABELS,
  api,
  appUrl,
  fmtDuration,
  fmtRelative,
  getBrandAssets,
  notifyDesktop,
  playBellChime,
} from "./api";
import { AssistantChatTimeline, AssistantMessageBubble, WatchersStrip } from "./components/AssistantChatBody";
import { DesktopApp } from "./components/DesktopApp";
import { MessageList, SingleMessage } from "./components/MessageList";
import { MobileApp } from "./components/MobileApp";
import { PredictionBar } from "./components/PredictionBar";
import { mediaDiffUrl, mediaRawUrl, mediaRenderUrl } from "./components/ResultViewerModal";
import { SessionMemoryPanel } from "./components/SessionMemoryPanel";
import { formatUsagePillText, formatUsagePillTitle } from "./components/UsageModal";
import { getLang, getLangMode, setLang, setLangMode, toggleLang, tr, useI18n } from "./i18n";
import { renderMarkdown } from "./markdown";

export const html = htm.bind(React.createElement);

const CUSTOM_UI_CACHE_KEY = `zl_custom_ui_cache_v1:${BASE_PATH}`;

export const CUSTOM_UI_SDK = Object.freeze({
  version: 1,
  React,
  html,
  h: React.createElement,
  Fragment: React.Fragment,
  useState: React.useState,
  useEffect: React.useEffect,
  useLayoutEffect: React.useLayoutEffect,
  useMemo: React.useMemo,
  useRef: React.useRef,
  useCallback: React.useCallback,
  // Core helpers
  api,
  appUrl,
  fmtRelative,
  fmtDuration,
  getBrandAssets,
  playBellChime,
  notifyDesktop,
  renderMarkdown,
  STATE_LABELS,
  IDEA_STATUS_LABELS,
  useI18n,
  tr,
  getLang,
  getLangMode,
  setLang,
  setLangMode,
  toggleLang,
  mediaRenderUrl,
  mediaDiffUrl,
  mediaRawUrl,
  formatUsagePillText,
  formatUsagePillTitle,
  // Reusable built-in shells & heavy components
  DefaultDesktop: DesktopApp,
  DefaultMobile: MobileApp,
  MessageList,
  SingleMessage,
  AssistantChatTimeline,
  AssistantMessageBubble,
  WatchersStrip,
  PredictionBar,
  RadarBoard: () => null,
  SessionMemoryPanel,
  Icon,
});

export function isCustomUiSafeMode() {
  if (typeof window === "undefined") return false;
  try {
    return new URLSearchParams(window.location.search).get("safe") === "1";
  } catch (_) {
    return false;
  }
}

export function clearCustomUiPending() {
  if (typeof document === "undefined") return;
  try {
    document.documentElement.removeAttribute("data-custom-ui-pending");
  } catch (_) {}
}

function readCachedCustomUi() {
  if (typeof window === "undefined") return null;
  try {
    const raw = localStorage.getItem(CUSTOM_UI_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch (_) {
    return null;
  }
}

function writeCachedCustomUi(mf) {
  if (typeof window === "undefined") return;
  try {
    if (!mf || !mf.enabled) {
      localStorage.removeItem(CUSTOM_UI_CACHE_KEY);
      return;
    }
    localStorage.setItem(
      CUSTOM_UI_CACHE_KEY,
      JSON.stringify({
        enabled: true,
        has_style: Boolean(mf.has_style),
        style_url: mf.style_url || "",
        has_entry: Boolean(mf.has_entry),
        entry_url: mf.entry_url || "",
      })
    );
  } catch (_) {}
}

export function hasCachedCustomUi() {
  if (isCustomUiSafeMode()) return false;
  const cached = readCachedCustomUi();
  return Boolean(
    cached &&
      cached.enabled &&
      ((cached.has_entry && cached.entry_url) || (cached.has_style && cached.style_url))
  );
}

function removeCustomUiStyles() {
  if (typeof document === "undefined") return;
  document.querySelectorAll('link[data-swarmunity-custom-ui="1"]').forEach((el) => {
    try {
      if (el.parentNode) el.parentNode.removeChild(el);
    } catch (_) {}
  });
}

function waitLinkLoaded(linkEl, timeoutMs = 1000) {
  if (!linkEl || linkEl.sheet) return Promise.resolve();
  return new Promise((resolve) => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      linkEl.removeEventListener("load", done);
      linkEl.removeEventListener("error", done);
      resolve();
    };
    const timer = setTimeout(done, timeoutMs);
    linkEl.addEventListener("load", done, { once: true });
    linkEl.addEventListener("error", done, { once: true });
  });
}

async function syncCustomUiStyle(mf) {
  if (typeof document === "undefined") return;
  if (!mf?.has_style || !mf?.style_url) {
    removeCustomUiStyles();
    return;
  }
  const targetHref = appUrl(mf.style_url);
  const existing = Array.from(document.querySelectorAll('link[data-swarmunity-custom-ui="1"]'));
  const matching = existing.find((el) => el.getAttribute("href") === targetHref);
  if (matching) {
    for (const el of existing) {
      if (el !== matching && el.parentNode) el.parentNode.removeChild(el);
    }
    await waitLinkLoaded(matching);
    return;
  }
  const nextEl = document.createElement("link");
  nextEl.rel = "stylesheet";
  nextEl.dataset.swarmunityCustomUi = "1";
  nextEl.href = targetHref;
  document.head.appendChild(nextEl);
  await waitLinkLoaded(nextEl);
  for (const el of existing) {
    if (el.parentNode) el.parentNode.removeChild(el);
  }
}

let _preloadPromise = null;
let _preloadState = {
  done: false,
  mod: null,
  loadError: "",
  manifest: null,
  cleanupFn: null,
};

/**
 * Eagerly fetch /api/custom-ui/manifest, sync custom style.css, import entry.js,
 * and run init(CUSTOM_UI_SDK) once before React's first paint (idempotent singleton).
 */
export function preloadCustomUi() {
  if (_preloadPromise) return _preloadPromise;

  const safeMode = isCustomUiSafeMode();
  if (safeMode) {
    removeCustomUiStyles();
    clearCustomUiPending();
    _preloadState = { done: true, mod: null, loadError: "", manifest: null, cleanupFn: null };
    _preloadPromise = Promise.resolve(_preloadState);
    return _preloadPromise;
  }

  _preloadPromise = (async () => {
    try {
      let res = null;
      if (typeof window !== "undefined" && window.__SW_CU_MF_P__) {
        const earlyPromise = window.__SW_CU_MF_P__;
        try {
          delete window.__SW_CU_MF_P__;
        } catch (_) {}
        try {
          res = await earlyPromise;
        } catch (_) {
          res = null;
        }
      }
      if (!res) {
        res = await fetch(appUrl("/api/custom-ui/manifest"), { cache: "no-store" });
      }
      if (!res.ok) {
        _preloadState = { done: true, mod: null, loadError: "", manifest: null, cleanupFn: null };
        clearCustomUiPending();
        return _preloadState;
      }
      const mf = await res.json();
      writeCachedCustomUi(mf);

      if (!mf || !mf.enabled) {
        removeCustomUiStyles();
        clearCustomUiPending();
        _preloadState = { done: true, mod: null, loadError: "", manifest: mf || null, cleanupFn: null };
        return _preloadState;
      }

      const styleTask = syncCustomUiStyle(mf);
      let loaded = null;
      let cleanupFn = null;

      if (mf.has_entry && mf.entry_url) {
        window.__SWARMUNITY_SDK__ = CUSTOM_UI_SDK;
        loaded = await import(/* @vite-ignore */ appUrl(mf.entry_url));
        if (typeof loaded?.init === "function") {
          const ret = await loaded.init(CUSTOM_UI_SDK);
          if (typeof ret === "function") cleanupFn = ret;
        }
      }

      await styleTask;
      _preloadState = { done: true, mod: loaded, loadError: "", manifest: mf, cleanupFn };
      return _preloadState;
    } catch (err) {
      const msg = String(err?.stack || err?.message || err || "加载自定义 UI 失败");
      console.error("[Swarmunity Custom UI Load Error]", err);
      clearCustomUiPending();
      _preloadState = { done: true, mod: null, loadError: msg, manifest: null, cleanupFn: null };
      return _preloadState;
    }
  })();

  return _preloadPromise;
}

export function useCustomUi({ disabled = false } = {}) {
  const safeMode = isCustomUiSafeMode();
  const skip = safeMode || disabled;
  const [state, setState] = useState(() =>
    skip
      ? { done: true, mod: null, loadError: "", manifest: null }
      : {
          done: _preloadState.done,
          mod: _preloadState.mod,
          loadError: _preloadState.loadError,
          manifest: _preloadState.manifest,
        }
  );

  useEffect(() => {
    if (skip) {
      clearCustomUiPending();
      return;
    }
    let alive = true;
    preloadCustomUi().then((res) => {
      if (!alive) return;
      setState((prev) => {
        if (
          prev.done === res.done &&
          prev.mod === res.mod &&
          prev.loadError === res.loadError &&
          prev.manifest === res.manifest
        ) {
          return prev;
        }
        return {
          done: res.done,
          mod: res.mod,
          loadError: res.loadError,
          manifest: res.manifest,
        };
      });
    });
    return () => {
      alive = false;
    };
  }, [skip]);

  useLayoutEffect(() => {
    if (skip || state.done) {
      clearCustomUiPending();
    }
  }, [skip, state.done]);

  return {
    mod: skip ? null : state.mod,
    loadError: skip ? "" : state.loadError,
    safeMode,
    manifest: skip ? null : state.manifest,
    ready: skip || state.done,
  };
}

export class CustomUiErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    try {
      console.error("[Swarmunity Custom UI Render Error]", error, info?.componentStack || "");
      this.props.onError?.(String(error?.message || error || "自定义 UI 渲染异常"));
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

export function CustomUiErrorBanner({ error, onDismiss, onCopy }) {
  if (!error) return null;
  const firstLine = String(error).split("\n")[0].slice(0, 180);
  return (
    <div className="custom-ui-err-banner" role="alert">
      <div className="custom-ui-err-text">
        <strong><Icon name="alert" size={14} /> 自定义 UI（data/custom_ui）运行异常，已自动回落官方默认界面：</strong>
        <span>{firstLine}</span>
      </div>
      <div className="custom-ui-err-acts">
        <button type="button" className="btn btn-xs btn-ghost" onClick={() => onCopy?.(String(error))}>
          复制报错
        </button>
        <button type="button" className="btn btn-xs btn-ghost" onClick={() => window.location.reload()}>
          刷新重试
        </button>
        <button type="button" className="btn btn-xs btn-icon" onClick={onDismiss} aria-label="关闭提示">
          <Icon name="close" size={15} />
        </button>
      </div>
    </div>
  );
}
