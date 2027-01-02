/* Same-PC zero-relay loopback probe:
 * When opened from a remote *.smucloud.com relay on desktop (non-mobile, non-PWA),
 * probe http://127.0.0.1:3721/api/local-probe (250ms timeout) + /api/auth/me.
 *
 * Chromium 142+ enforces Local Network Access permission (`loopback-network` /
 * `local-network-access`):
 * - `denied`: skip immediately (0ms).
 * - `prompt`: fire a non-aborted background probe so Chromium can display its native
 *   permission prompt without blocking startup or flashing away at 250ms; current visit
 *   stays on relay, and once allowed, subsequent visits auto-redirect seamlessly.
 * - `granted` / `unsupported`: race 250ms probe and auto-redirect before mount.
 */

import { appUrl } from "./api";

export const FORCE_RELAY_STORAGE_KEY = "zl_force_relay";
export const LOCAL_PROBE_URL = "http://127.0.0.1:3721/api/local-probe";
export const LOCAL_PROBE_TIMEOUT_MS = 250;
export const AUTH_ME_TIMEOUT_MS = 1500;

const REMOTE_RELAY_HOST_RE = /^(www|v|r\d+)\.smucloud\.com$/i;
const MOBILE_OR_INAPP_UA_RE = /MicroMessenger|WeCom|QQ\/|iPhone|iPad|iPod|Android|Mobile/i;

export function getForceRelayPref(storage = null) {
  try {
    const store = storage || (typeof window !== "undefined" ? window.localStorage : null);
    return store?.getItem?.(FORCE_RELAY_STORAGE_KEY) === "1";
  } catch (_) {
    return false;
  }
}

export function setForceRelayPref(enabled, storage = null) {
  try {
    const store = storage || (typeof window !== "undefined" ? window.localStorage : null);
    if (!store) return;
    if (enabled) store.setItem(FORCE_RELAY_STORAGE_KEY, "1");
    else store.removeItem(FORCE_RELAY_STORAGE_KEY);
  } catch (_) {}
}

export function isLoopbackHostname(hostname) {
  const h = String(hostname || "").trim().toLowerCase();
  return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]";
}

export function isValidLoopbackOriginUrl(rawUrl) {
  try {
    const parsed = new URL(String(rawUrl || "").trim());
    if (parsed.protocol !== "http:") return null;
    if (parsed.username || parsed.password) return null;
    const h = (parsed.hostname || "").toLowerCase();
    if (h !== "127.0.0.1" && h !== "localhost") return null;
    return parsed.origin;
  } catch (_) {
    return null;
  }
}

export async function queryLoopbackPermission(env = null) {
  const nav = env?.navigator || (typeof navigator !== "undefined" ? navigator : null);
  const perms = nav?.permissions;
  if (!perms || typeof perms.query !== "function") return "unsupported";
  for (const name of ["loopback-network", "local-network-access"]) {
    try {
      const st = await perms.query({ name });
      if (st && (st.state === "granted" || st.state === "prompt" || st.state === "denied")) {
        return st.state;
      }
    } catch (_) {
      // Try next permission name
    }
  }
  return "unsupported";
}

export function shouldRunLocalProbe(env = null) {
  const win = env?.window || (typeof window !== "undefined" ? window : null);
  const nav = env?.navigator || (typeof navigator !== "undefined" ? navigator : null);
  const storage = env?.storage || win?.localStorage || null;
  if (!win || !win.location) return false;

  const host = String(win.location.hostname || "").trim().toLowerCase();
  if (!host || isLoopbackHostname(host)) return false;
  if (!REMOTE_RELAY_HOST_RE.test(host)) return false;

  try {
    const qs = new URLSearchParams(win.location.search || "");
    if (qs.get("force_relay") === "1") return false;
    if (qs.get("force_relay") === "0") setForceRelayPref(false, storage);
  } catch (_) {}

  if (getForceRelayPref(storage)) return false;

  const ua = String(nav?.userAgent || "");
  if (MOBILE_OR_INAPP_UA_RE.test(ua)) return false;

  const isStandalone = Boolean(
    win.matchMedia?.("(display-mode: standalone)")?.matches || nav?.standalone === true
  );
  if (isStandalone) return false;

  return true;
}

async function fetchJsonWithTimeout(fetchFn, url, opts, timeoutMs) {
  const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = ctrl && timeoutMs > 0 ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
  try {
    const resp = await fetchFn(url, { ...opts, signal: ctrl ? ctrl.signal : undefined });
    if (!resp?.ok) return { ok: false, status: resp?.status || 0, data: null };
    const data = await resp.json();
    return { ok: true, status: resp.status, data };
  } catch (err) {
    return { ok: false, status: 0, data: null, error: err };
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function runProbeAndRedirect({ env, probeTimeoutMs, authTimeoutMs }) {
  const win = env?.window || window;
  const fetchFn = env?.fetch || fetch;
  const authMeUrl = env?.authMeUrl || appUrl("/api/auth/me");
  const probeUrl = env?.probeUrl || LOCAL_PROBE_URL;

  const [meRes, probeRes] = await Promise.all([
    fetchJsonWithTimeout(
      fetchFn,
      authMeUrl,
      { method: "GET", credentials: "same-origin", cache: "no-store" },
      authTimeoutMs
    ),
    fetchJsonWithTimeout(
      fetchFn,
      probeUrl,
      { method: "GET", mode: "cors", credentials: "omit", cache: "no-store" },
      probeTimeoutMs
    ),
  ]);

  if (!probeRes.ok || !probeRes.data?.ok) {
    return { redirected: false, reason: "unreachable" };
  }
  if (!meRes.ok || !meRes.data?.authenticated) {
    return { redirected: false, reason: "unauthenticated" };
  }

  const expectedNodeId = String(meRes.data.node_id || "").trim().toLowerCase();
  const localNodeId = String(probeRes.data.node_id || "").trim().toLowerCase();
  if (!expectedNodeId || !localNodeId || expectedNodeId !== localNodeId) {
    return { redirected: false, reason: "node_mismatch", expectedNodeId, localNodeId };
  }

  const localOrigin = isValidLoopbackOriginUrl(probeRes.data.local_ui_url || "http://127.0.0.1:3721");
  if (!localOrigin) {
    return { redirected: false, reason: "invalid_local_url" };
  }

  const target = `${localOrigin}${win.location.pathname || "/"}${win.location.search || ""}${win.location.hash || ""}`;
  if (typeof env?.onRedirect === "function") {
    env.onRedirect(target);
  } else {
    win.location.replace(target);
  }
  return { redirected: true, target };
}

export async function tryRedirectToLocalWorkbench(env = null) {
  if (!shouldRunLocalProbe(env)) return false;

  const perm = await queryLoopbackPermission(env);
  if (perm === "denied") return false;
  if (perm === "prompt") {
    // Trigger browser's native Local Network Access prompt in the background without
    // aborting at 250ms or blocking startup; once allowed, subsequent visits auto-redirect.
    const fetchFn = env?.fetch || fetch;
    const probeUrl = env?.probeUrl || LOCAL_PROBE_URL;
    try {
      Promise.resolve(
        fetchFn(probeUrl, { method: "GET", mode: "cors", credentials: "omit", cache: "no-store" })
      ).catch(() => {});
    } catch (_) {}
    return false;
  }

  const probeTimeoutMs = Number(env?.timeoutMs ?? LOCAL_PROBE_TIMEOUT_MS);
  const authTimeoutMs = Number(env?.authTimeoutMs ?? AUTH_ME_TIMEOUT_MS);
  const res = await runProbeAndRedirect({ env, probeTimeoutMs, authTimeoutMs });
  return Boolean(res.redirected);
}
