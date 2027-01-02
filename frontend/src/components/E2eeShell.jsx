import React, { useEffect, useState } from "react";
import { Icon } from "./Icons";
import { appUrl } from "../api";
import { useI18n } from "../i18n";
import {
  E2EE_COMMIT_SHA,
  E2EE_REPO_URL,
  clearSavedE2eeSession,
  deriveMasterKeyFromPassphrase,
  deriveSubkeysFromMaster,
  encryptedSingleRpc,
  installE2eeTransport,
  loadSavedE2eeSession,
  nativeFetch,
  saveE2eeSession,
  uninstallE2eeTransport,
} from "../e2ee";

function cleanRelayInput(raw) {
  let s = String(raw || "").trim().replace(/\/+$/, "");
  if (!s) return "";
  if (!/^https?:\/\//i.test(s)) s = "https://" + s;
  return s;
}

function readInitialHandoffParams() {
  try {
    const hashStr = String(window.location.hash || "").replace(/^#/, "");
    const searchStr = String(window.location.search || "").replace(/^\?/, "");
    const hp = new URLSearchParams(hashStr);
    const sp = new URLSearchParams(searchStr);
    const isCollabQuery = Boolean(sp.get("collab_room"));
    const relay = cleanRelayInput(hp.get("relay") || (isCollabQuery ? sp.get("e2ee_relay") : sp.get("relay")) || "");
    const node = String(hp.get("node") || sp.get("node") || "").trim();
    const token = String(hp.get("token") || "").trim();
    if (hashStr && (hp.get("token") || hp.get("relay") || hp.get("node"))) {
      try {
        window.history.replaceState(null, "", window.location.pathname + window.location.search);
      } catch (_) {}
    }
    return { relay, node, token };
  } catch (_) {
    return { relay: "", node: "", token: "" };
  }
}

export function E2eeShell({ children }) {
  const { tr } = useI18n();
  const [initialHandoff] = useState(() => readInitialHandoffParams());
  const [unlocked, setUnlocked] = useState(null);
  const [bootChecking, setBootChecking] = useState(true);
  const [badgeOpen, setBadgeOpen] = useState(false);

  const [relayUrl, setRelayUrl] = useState(() => {
    if (initialHandoff.relay) return initialHandoff.relay;
    try {
      return localStorage.getItem("smu_e2ee_last_relay") || "";
    } catch (_) {
      return "";
    }
  });
  const [nodeId, setNodeId] = useState(() => {
    if (initialHandoff.node) return initialHandoff.node;
    try {
      return localStorage.getItem("smu_e2ee_last_node") || "";
    } catch (_) {
      return "";
    }
  });
  const [handoffToken, setHandoffToken] = useState(() => initialHandoff.token || "");
  const [password, setPassword] = useState("");
  const [passphrase, setPassphrase] = useState("");
  const [pendingTotp, setPendingTotp] = useState(null);
  const [totpCode, setTotpCode] = useState("");
  const [remember, setRemember] = useState(true);
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState("");

  const handleLock = () => {
    uninstallE2eeTransport();
    clearSavedE2eeSession();
    setUnlocked(null);
    setBadgeOpen(false);
    setHandoffToken("");
    setPendingTotp(null);
    setTotpCode("");
    setPassphrase("");
    setPassword("");
  };

  // Attempt silent restore from saved browser session on mount (unless a fresh handoff token was passed)
  useEffect(() => {
    let cancelled = false;
    (async () => {
      if (initialHandoff.token) {
        if (!cancelled) setBootChecking(false);
        return;
      }
      const saved = loadSavedE2eeSession();
      if (!saved) {
        if (!cancelled) setBootChecking(false);
        return;
      }
      try {
        const res = await nativeFetch(`${saved.relayBase}/api/e2ee/status`, {
          headers: { Authorization: `Bearer ${saved.sessionToken}` },
          cache: "no-store",
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const st = await res.json();
        if (!st?.enabled || String(st.key_id || "") !== String(saved.keyId || "")) {
          throw new Error("key mismatch");
        }
        const bin = atob(saved.masterKeyB64);
        const mk = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) mk[i] = bin.charCodeAt(i);
        const keys = await deriveSubkeysFromMaster(mk);
        if (keys.keyId !== st.key_id) throw new Error("key mismatch");
        if (st.totp_enabled) {
          if (!saved.unlockToken) throw new Error("totp required");
          const probe = await encryptedSingleRpc({
            relayBase: saved.relayBase,
            sessionToken: saved.sessionToken,
            c2sKey: keys.c2sKey,
            s2cKey: keys.s2cKey,
            method: "GET",
            path: "/api/language",
            unlockToken: saved.unlockToken,
          });
          if (probe.status === 401) throw new Error("totp expired");
        }
        await installE2eeTransport({
          relayBase: saved.relayBase,
          nodeId: saved.nodeId,
          sessionToken: saved.sessionToken,
          unlockToken: saved.unlockToken || "",
          ...keys,
          onAuthExpired: handleLock,
        });
        if (!cancelled) {
          setUnlocked({
            relayBase: saved.relayBase,
            nodeId: saved.nodeId,
            keyId: keys.keyId,
            strict: Boolean(st.strict),
            totpEnabled: Boolean(st.totp_enabled),
          });
        }
      } catch (_) {
        clearSavedE2eeSession();
      } finally {
        if (!cancelled) setBootChecking(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function handleConnect(e) {
    e?.preventDefault?.();
    if (busy) return;
    const base = cleanRelayInput(relayUrl);
    const nid = nodeId.trim();
    const useToken = Boolean(handoffToken);
    if (!base) {
      setErrMsg(tr("请填写中继服务器地址（如 https://relay.example.com）", "Please enter your Relay URL"));
      return;
    }
    if (!nid || (!useToken && !password)) {
      setErrMsg(tr("请填写主机识别码和访问密码", "Please enter Node ID and Relay password"));
      return;
    }
    if (!passphrase || passphrase.length < 8) {
      setErrMsg(tr("请填写至少 8 位的本地加密口令", "Please enter your local E2EE passphrase (8+ chars)"));
      return;
    }

    setBusy(true);
    setErrMsg("");
    try {
      let sessionToken = handoffToken;
      if (!sessionToken) {
        // 1. Authenticate to Relay (receives Bearer session token; never sends passphrase!)
        const loginRes = await nativeFetch(`${base}/api/auth/login`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ node_id: nid, password, return_token: true }),
        });
        const loginData = await loginRes.json().catch(() => ({}));
        if (!loginRes.ok) {
          throw new Error(loginData?.detail || tr(`中继登录失败 (HTTP ${loginRes.status})`, `Relay login failed (HTTP ${loginRes.status})`));
        }
        sessionToken = String(loginData?.session_token || "").trim();
        if (!sessionToken) {
          throw new Error(tr("该中继版本暂不支持全加密 Bearer 会话，请先升级中继", "This relay does not support E2EE Bearer sessions yet; please update relay"));
        }
        if (loginData.node_online === false) {
          throw new Error(tr(`主机「${nid}」当前离线，请确认本机 Swarmunity 正在运行`, `Node "${nid}" is offline`));
        }
      }

      // 2. Fetch non-secret KDF params + key_id from local PC through Relay
      const stRes = await nativeFetch(`${base}/api/e2ee/status`, {
        headers: { Authorization: `Bearer ${sessionToken}` },
        cache: "no-store",
      });
      const stData = await stRes.json().catch(() => ({}));
      if (!stRes.ok) {
        throw new Error(stData?.detail || tr(`无法读取本机全加密状态 (HTTP ${stRes.status})`, `Failed to read E2EE status (HTTP ${stRes.status})`));
      }
      if (!stData?.enabled || !stData?.salt_b64 || !stData?.key_id) {
        throw new Error(
          tr(
            "本机尚未开启端到端全加密，请先在电脑本机 127.0.0.1:3721 的「系统设置 → 端到端全加密」设置加密口令",
            "E2EE is not enabled on your PC yet. Open http://127.0.0.1:3721 → Settings → End-to-End Encryption first."
          )
        );
      }

      // 3. Derive keys strictly in browser WebCrypto and verify fingerprint locally
      const mk = await deriveMasterKeyFromPassphrase(passphrase, stData.salt_b64, stData.iterations);
      const keys = await deriveSubkeysFromMaster(mk);
      if (keys.keyId !== stData.key_id) {
        throw new Error(
          tr(
            "本地加密口令不正确（口令仅在浏览器本地校验，从未发给中继）",
            "Incorrect E2EE passphrase (verified locally in browser; never sent to relay)"
          )
        );
      }

      // 4. If optional TOTP 2FA is enabled on local PC, prompt for 6-digit authenticator code
      if (stData.totp_enabled) {
        setPendingTotp({
          relayBase: base,
          nodeId: nid,
          sessionToken,
          keys,
          strict: Boolean(stData.strict),
        });
        setTotpCode("");
        return;
      }

      await finishUnlock({
        relayBase: base,
        nodeId: nid,
        sessionToken,
        keys,
        strict: Boolean(stData.strict),
        totpEnabled: false,
        unlockToken: "",
      });
    } catch (err) {
      setErrMsg(err?.message || tr("连接失败", "Connection failed"));
    } finally {
      setBusy(false);
    }
  }

  async function finishUnlock({ relayBase: base, nodeId: nid, sessionToken, keys, strict, totpEnabled, unlockToken }) {
    await installE2eeTransport({
      relayBase: base,
      nodeId: nid,
      sessionToken,
      unlockToken: unlockToken || "",
      ...keys,
      onAuthExpired: handleLock,
    });

    try {
      localStorage.setItem("smu_e2ee_last_relay", base);
      localStorage.setItem("smu_e2ee_last_node", nid);
    } catch (_) {}

    saveE2eeSession(
      {
        relayBase: base,
        nodeId: nid,
        sessionToken,
        unlockToken: unlockToken || "",
        keyId: keys.keyId,
        masterKeyB64: keys.masterKeyB64,
      },
      remember
    );
    setPendingTotp(null);
    setTotpCode("");
    setUnlocked({
      relayBase: base,
      nodeId: nid,
      keyId: keys.keyId,
      strict: Boolean(strict),
      totpEnabled: Boolean(totpEnabled),
    });
  }

  async function handleVerifyTotp(e) {
    e?.preventDefault?.();
    if (busy || !pendingTotp) return;
    const digits = totpCode.replace(/\D/g, "");
    if (digits.length !== 6) {
      setErrMsg(tr("请输入 6 位动态验证码", "Please enter the 6-digit authenticator code"));
      return;
    }
    setBusy(true);
    setErrMsg("");
    try {
      const res = await encryptedSingleRpc({
        relayBase: pendingTotp.relayBase,
        sessionToken: pendingTotp.sessionToken,
        c2sKey: pendingTotp.keys.c2sKey,
        s2cKey: pendingTotp.keys.s2cKey,
        method: "POST",
        path: "/api/e2ee/verify-totp",
        bodyObj: { code: digits },
      });
      if (res.status !== 200 || !res.data?.unlock_token) {
        throw new Error(res.data?.detail || tr("6 位动态验证码不正确", "Invalid 6-digit 2FA code"));
      }
      await finishUnlock({
        ...pendingTotp,
        totpEnabled: true,
        unlockToken: res.data.unlock_token,
      });
    } catch (err) {
      setErrMsg(err?.message || tr("2FA 验证失败", "2FA verification failed"));
    } finally {
      setBusy(false);
    }
  }

  if (bootChecking) {
    return (
      <div className="e2ee-gate-screen">
        <div className="e2ee-gate-card">
          <div className="e2ee-gate-badge">
            <Icon name="shield" size={14} /> {tr("正在验证本地加密会话…", "Verifying local E2EE session…")}
          </div>
        </div>
      </div>
    );
  }

  if (!unlocked) {
    if (pendingTotp) {
      return (
        <div className="e2ee-gate-screen">
          <form className="e2ee-gate-card" onSubmit={handleVerifyTotp}>
            <div className="e2ee-gate-head">
              <div className="e2ee-gate-badge">
                <Icon name="shield" size={14} />
                <span>{tr("两步验证（2FA / TOTP）", "Two-Factor Authentication (2FA)")}</span>
              </div>
              <h1>{tr("输入 6 位动态验证码", "Enter 6-Digit Code")}</h1>
              <p className="muted-sm">
                {tr(
                  "加密口令已通过本地校验。请打开手机验证器（如 Google Authenticator / 1Password）输入当前 6 位动态码。",
                  "Passphrase verified locally. Enter the 6-digit code from your authenticator app."
                )}
              </p>
            </div>

            <label className="e2ee-field">
              <span>{tr("6 位动态验证码", "6-Digit Authenticator Code")}</span>
              <input
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                maxLength={8}
                autoFocus
                value={totpCode}
                onChange={(e) => setTotpCode(e.target.value)}
                placeholder="123456"
                style={{ fontSize: 18, letterSpacing: "0.24em", textAlign: "center", fontFamily: "monospace" }}
                required
              />
            </label>

            {errMsg && (
              <div className="e2ee-gate-err">
                <Icon name="alert" size={14} /> <span>{errMsg}</span>
              </div>
            )}

            <button type="submit" className="btn btn-primary e2ee-submit-btn" disabled={busy}>
              {busy ? tr("正在验证…", "Verifying…") : tr("验证并解锁工作台", "Verify & Unlock")}
            </button>
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              disabled={busy}
              onClick={() => {
                setPendingTotp(null);
                setTotpCode("");
                setErrMsg("");
              }}
            >
              ← {tr("返回上一步", "Back")}
            </button>
          </form>
        </div>
      );
    }

    return (
      <div className="e2ee-gate-screen">
        <form className="e2ee-gate-card" onSubmit={handleConnect}>
          <div className="e2ee-gate-head">
            <div className="e2ee-gate-brand-row">
              <img
                src={appUrl("static/assets/swarmunity_avatar.svg?v=3")}
                alt="Swarmunity"
                className="e2ee-gate-logo"
              />
              <div className="e2ee-gate-badge">
                <Icon name="shield" size={14} />
                <span>{tr("公开可信前端 · 端到端全加密 (AES-256-GCM)", "Verifiable Trusted Frontend · E2EE (AES-256-GCM)")}</span>
              </div>
            </div>
            <h1>Swarmunity E2EE</h1>
            <p className="muted-sm">
              {tr(
                "本页面由 GitHub 开源仓库自动构建托管，中继服务器仅转发密文，无法查看你的对话、文件或篡改前端代码。",
                "Served directly from the public GitHub repository. Your relay only forwards ciphertext and cannot inspect chats, files, or inject JS."
              )}
            </p>
          </div>

          {handoffToken ? (
            <div className="card-block subtle" style={{ fontSize: 12.5, lineHeight: 1.55 }}>
              <div>
                <strong>{tr("已自动带入中继登录凭证（免输中继密码）", "Relay session pre-authenticated (no relay password needed)")}</strong>
              </div>
              <div className="muted-sm" style={{ marginTop: 3 }}>
                {tr("中继：", "Relay: ")}<code>{relayUrl}</code> · {tr("节点：", "Node: ")}<code>{nodeId}</code>
              </div>
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                style={{ marginTop: 6 }}
                onClick={() => setHandoffToken("")}
              >
                {tr("改用手动填写中继与密码", "Switch to manual relay & password")}
              </button>
            </div>
          ) : (
            <>
              <label className="e2ee-field">
                <span>{tr("中继服务器地址", "Relay Server URL")}</span>
                <input
                  type="url"
                  value={relayUrl}
                  onChange={(e) => setRelayUrl(e.target.value)}
                  placeholder="https://relay.example.com"
                  autoComplete="url"
                  required
                />
              </label>

              <div className="e2ee-field-row">
                <label className="e2ee-field">
                  <span>{tr("主机识别码 (Node ID)", "Node ID")}</span>
                  <input
                    type="text"
                    value={nodeId}
                    onChange={(e) => setNodeId(e.target.value)}
                    placeholder="alice"
                    autoComplete="username"
                    required
                  />
                </label>
                <label className="e2ee-field">
                  <span>{tr("中继访问密码", "Relay Password")}</span>
                  <input
                    type="password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder="••••••••"
                    autoComplete="current-password"
                    required
                  />
                </label>
              </div>
            </>
          )}

          <label className="e2ee-field">
            <span>{tr("本地加密口令（绝不发给中继）", "Local E2EE Passphrase (never leaves browser)")}</span>
            <input
              type="password"
              value={passphrase}
              onChange={(e) => setPassphrase(e.target.value)}
              placeholder={tr("你在本机设置的自定义加密口令", "Your custom E2EE passphrase")}
              autoComplete="off"
              autoFocus={Boolean(handoffToken)}
              required
            />
          </label>

          <label className="e2ee-remember">
            <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
            <span>{tr("记住本设备的派生密钥（关闭页面后免重输，可随时一键锁定清除）", "Remember derived key on this device (1-click lock anytime)")}</span>
          </label>

          {errMsg && (
            <div className="e2ee-gate-err">
              <Icon name="alert" size={14} /> <span>{errMsg}</span>
            </div>
          )}

          <button type="submit" className="btn btn-primary e2ee-submit-btn" disabled={busy}>
            {busy ? tr("正在连接并本地派生密钥…", "Connecting & deriving key locally…") : tr("连接并解锁工作台", "Connect & Unlock")}
          </button>

          <div className="e2ee-gate-foot">
            <a href={E2EE_COMMIT_SHA ? `${E2EE_REPO_URL}/commit/${E2EE_COMMIT_SHA}` : E2EE_REPO_URL} target="_blank" rel="noreferrer">
              {tr("源码可审计", "Auditable Source")}
              {E2EE_COMMIT_SHA ? ` · ${E2EE_COMMIT_SHA.slice(0, 7)}` : ""}
            </a>
          </div>
        </form>
      </div>
    );
  }

  return (
    <>
      {children}
      <div className="e2ee-float-wrap">
        <button
          type="button"
          className="e2ee-float-pill"
          onClick={() => setBadgeOpen((v) => !v)}
          title={tr("当前为端到端全加密连接，点击查看详情或锁定", "End-to-End Encrypted session; click for details or lock")}
        >
          <Icon name="shield" size={12} />
          <span>E2EE</span>
        </button>
        {badgeOpen && (
          <div className="e2ee-float-pop">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>
              <Icon name="shield" size={13} /> {tr("端到端全加密已激活", "End-to-End Encryption Active")}
            </div>
            <div className="muted-sm">
              {tr("节点：", "Node: ")}<code>{unlocked.nodeId}</code>
            </div>
            <div className="muted-sm">
              {tr("中继：", "Relay: ")}<code>{unlocked.relayBase}</code>
            </div>
            <div className="muted-sm">
              {tr("密钥指纹：", "Key ID: ")}<code>{unlocked.keyId}</code>
            </div>
            {E2EE_COMMIT_SHA && (
              <div className="muted-sm">
                {tr("前端构建：", "Build: ")}
                <a href={`${E2EE_REPO_URL}/commit/${E2EE_COMMIT_SHA}`} target="_blank" rel="noreferrer">
                  <code>{E2EE_COMMIT_SHA.slice(0, 7)}</code>
                </a>
              </div>
            )}
            <div style={{ display: "flex", gap: 6, marginTop: 8 }}>
              <button type="button" className="btn btn-xs btn-ghost" onClick={() => setBadgeOpen(false)}>
                {tr("收起", "Close")}
              </button>
              <button type="button" className="btn btn-xs btn-danger" onClick={handleLock}>
                {tr("锁定并清除密钥", "Lock & Wipe Key")}
              </button>
            </div>
          </div>
        )}
      </div>
    </>
  );
}
