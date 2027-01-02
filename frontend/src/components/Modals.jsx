import CodexOptions from './CodexOptions';
import React, { useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "./Icons";
import { api, appUrl, engineDisplayName, engineIconName, fmtRelative, getBrandAssets, getCodexEfforts, getEngineEfforts, getEngineModels, getEngineModes, getSnapshotEngines, hasKiroSupport, isEnginePickerVisible } from "../api";
import { E2EE_GITHUB_PAGES_URL, setE2eeUnlockToken } from "../e2ee";
import { EngineSettingsPanel } from "./EngineSettingsPanel";
import { useBackdropClose } from "../hooks/useBackdropClose";
import { useI18n } from "../i18n";
import { getForceRelayPref, setForceRelayPref } from "../localProbe";
import { PluginErrorBoundary } from "../plugins";
import { SingleMessage } from "./MessageList";

function resolveEngineDefaultMode(eng, defaultModes, engineSettings = null, snapshot = null) {
  const key = String(eng || "agy").trim().toLowerCase();
  const perEng = engineSettings && typeof engineSettings === "object" ? String(engineSettings[key]?.default_mode || "").trim() : "";
  if (perEng) return perEng;
  const configured = defaultModes && typeof defaultModes === "object" ? String(defaultModes[key] || "").trim() : "";
  if (configured) return configured;
  const snapDefault = String(snapshot?.engines?.[key]?.default_mode || "").trim();
  if (snapDefault) return snapDefault;
  if (key === "opencode") return "build";
  if (key === "kiro") return "vibe";
  return "auto";
}

function resolveCodexFastTierId(snapshot, modelId) {
  if (!modelId) return "";
  const list = Array.isArray(snapshot?.codex_models) ? snapshot.codex_models : [];
  const spec = list.find((m) => m && m.id === modelId);
  const tiers = Array.isArray(spec?.tiers) ? spec.tiers : [];
  const hit = tiers.find((t) => {
    const id = String(t?.id || "").toLowerCase();
    const nm = String(t?.name || "").toLowerCase();
    return id === "fast" || id === "priority" || nm.includes("fast");
  });
  return hit?.id ? String(hit.id) : "";
}

function resolveEngineDefaults(eng, engineSettings, defaultModes, snapshot) {
  const key = String(eng || "agy").trim().toLowerCase();
  const cfg = (engineSettings && typeof engineSettings === "object" ? engineSettings[key] : null) || {};
  const model = String(cfg.default_model || "").trim();
  const mode = resolveEngineDefaultMode(key, defaultModes, engineSettings, snapshot);
  const effort = String(cfg.default_effort || "").trim();
  const autoApprove = cfg.default_auto_approve !== false;
  const cwd = String(cfg.default_cwd || "").trim();
  let options = {};
  if (key === "codex" && cfg.default_fast && model) {
    const tierId = resolveCodexFastTierId(snapshot, model);
    if (tierId) options = { service_tier: tierId };
  }
  return { model, mode, effort, autoApprove, cwd, options };
}

const _SECOND_LEVEL_TLDS = new Set([
  "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn",
  "co.uk", "org.uk", "ac.uk", "co.jp", "ne.jp", "or.jp",
  "com.hk", "com.tw", "com.au", "com.sg",
]);

function _toApexDomain(host) {
  const clean = String(host || "").trim().toLowerCase().replace(/:\d+$/, "");
  if (!clean) return "";
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(clean) || clean.includes(":") || !clean.includes(".")) return clean;
  const parts = clean.split(".").filter(Boolean);
  if (parts.length <= 2) return clean;
  const last2 = parts.slice(-2).join(".");
  if (_SECOND_LEVEL_TLDS.has(last2) && parts.length >= 3) return parts.slice(-3).join(".");
  return last2;
}

function _relayApexDomain(relayUrl) {
  const raw = String(relayUrl || "").trim();
  if (!raw) return "";
  try {
    return _toApexDomain(new URL(raw).hostname);
  } catch (_) {
    return _toApexDomain(raw);
  }
}

function _contactCanonicalAddress(contact, relayUrl) {
  const raw = String(contact?.address || contact?.node_id || "").trim();
  if (!raw) return "";
  const at = raw.indexOf("@");
  if (at > 0) {
    const node = raw.slice(0, at).trim();
    const host = _toApexDomain(raw.slice(at + 1));
    return node && host ? `${node}@${host}` : "";
  }
  const host = _relayApexDomain(relayUrl);
  return host ? `${raw}@${host}` : "";
}

function _parseAddressList(text) {
  return [...new Set(
    String(text || "")
      .replace(/，/g, ",")
      .split(/[,\s]+/)
      .map((s) => s.trim())
      .filter(Boolean)
  )];
}

function _toggleAddressInText(text, addr) {
  const list = _parseAddressList(text);
  const lc = addr.toLowerCase();
  const exists = list.some((x) => x.toLowerCase() === lc);
  const next = exists ? list.filter((x) => x.toLowerCase() !== lc) : [...list, addr];
  return next.join(", ");
}

function ContactPickerChips({ contacts = [], relayUrl = "", selected = [], onToggle, label = "" }) {
  const { tr } = useI18n();
  const items = [];
  const seen = new Set();
  for (const c of contacts || []) {
    if (!c || c.reply_mode === "blocked") continue;
    const addr = _contactCanonicalAddress(c, relayUrl);
    if (!addr) continue;
    const key = addr.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    const shortName = addr.split("@")[0];
    const display = String(c.alias || "").trim() || shortName;
    items.push({ addr, key, display, shortName, asst: String(c.assistant_name || "").trim() });
  }
  if (items.length === 0) return null;
  const selectedSet = new Set((selected || []).map((s) => String(s || "").trim().toLowerCase()));
  return (
    <div className="contact-picker-wrap">
      <div className="contact-picker-label">
        {label || tr("快捷选择已知联系人", "Quick-pick known contacts")}
      </div>
      <div className="contact-picker-chips">
        {items.map((it) => {
          const isOn = selectedSet.has(it.key);
          return (
            <button
              key={it.key}
              type="button"
              className={`contact-chip ${isOn ? "is-selected" : ""}`}
              onClick={() => onToggle?.(it.addr)}
              title={it.asst ? `${it.display} (${it.asst}) · ${it.addr}` : `${it.display} · ${it.addr}`}
            >
              {isOn && <Icon name="check" size={12} />}
              <span>{it.display}</span>
              {it.display !== it.shortName && <span className="contact-chip-sub">@{it.shortName}</span>}
            </button>
          );
        })}
      </div>
    </div>
  );
}

export function NewSessionModal({
  open,
  initialTab = "fresh",
  prefill = null,
  snapshot,
  defaultModes = null,
  engineSettings = null,
  sshHosts = [],
  chatgroupLocalOnly = false,
  contacts = [],
  relayUrl = "",
  onClose,
  onCreated,
  onOpenExisting,
  toast,
  onCopyText,
  onLocalLink,
}) {
  const { tr } = useI18n();
  const [tab, setTab] = useState(initialTab);
  const [engine, setEngine] = useState("agy");
  const [sshHost, setSshHost] = useState("");
  const [cwd, setCwd] = useState("");
  const [title, setTitle] = useState("");
  const [project, setProject] = useState("");
  const [options, setOptions] = useState({});
  const [model, setModel] = useState("");
  const [mode, setMode] = useState("auto");
  const [effort, setEffort] = useState("");
  const [autoApprove, setAutoApprove] = useState(true);
  const [prompt, setPrompt] = useState("");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const cwdInputRef = useRef(null);
  const newBackdrop = useBackdropClose(onClose);
  const previewBackdrop = useBackdropClose(() => setPreviewData(null));

  // Directory browser
  const [showBrowser, setShowBrowser] = useState(false);
  const [dirData, setDirData] = useState({ current: "", parent: "", entries: [], recent: [] });

  // On-demand OpenCode model catalog (avoids chicken-and-egg before first ACP session)
  const [probedOcModels, setProbedOcModels] = useState([]);
  const [loadingOcModels, setLoadingOcModels] = useState(false);
  const ocProbedOnceRef = useRef(false);

  // Adopt / Discover list
  const [discovered, setDiscovered] = useState([]);
  const [loadingDisc, setLoadingDisc] = useState(false);
  const [discQuery, setDiscQuery] = useState("");
  const [discEngine, setDiscEngine] = useState("all");
  const [confirmDelSid, setConfirmDelSid] = useState(null);
  const [confirmForceSid, setConfirmForceSid] = useState(null);
  const [busySid, setBusySid] = useState(null);

  // Read-only preview modal inside adopt
  const [previewData, setPreviewData] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);

  // Multi-agent group room create / join tab
  const [groupTitle, setGroupTitle] = useState("");
  const [groupAllowed, setGroupAllowed] = useState("");
  const [groupJoinLink, setGroupJoinLink] = useState("");
  const [groupBusy, setGroupBusy] = useState(false);

  useEffect(() => {
    if (!open) return;
    setTab(initialTab);
    setConfirmDelSid(null);
    setConfirmForceSid(null);
    setPreviewData(null);
    setShowBrowser(false);
    setProbedOcModels([]);
    setLoadingOcModels(false);
    ocProbedOnceRef.current = false;
    setOptions({});
    setGroupTitle("");
    setGroupAllowed("");
    setGroupJoinLink("");
    setGroupBusy(false);
    // Silently preload home dir & recent folders so cwd is optional (never blocks non-technical users)
    api("/api/fs/dirs")
      .then((d) => setDirData((prev) => (prev.current ? prev : d)))
      .catch(() => {});
    if (prefill) {
      setTitle(prefill.title || "");
      setProject(prefill.project || "");
      setPrompt(prefill.prompt || "");
      const nextEng = prefill.engine || "agy";
      const nextSsh = String(prefill.ssh_host || "").trim();
      setSshHost(nextSsh);
      const defs = resolveEngineDefaults(nextEng, engineSettings, defaultModes, snapshot);
      const sshDefCwd = nextSsh ? (sshHosts.find((h) => h.id === nextSsh)?.default_cwd || "") : "";
      setCwd(prefill.cwd || sshDefCwd || defs.cwd || "");
      setEngine(nextEng);
      const nextModel = prefill.model || defs.model || "";
      setModel(nextModel);
      // Preserve source session mode inheritance when prefill.mode is set; otherwise fall back to engine/system default.
      setMode(prefill.mode || defs.mode);
      setEffort(prefill.reasoning_effort || defs.effort || "");
      setAutoApprove(defs.autoApprove);
      setOptions(nextEng === "codex" && !prefill.model ? defs.options : {});
      setShowAdvanced(Boolean(prefill.engine && prefill.engine !== "agy"));
    } else {
      const entries = getSnapshotEngines(snapshot);
      const visibleIds = entries.filter((item) => isEnginePickerVisible(item, snapshot, engineSettings)).map((item) => item.id);
      const avail = visibleIds.length > 0 ? visibleIds : entries.map((item) => item.id);
      const nextEng = avail.includes(engine) ? engine : avail[0] || "agy";
      const defs = resolveEngineDefaults(nextEng, engineSettings, defaultModes, snapshot);
      setTitle("");
      setProject("");
      setPrompt("");
      setSshHost("");
      setEngine(nextEng);
      setModel(defs.model);
      setMode(defs.mode);
      setEffort(defs.effort);
      setAutoApprove(defs.autoApprove);
      setOptions(defs.options);
      setCwd(defs.cwd);
      setShowAdvanced(false);
    }
  }, [open, initialTab, prefill, defaultModes, engineSettings]);

  useEffect(() => {
    if (open && tab === "adopt") {
      loadDiscovered(discEngine);
    }
  }, [open, tab, discEngine]);

  const models = getEngineModels(snapshot, engine, null, probedOcModels);
  const modes = getEngineModes(snapshot, engine);
  const newEfforts = getEngineEfforts(snapshot, engine, model);

  async function fetchOpenCodeModels(forceRefresh = false) {
    if (loadingOcModels) return;
    setLoadingOcModels(true);
    try {
      const data = await api(`/api/opencode/models?refresh=${forceRefresh ? "1" : "0"}`);
      const list = Array.isArray(data?.models) ? data.models : [];
      if (list.length > 0) {
        setProbedOcModels(list);
      } else if (forceRefresh) {
        toast(
          tr("未探测到 OpenCode 模型，请确认本机已安装并配置 opencode", "No OpenCode models detected. Please ensure opencode is installed and configured locally"),
          "warn"
        );
      }
    } catch (err) {
      if (forceRefresh) toast(tr(`刷新 OpenCode 模型失败: ${err.message}`, `Failed to refresh OpenCode models: ${err.message}`), "warn");
    } finally {
      setLoadingOcModels(false);
    }
  }

  useEffect(() => {
    if (!open || engine !== "opencode") return;
    if ((snapshot?.opencode_models || []).length > 0 || probedOcModels.length > 0 || ocProbedOnceRef.current) return;
    ocProbedOnceRef.current = true;
    fetchOpenCodeModels(false);
  }, [open, engine, snapshot?.opencode_models?.length, probedOcModels.length]);

  if (!open) return null;

  async function loadDir(path = "", targetSsh = sshHost) {
    try {
      const q = new URLSearchParams({ path: path || "" });
      if (targetSsh) q.set("ssh_host", targetSsh);
      const data = await api(`/api/fs/dirs?${q.toString()}`);
      setDirData(data);
    } catch (err) {
      toast(tr(`读取目录失败: ${err.message}`, `Failed to read directory: ${err.message}`), "warn");
    }
  }

  async function loadDiscovered(targetEngine = discEngine) {
    setLoadingDisc(true);
    try {
      const data = await api(`/api/discover/sessions?limit=60&engine=${encodeURIComponent(targetEngine)}`);
      setDiscovered(data.sessions || []);
    } catch (err) {
      toast(tr(`扫描历史对话失败: ${err.message}`, `Failed to scan local sessions: ${err.message}`), "warn");
    } finally {
      setLoadingDisc(false);
    }
  }

  async function handleCreateFresh(e) {
    e?.preventDefault?.();
    if (submitting) return;
    setSubmitting(true);
    try {
      let effectiveCwd = cwd.trim();
      if (!effectiveCwd && !sshHost) {
        effectiveCwd = dirData.home || "";
        if (!effectiveCwd) {
          const fsInfo = await api("/api/fs/dirs").catch(() => ({}));
          effectiveCwd = fsInfo?.home || fsInfo?.current || "";
        }
      }
      const cleanPrompt = prompt.trim();
      const autoTitle =
        title.trim() ||
        (cleanPrompt ? cleanPrompt.split(/\r?\n/)[0].trim().slice(0, 24) : "");
      const rec = await api("/api/managed/new", {
        method: "POST",
        body: JSON.stringify({
          engine,
          ssh_host: sshHost || "",
          cwd: effectiveCwd,
          title: autoTitle,
          project: project.trim(),
          model: model || null,
          ...(engine === 'codex' ? options : {}),
          mode,
          reasoning_effort: newEfforts.some((ef) => ef.id === effort) ? effort : null,
          prompt: cleanPrompt || null,
          auto_approve: autoApprove,
        }),
      });
      setTitle("");
      setProject("");
      setPrompt("");
      onClose();
      await onCreated(rec.work_id);
      toast(
        engine === "agy"
          ? tr("新对话已创建", "New session created")
          : tr(`${engineDisplayName(engine, snapshot)} 新对话已就绪`, `New ${engineDisplayName(engine, snapshot)} session ready`)
      );
    } catch (err) {
      toast(tr(`创建失败: ${err.message}`, `Creation failed: ${err.message}`), "warn");
    } finally {
      setSubmitting(false);
    }
  }

  async function handlePreview(s) {
    setPreviewLoading(true);
    setPreviewData({ loading: true, session_id: s.session_id, title: s.title });
    try {
      const pv = await api(`/api/sessions/${encodeURIComponent(s.session_id)}/preview?engine=${encodeURIComponent(s.engine || "")}&limit=30`);
      setPreviewData(pv);
    } catch (err) {
      setPreviewData({ error: err.message, session_id: s.session_id, title: s.title });
    } finally {
      setPreviewLoading(false);
    }
  }

  async function handleAdopt(s, releasePid = null) {
    if (s.external_pid && s.external_active && releasePid && confirmForceSid !== s.session_id) {
      setConfirmForceSid(s.session_id);
      setTimeout(() => setConfirmForceSid((cur) => (cur === s.session_id ? null : cur)), 3500);
      return;
    }
    setBusySid(s.session_id);
    try {
      const rec = await api("/api/managed/adopt", {
        method: "POST",
        body: JSON.stringify({
          session_id: s.session_id,
          engine: s.engine || "agy",
          cwd: s.cwd || "",
          title: s.title || "",
          project: s.project || "",
          auto_approve: true,
          release_pid: releasePid,
        }),
      });
      onClose();
      await onCreated(rec.work_id);
      toast(
        releasePid
 ? tr(`已关闭旧终端 PID ${releasePid} 并接入`, `Closed old terminal PID ${releasePid} and adopted`)
 : tr("已接入托管列表", "Adopted into workspace")
      );
    } catch (err) {
      toast(tr(`接入失败: ${err.message}`, `Adopt failed: ${err.message}`), "warn");
    } finally {
      setBusySid(null);
      setConfirmForceSid(null);
    }
  }

  async function handleFork(s) {
    setBusySid(s.session_id);
    try {
      const rec = await api("/api/managed/fork", {
        method: "POST",
        body: JSON.stringify({
          session_id: s.session_id,
          engine: s.engine || "agy",
          cwd: s.cwd || "",
          title: s.title || "",
          project: s.project || "",
          auto_approve: true,
        }),
      });
      onClose();
      await onCreated(rec.work_id);
 toast(tr("已 Fork 独立会话并接入托管", "Forked independent session & adopted"));
    } catch (err) {
      toast(tr(`Fork 失败: ${err.message}`, `Fork failed: ${err.message}`), "warn");
    } finally {
      setBusySid(null);
    }
  }

  async function handleDelete(s) {
    if (confirmDelSid !== s.session_id) {
      setConfirmDelSid(s.session_id);
      setTimeout(() => setConfirmDelSid((cur) => (cur === s.session_id ? null : cur)), 3500);
      return;
    }
    setBusySid(s.session_id);
    try {
      await api(`/api/sessions/${encodeURIComponent(s.session_id)}?engine=${encodeURIComponent(s.engine || "agy")}`, {
        method: "DELETE",
      });
      setDiscovered((prev) => prev.filter((x) => x.session_id !== s.session_id));
 toast(tr("已永久删除该会话", "Session permanently deleted"));
    } catch (err) {
      toast(tr(`删除失败: ${err.message}`, `Delete failed: ${err.message}`), "warn");
    } finally {
      setBusySid(null);
      setConfirmDelSid(null);
    }
  }

  const filteredDisc = discovered.filter((s) => {
    const eng = s.engine || "agy";
    if (discEngine !== "all" && eng !== discEngine) return false;
    const q = discQuery.trim().toLowerCase();
    if (!q) return true;
    return [s.title, s.project, s.cwd, s.preview, s.session_id, eng].join(" ").toLowerCase().includes(q);
  });

  return (
    <div className="modal-backdrop" {...newBackdrop}>
      <div className="modal modal-wide">
        <div className="modal-head">
          <h3>
            {prefill?.convertManualItem
              ? <><Icon name="rocket" size={13} /> {tr("转为 AI 对话", " Convert to AI Session")}</>
              : prefill?.sameCwdFrom
              ? <><Icon name="plus" size={13} /> {tr("同目录新建对话", " New Session in Same Folder")}</>
              : tr("+ 新建对话", "+ New Session")}
          </h3>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>
        {prefill?.convertManualItem && (
          <div className="convert-banner">
            {tr("正在把手动任务 ", "Converting manual task ")}
            <strong>{tr(`「${prefill.convertManualItem.title}」`, `"${prefill.convertManualItem.title}"`)}</strong>
            {tr(
              " 转为 AI 对话——直接点下方创建即可，原备忘和草稿会自动带入。",
              " into an AI session — click below to start; existing notes and drafts will carry over."
            )}
          </div>
        )}
        <div className="modal-tabs">
          <button type="button" className={`mtab ${tab === "fresh" ? "active" : ""}`} onClick={() => setTab("fresh")}>
            <Icon name="sparkle" size={14} /> {tr("新建对话", " New Session")}
          </button>
          <button type="button" className={`mtab ${tab === "adopt" ? "active" : ""}`} onClick={() => setTab("adopt")}>
            <Icon name="folder-open" size={14} /> {tr("继续历史对话", " Resume Existing")}
          </button>
          <button type="button" className={`mtab ${tab === "group" ? "active" : ""}`} onClick={() => setTab("group")}>
            <Icon name="users" size={14} /> {tr("多人群聊", " Group Room")}
          </button>
        </div>

        {tab === "fresh" ? (
          <form className="modal-body" onSubmit={handleCreateFresh}>
            <label className="field-label">{tr("想聊什么 / 任务说明", "Prompt / Task Description")}</label>
            <textarea
              rows={3}
              autoFocus
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              onKeyDown={(e) => {
                if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                  e.preventDefault();
                  handleCreateFresh(e);
                }
              }}
              placeholder={tr(
                "输入问题或任务（可留空，Ctrl+Enter 创建）…",
                "Enter a question or task (optional, Ctrl+Enter)…"
              )}
            />

            <label className="field-label">{tr("对话标题（可选）", "Title (Optional)")}</label>
            <input
              type="text"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder={tr("留空将自动命名", "Auto-named if left blank")}
            />

            {Array.isArray(sshHosts) && sshHosts.length > 0 && (
              <>
                <label className="field-label">{tr("运行位置", "Execution Host")}</label>
                <div className="ssh-host-strip">
                  <button
                    type="button"
                    className={`ssh-host-pill ${!sshHost ? "is-active" : ""}`}
                    onClick={() => {
                      setSshHost("");
                      setShowBrowser(false);
                      setCwd(resolveEngineDefaults(engine, engineSettings, defaultModes, snapshot).cwd || "");
                    }}
                  >
                    <Icon name="monitor" size={13} /> {tr("本机", "Local PC")}
                  </button>
                  {sshHosts.map((h) => (
                    <button
                      key={h.id}
                      type="button"
                      className={`ssh-host-pill ${sshHost === h.id ? "is-active" : ""}`}
                      onClick={() => {
                        setSshHost(h.id);
                        setShowBrowser(false);
                        setDirData({ current: "", parent: "", entries: [], recent: [] });
                        setCwd(h.default_cwd || "");
                      }}
                      title={`${h.target}${h.port && Number(h.port) !== 22 ? `:${h.port}` : ""}`}
                    >
                      <Icon name="remote-host" size={13} /> {h.label || h.id}
                    </button>
                  ))}
                </div>
              </>
            )}

            <label className="field-label">
              {sshHost
                ? tr("远程机工作目录（留空使用远程主目录）", "Remote Working Directory (blank = remote $HOME)")
                : tr("关联本地文件夹（可选，一般聊天不用填）", "Working Directory (Optional)")}
            </label>
            <div className="path-input-row">
              <div style={{ position: "relative", flex: 1, display: "flex", alignItems: "center" }}>
                <input
                  ref={cwdInputRef}
                  type="text"
                  value={cwd}
                  onChange={(e) => setCwd(e.target.value)}
                  placeholder={sshHost ? "/home/user/project" : tr("留空默认主目录", "Default home folder")}
                  style={{ width: "100%", paddingRight: cwd ? 28 : undefined }}
                />
                {cwd && (
                  <button
                    type="button"
                    aria-label={tr("清空路径", "Clear path")}
                    title={tr("清空路径", "Clear path")}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => {
                      setCwd("");
                      cwdInputRef.current?.focus();
                    }}
                    style={{
                      position: "absolute",
                      right: 6,
                      background: "transparent",
                      border: "none",
                      color: "var(--text-muted)",
                      cursor: "pointer",
                      fontSize: 13,
                      lineHeight: 1,
                      padding: "2px 4px",
                    }}
                  >
                    <Icon name="close" size={15} />
                  </button>
                )}
              </div>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => {
                  const next = !showBrowser;
                  setShowBrowser(next);
                  if (next) loadDir(cwd);
                }}
              >
                <Icon name="folder" size={14} /> {tr("选择文件夹", " Browse")}
              </button>
            </div>

            {!showBrowser && (dirData.recent || []).length > 0 && (
              <div className="dir-recent-bar" style={{ marginTop: 6 }}>
                {dirData.recent.slice(0, 4).map((p) => (
                  <button
                    key={p}
                    type="button"
                    className={`dir-chip ${cwd === p ? "is-selected" : ""}`}
                    onClick={() => setCwd((cur) => (cur === p ? "" : p))}
                    title={p}
                  >
                    <Icon name="folder" size={14} /> {p.split(/[\\/]/).filter(Boolean).pop() || p}
                  </button>
                ))}
              </div>
            )}

            {showBrowser && (
              <div className="dir-browser">
                <div className="dir-browser-head">
                  <span className="mono muted-sm" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {dirData.current || tr("选择目录", "Choose directory")}
                  </span>
                  <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
                    {dirData.home && dirData.current !== dirData.home && (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => {
                          setCwd(dirData.home);
                          loadDir(dirData.home);
                        }}
                      >
                        <Icon name="home" size={14} /> {tr("主目录", " Home")}
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      disabled={dirData.can_go_up === undefined ? !dirData.current : !dirData.can_go_up}
                      onClick={() => {
                        const target = dirData.parent || "";
                        if (target) setCwd(target);
                        loadDir(target);
                      }}
                    >
                      <Icon name="upload" size={14} /> {tr("上一级", " Up")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={!dirData.current}
                      onClick={() => {
                        if (dirData.current) setCwd(dirData.current);
                        setShowBrowser(false);
                      }}
                    >
                      <Icon name="check" size={14} /> {tr("选定", " Select")}
                    </button>
                  </div>
                </div>
                {(dirData.recent || []).length > 0 && (
                  <div className="dir-recent-bar">
                    {dirData.recent.map((p) => (
                      <button
                        key={p}
                        type="button"
                        className="dir-chip"
                        onClick={() => {
                          setCwd(p);
                          loadDir(p);
                        }}
                      >
                        <Icon name="star" size={14} /> {p}
                      </button>
                    ))}
                  </div>
                )}
                <div className="dir-entries">
                  {(dirData.entries || []).length === 0 ? (
                    <div className="muted-sm" style={{ padding: "10px 12px" }}>
                      {tr("当前目录下无子文件夹，可直接点右上角「选定」使用此路径。", "No subfolders here. Click \"Select\" above to use this directory.")}
                    </div>
                  ) : (
                    (dirData.entries || []).map((p) => {
                      const label = p.split(/[\\/]/).filter(Boolean).pop() || p;
                      return (
                        <div
                          key={p}
                          className="dir-entry"
                          title={p}
                          onClick={() => {
                            setCwd(p);
                            loadDir(p);
                          }}
                        >
                          <Icon name="folder" size={14} /> {label}
                        </div>
                      );
                    })
                  )}
                </div>
              </div>
            )}

            <button
              type="button"
              className="new-adv-toggle"
              onClick={() => setShowAdvanced((v) => !v)}
            >
              <span>{showAdvanced ? tr("▾ 收起更多设置", "▾ Hide Advanced") : tr("▸ 更多设置", "▸ More Options")}</span>
              <span className="muted-sm">
                {engineDisplayName(engine)} · {model || tr("默认模型", "Default model")} · {(modes.find((m) => m.id === mode)?.name || mode)}
              </span>
            </button>

            {showAdvanced && (
              <div className="new-adv-panel">
                <label className="field-label">{tr("AI 引擎", "AI Engine")}</label>
                <div className="engine-switch-row">
                  {(() => {
                    const allEngs = getSnapshotEngines(snapshot).map((e) => ({
                      id: e.id,
                      icon: e.id === "agy" ? "swarm" : (e.icon || "plug"),
                      label: e.name || engineDisplayName(e.id, snapshot),
                      entry: e,
                    }));
                    const filtered = allEngs.filter(
                      (item) =>
                        isEnginePickerVisible(item.entry, snapshot, engineSettings) ||
                        item.id === engine ||
                        item.id === prefill?.engine
                    );
                    const list = filtered.length > 0 ? filtered : allEngs;
                    const switchEngine = (nextEng) => {
                      const prevDefaultCwd = String(engineSettings?.[engine]?.default_cwd || "").trim();
                      const defs = resolveEngineDefaults(nextEng, engineSettings, defaultModes, snapshot);
                      setEngine(nextEng);
                      setModel(defs.model);
                      setOptions(defs.options);
                      setMode(defs.mode);
                      setEffort(defs.effort);
                      setAutoApprove(defs.autoApprove);
                      if (!prefill?.cwd && (!cwd.trim() || cwd.trim() === prevDefaultCwd)) {
                        setCwd(defs.cwd);
                      }
                    };
                    return list.map((item) => (
                      <button
                        key={item.id}
                        type="button"
                        className={`engine-opt ${engine === item.id ? "active" : ""}`}
                        onClick={() => switchEngine(item.id)}
                      >
                        <Icon name={item.icon} size={14} /> {item.label}
                      </button>
                    ));
                  })()}
                </div>

                <div className="two-col">
                  <div>
                    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 6 }}>
                      <label className="field-label" style={{ marginBottom: 0 }}>{tr("模型", "Model")}</label>
                      {engine === "opencode" && (
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          style={{ padding: "1px 6px", fontSize: 11 }}
                          disabled={loadingOcModels}
                          onClick={() => fetchOpenCodeModels(true)}
                          title={tr("从本机 OpenCode CLI 重新探测可用模型列表", "Re-probe available models from local OpenCode CLI")}
                        >
                          {loadingOcModels ? tr("探测中…", "Probing…") : tr("↻ 刷新", "↻ Refresh")}
                        </button>
                      )}
                    </div>
                    <select value={model} onChange={(e) => {
                      setModel(e.target.value);
                      setEffort("");
                      setOptions({});
                    }} style={{ marginTop: 4 }}>
                      <option value="">
                        {engine === "opencode" && loadingOcModels && models.length === 0
                          ? tr("正在探测 OpenCode 模型…", "Probing OpenCode models…")
                          : tr(`默认（跟随 ${engineDisplayName(engine)} 设置）`, `Default (${engineDisplayName(engine)} setting)`)}
                      </option>
                      {models.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.name}
                        </option>
                      ))}
                    </select>
                    {engine === 'codex' && (
                      <div style={{ display: 'flex', gap: 6, marginTop: 6, flexWrap: 'wrap' }}>
                        <CodexOptions
                          models={models}
                          model={model}
                          settings={options}
                          patch={(change) => setOptions((old) => ({ ...old, ...change }))}
                        />
                      </div>
                    )}
                  </div>
                  <div>
                    <label className="field-label">{tr("执行权限", "Execution Mode")}</label>
                    <select value={mode} onChange={(e) => setMode(e.target.value)}>
                      {modes.map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.name}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {newEfforts.length > 0 && (
                  <div>
                    <label className="field-label">{tr("思考强度 (Effort)", "Thinking Level / Effort")}</label>
                    <select value={effort} onChange={(e) => setEffort(e.target.value)}>
                      <option value="">
                        {tr(`默认（跟随 ${engineDisplayName(engine)} 设置）`, `Default (${engineDisplayName(engine)} config)`)}
                      </option>
                      {newEfforts.map((ef) => (
                        <option key={ef.id} value={ef.id}>
                          {ef.name}
                        </option>
                      ))}
                    </select>
                  </div>
                )}

                <div>
                  <label className="field-label">{tr("分组标签（可选）", "Project Group (Optional)")}</label>
                  <input
                    type="text"
                    value={project}
                    onChange={(e) => setProject(e.target.value)}
                    placeholder={tr("默认按文件夹归类", "Auto-grouped by folder")}
                  />
                </div>

                <label className="eng-toggle-row" style={{ marginTop: 2 }}>
                  <input
                    type="checkbox"
                    checked={autoApprove}
                    onChange={(e) => setAutoApprove(e.target.checked)}
                  />
                  <span style={{ fontSize: 12.5 }}>
                    {tr("自动审批工具调用（关闭后每次写文件/跑命令需确认）", "Auto-approve tool calls (prompt before writes/commands when off)")}
                  </span>
                </label>
              </div>
            )}

            <div className="modal-actions">
              <button type="button" className="btn btn-ghost" onClick={onClose}>
                {tr("取消", "Cancel")}
              </button>
              <button type="submit" className="btn btn-primary" disabled={submitting}>
                {submitting
                  ? tr("启动中…", "Starting…")
                  : prefill?.convertManualItem
                  ? <><Icon name="rocket" size={13} /> {tr("转换并打开", " Convert & Open")}</>
                  : <><Icon name="sparkle" size={13} /> {tr("开始对话", " Start Session")}</>}
              </button>
            </div>
          </form>
        ) : tab === "group" ? (
          <div className="modal-body" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
            <form
              style={{ display: "flex", flexDirection: "column", gap: 8 }}
              onSubmit={async (e) => {
                e.preventDefault();
                const name = groupTitle.trim();
                if (!name || groupBusy) return;
                setGroupBusy(true);
                try {
                  const allowed_nodes = [...new Set(groupAllowed.split(/[,，\s]+/).filter(Boolean))];
                  const client_id = crypto.randomUUID?.() || `cg-${Date.now()}-${Math.random().toString(36).slice(2)}`;
                  const res = await api("/api/chatgroup", {
                    method: "POST",
                    body: JSON.stringify({ op: "create", title: name, allowed_nodes, client_id }),
                  });
                  if (res?.token) {
                    onClose();
                    window.location.href = appUrl(`?chatgroup=${encodeURIComponent(res.token)}`);
                  }
                } catch (err) {
                  toast(tr(`创建群聊失败: ${err.message}`, `Failed to create room: ${err.message}`), "warn");
                } finally {
                  setGroupBusy(false);
                }
              }}
            >
              <label className="field-label">{tr("新建多人群聊房间", "Create Multi-Agent Group Room")}</label>
              <input
                type="text"
                maxLength={80}
                value={groupTitle}
                onChange={(e) => setGroupTitle(e.target.value)}
                placeholder={tr("例如：渲染方案讨论", "e.g., Rendering Architecture")}
              />
              {!chatgroupLocalOnly && (
                <>
                  <label className="field-label">{tr("允许加入的节点（可选，节点@域名，逗号分隔）", "Allowed Nodes (Optional, node@domain, comma-separated)")}</label>
                  <ContactPickerChips
                    contacts={contacts}
                    relayUrl={relayUrl}
                    selected={_parseAddressList(groupAllowed)}
                    onToggle={(addr) => setGroupAllowed((prev) => _toggleAddressInText(prev, addr))}
                  />
                  <input
                    type="text"
                    value={groupAllowed}
                    onChange={(e) => setGroupAllowed(e.target.value)}
                    placeholder={tr("如 alice@example.com, bob@lab.org（留空仅自己）", "e.g., alice@example.com, bob@lab.org (blank = self)")}
                  />
                </>
              )}
              <div style={{ display: "flex", justifyContent: "flex-end" }}>
                <button type="submit" className="btn btn-primary btn-sm" disabled={groupBusy || !groupTitle.trim()}>
                  {groupBusy ? tr("创建中…", "Creating…") : <><Icon name="sparkle" size={13} /> {tr("创建并进入房间", " Create & Enter")}</>}
                </button>
              </div>
            </form>

            <div style={{ borderTop: "1px solid var(--border)", paddingTop: 12 }}>
              <form
                style={{ display: "flex", flexDirection: "column", gap: 8 }}
                onSubmit={async (e) => {
                  e.preventDefault();
                  const raw = groupJoinLink.trim();
                  if (!raw || groupBusy) return;
                  setGroupBusy(true);
                  try {
                    const res = await api("/api/chatgroup", {
                      method: "POST",
                      body: JSON.stringify({ op: "state", room: raw }),
                    });
                    if (res?.token) {
                      onClose();
                      window.location.href = appUrl(`?chatgroup=${encodeURIComponent(res.token)}`);
                    }
                  } catch (err) {
                    toast(tr(`进入房间失败: ${err.message}`, `Failed to join room: ${err.message}`), "warn");
                  } finally {
                    setGroupBusy(false);
                  }
                }}
              >
                <label className="field-label">{tr("加入已有群聊房间", "Join Existing Group Room")}</label>
                <div style={{ display: "flex", gap: 8 }}>
                  <input
                    type="text"
                    value={groupJoinLink}
                    onChange={(e) => setGroupJoinLink(e.target.value)}
                    placeholder={tr("粘贴房间链接或输入 cg_... ID", "Paste room link or cg_... ID")}
                    style={{ flex: 1 }}
                  />
                  <button type="submit" className="btn btn-accent btn-sm" disabled={groupBusy || !groupJoinLink.trim()}>
                    {tr("进入", "Join")}
                  </button>
                </div>
              </form>
            </div>
          </div>
        ) : (
          <div className="modal-body">
            <div className="adopt-search-row">
              <input
                type="search"
                value={discQuery}
                onChange={(e) => setDiscQuery(e.target.value)}
                placeholder={tr("搜索本机 agy / Codex 历史…", "Search local agy / Codex sessions…")}
              />
              <select value={discEngine} onChange={(e) => setDiscEngine(e.target.value)} style={{ width: "auto", minWidth: 108 }}>
                <option value="all">{tr("全部引擎", "All Engines")}</option>
                {getSnapshotEngines(snapshot)
                  .filter((e) => isEnginePickerVisible(e, snapshot, engineSettings))
                  .map((e) => (
                    <option key={e.id} value={e.id}>
                      {e.name || engineDisplayName(e.id, snapshot)}
                    </option>
                  ))}
              </select>
              <button type="button" className="btn btn-sm btn-ghost" onClick={() => loadDiscovered(discEngine)}>
                ↻
              </button>
            </div>

            <div className="discover-list">
              {loadingDisc ? (
                <div className="muted-sm">{tr("正在扫描本机历史对话…", "Scanning local session history…")}</div>
              ) : filteredDisc.length === 0 ? (
                <div className="muted-sm">{tr("没有匹配的历史对话。", "No matching local sessions found.")}</div>
              ) : (
                filteredDisc.map((s) => {
                  const sEng = s.engine || "agy";
                  const busy = busySid === s.session_id;
                  return (
                    <div key={s.session_id} className="discover-row">
                      <div className="discover-info">
                        <div className="discover-title">
                          <span className={`tag-chip engine-${sEng}`}>
                            <Icon name={sEng === "agy" ? "swarm" : engineIconName(sEng, snapshot)} size={12} /> {engineDisplayName(sEng, snapshot)}
                          </span>
                          {s.is_subagent ? <span className="tag-chip"><Icon name="bot" size={14} /> {tr("子Agent", " Subagent")}</span> : null}
                          <span>{s.title}</span>
                          {s.external_pid ? (
                            <span className={`discover-ext-badge ${s.external_active ? "hot" : ""}`}>
                              {s.external_active
                                ? <><Icon name="bolt" size={13} /> {tr(`PID ${s.external_pid} 运行中`, ` PID ${s.external_pid} Running`)}</>
                                : <><Icon name="laptop" size={13} /> {tr(`PID ${s.external_pid} 待机`, ` PID ${s.external_pid} Idle`)}</>}
                            </span>
                          ) : null}
                        </div>
                        <div className="discover-meta">
                          {s.project} {s.cwd ? `· ${s.cwd}` : ""} · {fmtRelative(s.updated_at)}
                          {s.message_count
                            ? tr(` · ${s.message_count} 条消息`, ` · ${s.message_count} msgs`)
                            : s.step_count
                            ? tr(` · ${s.step_count} 步`, ` · ${s.step_count} steps`)
                            : ""}
                        </div>
                        {s.preview ? <div className="discover-preview">{s.preview}</div> : null}
                      </div>
                      <div className="card-quick-actions">
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => handlePreview(s)}>
                          <Icon name="eye" size={14} /> {tr("预览", " Preview")}
                        </button>
                        {s.already_managed ? (
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            onClick={() => {
                              onClose();
                              onOpenExisting(s.session_id);
                            }}
                          >
                            {tr("已托管 · 打开", "Managed · Open")}
                          </button>
                        ) : s.external_pid && s.external_active ? (
                          <>
                            <button type="button" className="btn btn-xs btn-primary" disabled={busy} onClick={() => handleFork(s)}>
                              <Icon name="branch" size={14} /> Fork
                            </button>
                            <button
                              type="button"
                              className="btn btn-xs btn-danger"
                              disabled={busy}
                              onClick={() => handleAdopt(s, s.external_pid)}
                            >
                              {confirmForceSid === s.session_id ? tr("确认关终端?", "Kill & Take Over?") : tr("强制接管", "Force Takeover")}
                            </button>
                          </>
                        ) : s.external_pid ? (
                          <>
                            <button
                              type="button"
                              className="btn btn-xs btn-primary"
                              disabled={busy}
                              onClick={() => handleAdopt(s, s.external_pid)}
                            >
                              {tr("关旧终端接管", "Close Old & Adopt")}
                            </button>
                            <button type="button" className="btn btn-xs btn-ghost" disabled={busy} onClick={() => handleFork(s)}>
                              <Icon name="branch" size={14} /> Fork
                            </button>
                          </>
                        ) : (
                          <>
                            <button type="button" className="btn btn-xs btn-primary" disabled={busy} onClick={() => handleAdopt(s, null)}>
                              {tr("接入继续", "Adopt")}
                            </button>
                            <button type="button" className="btn btn-xs btn-ghost" disabled={busy} onClick={() => handleFork(s)}>
                              <Icon name="branch" size={14} /> Fork
                            </button>
                          </>
                        )}
                        <button type="button" className="btn btn-xs btn-danger" disabled={busy} onClick={() => handleDelete(s)}>
                          {confirmDelSid === s.session_id ? tr("确认删除?", "Confirm?") : <Icon name="trash" size={13} />}
                        </button>
                      </div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        )}
      </div>

      {/* Nested Read-Only Preview Modal */}
      {previewData && (
        <div className="modal-backdrop" style={{ zIndex: 75 }} {...previewBackdrop}>
          <div className="modal modal-wide">
            <div className="modal-head">
              <h3><Icon name="eye" size={14} /> {previewData.title || previewData.session_id?.slice(0, 8)}</h3>
              <button type="button" className="btn btn-sm btn-icon" onClick={() => setPreviewData(null)}>
                <Icon name="close" size={15} />
              </button>
            </div>
            <div className="modal-body">
              {previewLoading || previewData.loading ? (
                <div className="muted-sm">{tr("正在只读读取会话记录…", "Loading read-only session preview…")}</div>
              ) : previewData.error ? (
                <div className="msg-bubble-error">{previewData.error}</div>
              ) : (
                <>
                  <div className="card-meta-tags">
                    <span className={`tag-chip engine-${String(previewData.engine || "agy").toLowerCase()}`}>
                      <Icon name={engineIconName(previewData.engine, snapshot)} size={12} />{" "}
                      {engineDisplayName(previewData.engine, snapshot)}
                    </span>
                    {previewData.is_subagent ? <span className="tag-chip"><Icon name="bot" size={14} /> {tr("子Agent", " Subagent")}</span> : null}
                    <span className="tag-chip">{previewData.project || tr("未归类", "Uncategorized")}</span>
                    {previewData.cwd ? <span className="tag-chip mono">{previewData.cwd}</span> : null}
                    <span className="tag-chip">
                      {tr(`${previewData.message_count || 0} 条消息`, `${previewData.message_count || 0} msgs`)}
                    </span>
                  </div>
                  <div
                    className="preview-messages-box"
                    onClick={(e) => {
                      const localLink = e.target.closest("a.md-local-link, a[href^='file:']");
                      if (localLink) {
                        e.preventDefault();
                        onLocalLink?.(localLink.dataset.localUrl || localLink.getAttribute("href"), Boolean(e.shiftKey));
                      }
                    }}
                  >
                    {(previewData.messages || []).length === 0 ? (
                      <div className="empty-state">{tr("该会话暂无可展示的文本消息。", "No displayable text messages in this session.")}</div>
                    ) : (
                      previewData.messages.map((m, idx) => <SingleMessage key={m.id || idx} msg={m} onCopyText={onCopyText} />)
                    )}
                  </div>
                </>
              )}
              <div className="modal-actions">
                <button type="button" className="btn btn-primary" onClick={() => setPreviewData(null)}>
                  {tr("关闭预览", "Close Preview")}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export function ManualTaskModal({ open, onClose, onCreated, toast }) {
  const { tr } = useI18n();
  const [title, setTitle] = useState("");
  const [project, setProject] = useState("");
  const [priority, setPriority] = useState("normal");
  const [note, setNote] = useState("");
  const [idea, setIdea] = useState("");
  const manualBackdrop = useBackdropClose(onClose);
  if (!open) return null;

  async function handleSubmit(e) {
    e.preventDefault();
    if (!title.trim()) return;
    try {
      const rec = await api("/api/manual-tasks", {
        method: "POST",
        body: JSON.stringify({
          title: title.trim(),
          project: project.trim() || tr("个人计划", "Personal"),
          priority,
          current_status_note: note.trim(),
          first_idea: idea.trim(),
        }),
      });
      setTitle("");
      setProject("");
      setNote("");
      setIdea("");
      onClose();
      await onCreated(rec.work_id);
 toast(tr("已新建手动任务卡", "Manual task card created"));
    } catch (err) {
      toast(tr(`创建失败: ${err.message}`, `Creation failed: ${err.message}`), "warn");
    }
  }

  return (
    <div className="modal-backdrop" {...manualBackdrop}>
      <div className="modal">
        <div className="modal-head">
          <h3><Icon name="file-text" size={14} /> {tr("新建手动任务卡（无 Agent）", " New Manual Task Card (No Agent)")}</h3>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>
        <form className="modal-body" onSubmit={handleSubmit}>
          <label className="field-label">{tr("标题", "Title")}</label>
          <input
            type="text"
            required
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            placeholder={tr("例如：规划下周渲染管线评审", "e.g., Plan next week's render pipeline review")}
          />
          <div className="two-col">
            <div>
              <label className="field-label">{tr("项目", "Project")}</label>
              <input
                type="text"
                value={project}
                onChange={(e) => setProject(e.target.value)}
                placeholder={tr("个人计划", "Personal")}
              />
            </div>
            <div>
              <label className="field-label">{tr("优先级", "Priority")}</label>
              <select value={priority} onChange={(e) => setPriority(e.target.value)}>
                <option value="normal">{tr("普通", "Normal")}</option>
                <option value="high">{tr("高", "High")}</option>
                <option value="low">{tr("低", "Low")}</option>
              </select>
            </div>
          </div>
          <label className="field-label">{tr("现状 / 备注", "Status / Notes")}</label>
          <textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} />
          <label className="field-label">{tr("第一条想法", "First Idea / Draft")}</label>
          <textarea rows={2} value={idea} onChange={(e) => setIdea(e.target.value)} />
          <div className="modal-actions">
            <button type="button" className="btn btn-ghost" onClick={onClose}>
              {tr("取消", "Cancel")}
            </button>
            <button type="submit" className="btn btn-primary">
              {tr("创建", "Create")}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function SettingsModal({
  open,
  initialTab = "general",
  onClose,
  snapshot,
  agenticModel,
  onChangeAgenticModel,
  defaultModes = null,
  onChangeDefaultMode,
  engineSettings = null,
  engineDiagnostics = null,
  engineSettingsLoading = false,
  onRefreshEngineSettings,
  onUpdateEngineSettings,
  onInstallAssistDispatched,
  sshHosts = [],
  onRefreshSshHosts,
  assistantEngineCfg,
  onChangeAssistantEngine,
  opencodeModels = [],
  opencodeModelsLoading = false,
  onRefreshOpenCodeModels,
  healthInfo,
  appVersion = "",
  theme = "dark",
  onToggleTheme,
  onReloadUi,
  onLogout,
  browserNotifPerm = "unsupported",
  browserNotifEnabled = true,
  onRequestBrowserNotif,
  onStopDaemon,
  onOpenStyleMirror,
  drainState,
  otaStatus: externalOtaStatus = null,
  onOtaStatusChange,
  onDelegateOtaToAssistant,
  otaDelegating = false,
  onArmDrain,
  onCancelDrain,
  remoteMode,
  undercover = false,
  pluginsState,
  onPackApplied,
}) {
  const { lang, langMode, setLangMode, tr } = useI18n();
  const [activeTab, setActiveTab] = useState(initialTab || "general");
  const [otaInfo, setOtaInfo] = useState(externalOtaStatus);
  const [otaBusy, setOtaBusy] = useState(false);
  const [otaMsg, setOtaMsg] = useState("");
  const [forceRelayPref, setForceRelayState] = useState(() => getForceRelayPref());
  const [e2eeInfo, setE2eeInfo] = useState(null);
  const [e2eeUnavailable, setE2eeUnavailable] = useState(false);
  const [e2eeCanManage, setE2eeCanManage] = useState(false);
  const [e2eeEditOpen, setE2eeEditOpen] = useState(false);
  const [e2eePass1, setE2eePass1] = useState("");
  const [e2eePass2, setE2eePass2] = useState("");
  const [e2eeAck, setE2eeAck] = useState(false);
  const [e2eeBusy, setE2eeBusy] = useState(false);
  const [e2eeMsg, setE2eeMsg] = useState({ ok: false, text: "" });
  const [totpSetup, setTotpSetup] = useState(null);
  const [totpCode, setTotpCode] = useState("");
  const [packBusy, setPackBusy] = useState(false);
  const [packMsg, setPackMsg] = useState({ ok: false, text: "" });
  const packInputRef = useRef(null);
  const [pluginBusy, setPluginBusy] = useState(false);
  const [pluginMsg, setPluginMsg] = useState({ ok: false, text: "" });
  const pluginInputRef = useRef(null);
  const [pwOpen, setPwOpen] = useState(false);
  const [curPw, setCurPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [confirmPw, setConfirmPw] = useState("");
  const [pwBusy, setPwBusy] = useState(false);
  const [pwMsg, setPwMsg] = useState({ ok: false, text: "" });
  const [relayAuthMe, setRelayAuthMe] = useState(null);
  const settingsBackdrop = useBackdropClose(onClose);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    setActiveTab(initialTab || "general");
    setOtaMsg("");
    setE2eeUnavailable(false);
    setE2eeEditOpen(false);
    setE2eePass1("");
    setE2eePass2("");
    setE2eeAck(false);
    setTotpSetup(null);
    setTotpCode("");
    setE2eeMsg({ ok: false, text: "" });
    onRefreshEngineSettings?.(false);
    onRefreshSshHosts?.();
    api("/api/e2ee/config")
      .then((res) => {
        if (alive && res) {
          setE2eeInfo(res);
          setE2eeUnavailable(false);
          setE2eeCanManage(Boolean(res.can_manage));
        }
      })
      .catch(() => {
        api("/api/e2ee/status")
          .then((res) => {
            if (alive && res) {
              setE2eeInfo(res);
              setE2eeUnavailable(false);
              setE2eeCanManage(false);
            }
          })
          .catch(() => {
            if (alive) setE2eeUnavailable(true);
          });
      });
    setPackMsg({ ok: false, text: "" });
    setPluginMsg({ ok: false, text: "" });
    setPwOpen(false);
    setCurPw("");
    setNewPw("");
    setConfirmPw("");
    setPwMsg({ ok: false, text: "" });
    if (remoteMode) {
      api("/api/auth/me")
        .then((d) => {
          if (alive) setRelayAuthMe(d);
        })
        .catch(() => {});
    }
    api("/api/update/status")
      .then((res) => {
        if (alive) {
          setOtaInfo(res);
          onOtaStatusChange?.(res);
        }
      })
      .catch(() => {});
    pluginsState?.refreshPlugins?.();
    return () => {
      alive = false;
    };
  }, [open]);

  if (!open) return null;

  const handleImportPlugin = async (e) => {
    const file = e.target.files?.[0];
    if (pluginInputRef.current) pluginInputRef.current.value = "";
    if (!file) return;
    setPluginBusy(true);
    setPluginMsg({ ok: false, text: "" });
    try {
      const buf = await file.arrayBuffer();
      const res = await fetch(appUrl("/api/plugins/import"), {
        method: "POST",
        headers: { "Content-Type": "application/zip" },
        body: buf,
        credentials: "same-origin",
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data?.detail || tr(`导入失败 (${res.status})`, `Import failed (${res.status})`));
      await pluginsState?.refreshPlugins?.(data?.plugins);
      const name = data?.plugin?.name || data?.plugin?.id || file.name;
      setPluginMsg({ ok: true, text: tr(`已安装并加载插件「${name}」`, `Installed & loaded plugin "${name}"`) });
    } catch (err) {
      setPluginMsg({ ok: false, text: err.message || tr("导入插件失败", "Failed to import plugin") });
    } finally {
      setPluginBusy(false);
    }
  };

  const handleReloadPlugins = async () => {
    setPluginBusy(true);
    setPluginMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/plugins/reload", { method: "POST" });
      await pluginsState?.refreshPlugins?.(res?.plugins, res?.dir);
      setPluginMsg({
        ok: true,
        text: tr(`已重新扫描插件目录（共 ${res?.plugins?.length || 0} 个）`, `Rescanned plugins directory (${res?.plugins?.length || 0} found)`),
      });
    } catch (err) {
      setPluginMsg({ ok: false, text: err.message || tr("扫描失败", "Scan failed") });
    } finally {
      setPluginBusy(false);
    }
  };

  const handleTogglePlugin = async (plg) => {
    setPluginBusy(true);
    setPluginMsg({ ok: false, text: "" });
    try {
      const next = !plg.enabled;
      const res = await api(`/api/plugins/${encodeURIComponent(plg.id)}/toggle`, {
        method: "POST",
        body: JSON.stringify({ enabled: next }),
      });
      await pluginsState?.refreshPlugins?.(res?.plugins);
      setPluginMsg({
        ok: true,
        text: next
          ? tr(`已启用「${plg.name || plg.id}」`, `Enabled "${plg.name || plg.id}"`)
          : tr(`已停用「${plg.name || plg.id}」`, `Disabled "${plg.name || plg.id}"`),
      });
    } catch (err) {
      setPluginMsg({ ok: false, text: err.message || tr("切换插件状态失败", "Failed to toggle plugin") });
    } finally {
      setPluginBusy(false);
    }
  };

  const handleUninstallPlugin = async (plg) => {
    if (
      !window.confirm(
        tr(
          `确定卸载插件「${plg.name || plg.id}」吗？\n（仅删除 data/plugins/${plg.id}，不影响核心代码与数据）`,
          `Uninstall plugin "${plg.name || plg.id}"?\n(Only removes data/plugins/${plg.id}; core code and data are unaffected.)`
        )
      )
    ) {
      return;
    }
    setPluginBusy(true);
    setPluginMsg({ ok: false, text: "" });
    try {
      const res = await api(`/api/plugins/${encodeURIComponent(plg.id)}`, { method: "DELETE" });
      await pluginsState?.refreshPlugins?.(res?.plugins);
      setPluginMsg({ ok: true, text: tr(`已卸载「${plg.name || plg.id}」`, `Uninstalled "${plg.name || plg.id}"`) });
    } catch (err) {
      setPluginMsg({ ok: false, text: err.message || tr("卸载失败", "Uninstall failed") });
    } finally {
      setPluginBusy(false);
    }
  };

  const handleSaveE2eePassphrase = async (e) => {
    e?.preventDefault?.();
    if (e2eeBusy) return;
    if (!e2eePass1 || e2eePass1.length < 8) {
      setE2eeMsg({ ok: false, text: tr("加密口令至少需要 8 个字符", "Passphrase must be at least 8 characters") });
      return;
    }
    if (e2eePass1 !== e2eePass2) {
      setE2eeMsg({ ok: false, text: tr("两次输入的加密口令不一致", "Passphrases do not match") });
      return;
    }
    if (!e2eeAck) {
      setE2eeMsg({
        ok: false,
        text: tr("请先勾选确认：已记牢此口令且知晓开启后远程只能通过全加密通道连接", "Please check the confirmation box first"),
      });
      return;
    }
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/config", {
        method: "POST",
        body: JSON.stringify({ passphrase: e2eePass1, enabled: true, strict: true }),
      });
      setE2eeInfo(res);
      setE2eeCanManage(true);
      setE2eeEditOpen(false);
      setE2eePass1("");
      setE2eePass2("");
      setE2eeAck(false);
      setE2eeMsg({
        ok: true,
        text: tr(
          `已开启端到端全加密（强制仅限全加密通道连接，密钥指纹 ${res.key_id || ""}）。请务必牢记口令！`,
          `Strict E2EE enabled (Key ID ${res.key_id || ""}). Keep your passphrase safe!`
        ),
      });
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("保存失败", "Failed to save") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleBeginTotpSetup = async () => {
    if (e2eeBusy) return;
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/totp/setup", { method: "POST" });
      setTotpSetup(res);
      setTotpCode("");
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("生成 2FA 密钥失败", "Failed to initialize 2FA") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleConfirmTotpSetup = async (e) => {
    e?.preventDefault?.();
    if (e2eeBusy) return;
    const digits = totpCode.replace(/\D/g, "");
    if (digits.length !== 6) {
      setE2eeMsg({ ok: false, text: tr("请输入验证器上的 6 位数字验证码", "Enter the 6-digit code from your authenticator") });
      return;
    }
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/totp/confirm", {
        method: "POST",
        body: JSON.stringify({ code: digits }),
      });
      if (res?.unlock_token) setE2eeUnlockToken(res.unlock_token);
      setE2eeInfo(res);
      setTotpSetup(null);
      setTotpCode("");
      setE2eeMsg({ ok: true, text: tr("已开启 2FA 动态两步验证", "2FA (TOTP) enabled") });
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("激活 2FA 失败", "Failed to activate 2FA") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleDisableTotp = async () => {
    if (e2eeBusy) return;
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/totp/disable", { method: "POST" });
      setE2eeUnlockToken("");
      setE2eeInfo(res);
      setTotpSetup(null);
      setE2eeMsg({ ok: true, text: tr("已关闭 2FA 动态验证", "2FA disabled") });
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("关闭 2FA 失败", "Failed to disable 2FA") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleToggleE2eeStrict = async (nextStrict) => {
    if (e2eeBusy) return;
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/config", {
        method: "POST",
        body: JSON.stringify({ strict: Boolean(nextStrict) }),
      });
      setE2eeInfo(res);
      setE2eeMsg({
        ok: true,
        text: res.strict
          ? tr("已开启「强制全加密」：中继明文请求将被本机直接拒绝（本机 127.0.0.1 仍可直连）", "Strict E2EE enabled: plaintext relay requests are blocked (localhost unaffected)")
          : tr("已切回「兼容模式」：普通中继入口与全加密前端均可访问", "Switched to compatible mode: both standard relay UI and E2EE frontend work"),
      });
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("切换失败", "Toggle failed") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleOpenOrCopyE2eeHandoff = async (mode = "open") => {
    if (e2eeBusy) return;
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/handoff-link", { method: "POST" });
      const url = String(res?.url || "").trim();
      if (!url) throw new Error(tr("未生成有效直达链接", "Failed to build handoff URL"));
      if (mode === "copy") {
        await navigator.clipboard.writeText(url);
        setE2eeMsg({
          ok: true,
          text: tr(
            "已复制免密直达链接（不含加密口令）：发到手机打开后只需输加密口令即可进入",
            "Copied passwordless handoff link (passphrase excluded): open on phone and enter your E2EE passphrase"
          ),
        });
      } else {
        window.open(url, "_blank", "noopener,noreferrer");
        setE2eeMsg({
          ok: true,
          text: tr("已在新标签页打开 GitHub 全加密前端，输入加密口令即可解锁", "Opened GitHub E2EE frontend; enter your passphrase to unlock"),
        });
      }
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("生成直达链接失败", "Failed to generate handoff link") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleDisableE2ee = async () => {
    if (e2eeBusy) return;
    setE2eeBusy(true);
    setE2eeMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/e2ee/config", {
        method: "POST",
        body: JSON.stringify({ disable: true }),
      });
      setE2eeInfo(res);
      setE2eeEditOpen(false);
      setE2eeMsg({ ok: true, text: tr("已关闭端到端全加密", "End-to-End Encryption disabled") });
    } catch (err) {
      setE2eeMsg({ ok: false, text: err?.message || tr("关闭失败", "Disable failed") });
    } finally {
      setE2eeBusy(false);
    }
  };

  const handleCheckUpdate = async () => {
    setOtaBusy(true);
    setOtaMsg("");
    try {
      const res = await api("/api/update/check", { method: "POST" });
      setOtaInfo(res);
      onOtaStatusChange?.(res);
      if (res?.last_error) {
        setOtaMsg(tr(`检查失败：${res.last_error}`, `Check failed: ${res.last_error}`));
      } else if (res?.update_available) {
        setOtaMsg(tr(`发现新版本 ${res.remote?.version || ""}`, `New version available: ${res.remote?.version || ""}`));
      } else if (res?.remote && res.remote.available === false) {
        setOtaMsg(tr("公网中继尚未发布代码包", "No release package published on relay yet"));
      } else {
        setOtaMsg(tr("当前已是最新版本", "Already up to date"));
      }
    } catch (err) {
      setOtaMsg(tr(`检查失败：${err.message}`, `Check failed: ${err.message}`));
    } finally {
      setOtaBusy(false);
    }
  };

  const reloadWithFreshCache = () => {
    try {
      const u = new URL(window.location.href);
      u.searchParams.set("fresh", "1");
      window.location.replace(u.toString());
    } catch (_) {
      window.location.reload();
    }
  };

  const handleApplyUpdate = async () => {
    setOtaBusy(true);
    setOtaMsg(tr("正在下载、校验并更新代码包…", "Downloading, verifying, and applying update…"));
    const prevUiPid = otaInfo?.ui_pid || null;
    try {
      const res = await api("/api/update/apply", {
        method: "POST",
        body: JSON.stringify({ force: false }),
      });
      if (res?.status) setOtaInfo(res.status);
      setOtaMsg(res?.detail || (res?.ok ? tr("更新完成", "Update complete") : tr("更新未执行", "Update skipped")));
      if (res?.ok && !res?.up_to_date) {
        if (res?.restarting_ui) {
          setOtaMsg(
            tr(
              res?.daemon_restart_required
                ? "Web UI（3721）正在重载，等待恢复后自动刷新（底层 3722 请稍后手动或预约重启）…"
                : "Web UI（3721）正在安全重载，等待恢复后自动刷新…",
              res?.daemon_restart_required
                ? "Reloading Web UI (3721)… will refresh once back online (3722 daemon requires manual/graceful restart)."
                : "Reloading Web UI (3721)… will refresh automatically once back online."
            )
          );
          await new Promise((r) => setTimeout(r, 900));
          const deadline = Date.now() + 25000;
          let recovered = false;
          while (Date.now() < deadline) {
            try {
              const st = await api("/api/update/status");
              if (st && ((!prevUiPid && st.current?.version === res.new_version) || (prevUiPid && st.ui_pid && st.ui_pid !== prevUiPid))) {
                recovered = true;
                break;
              }
            } catch (_) {
              // 3721 is restarting; keep polling
            }
            await new Promise((r) => setTimeout(r, 600));
          }
          if (recovered) {
            reloadWithFreshCache();
            return;
          }
          setOtaMsg(tr("Web UI 重载耗时较长，请稍后手动刷新页面。", "Web UI reload is taking longer than expected; please refresh manually."));
        } else if (res?.reload_browser !== false) {
          setTimeout(() => {
            reloadWithFreshCache();
          }, 700);
        }
      }
    } catch (err) {
      setOtaMsg(tr(`更新失败：${err.message}`, `Update failed: ${err.message}`));
    } finally {
      setOtaBusy(false);
    }
  };

  const handleChangePassword = async (e) => {
    e?.preventDefault?.();
    setPwMsg({ ok: false, text: "" });
    if (!curPw) {
      setPwMsg({ ok: false, text: tr("请输入当前连接密码", "Please enter your current password") });
      return;
    }
    if (newPw.trim().length < 6) {
      setPwMsg({ ok: false, text: tr("新密码至少需要 6 位字符", "New password must be at least 6 characters") });
      return;
    }
    if (newPw !== confirmPw) {
      setPwMsg({ ok: false, text: tr("两次输入的新密码不一致", "New passwords do not match") });
      return;
    }
    setPwBusy(true);
    try {
      const res = await api("/api/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          current_password: curPw,
          new_password: newPw.trim(),
        }),
      });
      setCurPw("");
      setNewPw("");
      setConfirmPw("");
      setPwOpen(false);
      setPwMsg({ ok: true, text: res?.detail || tr("连接密码已修改", "Access password updated") });
    } catch (err) {
      setPwMsg({ ok: false, text: err.message || tr("修改密码失败", "Failed to change password") });
    } finally {
      setPwBusy(false);
    }
  };

  const handleExportPack = () => {
    setPackMsg({
      ok: true,
      text: tr("正在打包下载角色包（不含任何 API Key 或聊天记录）…", "Packaging character pack (no API keys or chat history included)…"),
    });
    const a = document.createElement("a");
    a.href = appUrl("/api/character-pack/export");
    a.download = "";
    document.body.appendChild(a);
    a.click();
    a.remove();
  };

  const handleImportPackFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    if (file.size > 25 * 1024 * 1024) {
      setPackMsg({ ok: false, text: tr("角色包不能超过 25MB", "Character pack must be under 25MB") });
      return;
    }
    setPackBusy(true);
    setPackMsg({ ok: false, text: "" });
    try {
      const buf = await file.arrayBuffer();
      const res = await fetch(appUrl("/api/character-pack/import"), {
        method: "POST",
        headers: { "Content-Type": "application/zip" },
        body: buf,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || tr(`导入失败 (HTTP ${res.status})`, `Import failed (HTTP ${res.status})`));
      }
      setPackMsg({ ok: true, text: data.summary || tr("角色包导入成功", "Character pack imported") });
      onPackApplied?.(data);
    } catch (err) {
      setPackMsg({ ok: false, text: err.message || tr("导入失败", "Import failed") });
    } finally {
      setPackBusy(false);
    }
  };

  const handleResetPack = async () => {
    if (
      !window.confirm(
        tr(
          "确定恢复为纯净默认 Swarmunity 工作台（无立绘 + 默认助理风格）吗？",
          "Reset to the clean default Swarmunity workspace (no character art + default assistant style)?"
        )
      )
    )
      return;
    setPackBusy(true);
    setPackMsg({ ok: false, text: "" });
    try {
      const res = await api("/api/character-pack/reset", { method: "POST" });
      setPackMsg({ ok: true, text: res?.summary || tr("已恢复默认工作台", "Reset to default workspace") });
      onPackApplied?.(res);
    } catch (err) {
      setPackMsg({ ok: false, text: err.message || tr("恢复失败", "Reset failed") });
    } finally {
      setPackBusy(false);
    }
  };

  const models = snapshot?.available_models || [];
  const codexModels = snapshot?.codex_models || [];
  const ocModels = opencodeModels.length > 0 ? opencodeModels : snapshot?.opencode_models || [];
  const brand = getBrandAssets(undercover);
  const d = healthInfo?.daemon || {};
  const drainArmed = Boolean(drainState?.armed);
  const drainRestarting = drainState?.phase === "restarting";
  const effEng = assistantEngineCfg?.effective_engine || "agy";
  const effEngLabel = effEng === "codex" ? "Codex" : effEng === "opencode" ? "OpenCode" : "agy";
  const availEng = assistantEngineCfg?.available_engines || {};
  return (
    <div className="modal-backdrop" {...settingsBackdrop}>
      <div className={`modal modal-settings ${activeTab === "engines" ? "is-engines-tab" : ""}`}>
        <div className="modal-head">
          <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
            <h3><Icon name="settings" size={13} /> {tr(`${brand.name}设置`, ` ${brand.name} Settings`)}</h3>
            {appVersion && <span className="tag-chip mono">{appVersion}</span>}
          </div>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>

        <div className="settings-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "general"}
            className={`settings-tab-btn ${activeTab === "general" ? "is-active" : ""}`}
            onClick={() => setActiveTab("general")}
          >
            <Icon name="settings" size={13} />
            <span>{tr("常规", "General")}</span>
            {(otaInfo?.update_available || externalOtaStatus?.update_available) ? (
              <span className="settings-tab-dot is-red" />
            ) : drainArmed ? (
              <span className="settings-tab-dot is-amber" />
            ) : null}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "engines"}
            className={`settings-tab-btn ${activeTab === "engines" ? "is-active" : ""}`}
            onClick={() => setActiveTab("engines")}
          >
            <Icon name="bolt" size={13} />
            <span>{tr("底层引擎", "Engines")}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "security"}
            className={`settings-tab-btn ${activeTab === "security" ? "is-active" : ""}`}
            onClick={() => setActiveTab("security")}
          >
            <Icon name="shield" size={13} />
            <span>{tr("安全与加密", "Security")}</span>
            {e2eeInfo?.enabled && <span className="settings-tab-dot is-jade" />}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "system"}
            className={`settings-tab-btn ${activeTab === "system" ? "is-active" : ""}`}
            onClick={() => setActiveTab("system")}
          >
            <Icon name="package" size={13} />
            <span>{tr("扩展与维护", "System")}</span>
          </button>
        </div>

        <div className="modal-body">
          {activeTab === "general" && (
            <>
          <div className="card-block subtle" style={{ marginBottom: 4 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap", marginBottom: 4 }}>
              <span style={{ fontWeight: 600, fontSize: 13 }}><Icon name="network" size={14} /> {tr("系统语言 / Language", "System Language")}</span>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className={`btn btn-xs ${langMode === "auto" ? "btn-primary" : "btn-ghost"}`}
                  onClick={() => setLangMode("auto")}
                  title={tr("默认跟随系统/浏览器语言", "Follow system/browser language by default")}
                >
                  {tr(`跟随系统 (${lang === "en" ? "EN" : "中文"})`, `System (${lang === "en" ? "EN" : "ZH"})`)}
                </button>
                <button
                  type="button"
                  className={`btn btn-xs ${langMode === "zh" ? "btn-primary" : "btn-ghost"}`}
                  onClick={() => setLangMode("zh")}
                >
                  简体中文
                </button>
                <button
                  type="button"
                  className={`btn btn-xs ${langMode === "en" ? "btn-primary" : "btn-ghost"}`}
                  onClick={() => setLangMode("en")}
                >
                  English
                </button>
              </div>
            </div>
            <div style={{ fontSize: 11.5, color: "var(--muted)", marginBottom: 8 }}>
              {tr(
                "同步作用于界面文案与助理/系统提示词（战报、预判、巡检简报、交接文档等）。",
                "Applies to both UI text and assistant/system prompts (recaps, predictions, briefings, handoffs)."
              )}
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              {onToggleTheme && (
                <button type="button" className="btn btn-xs btn-ghost" onClick={onToggleTheme}>
                  {theme === "light" ? <><Icon name="moon" size={13} /> {tr("深色主题", " Dark Theme")}</> : <><Icon name="sun" size={13} /> {tr("浅色主题", " Light Theme")}</>}
                </button>
              )}
              {onReloadUi && (
                <button type="button" className="btn btn-xs btn-ghost" onClick={onReloadUi}>
                  <Icon name="refresh" size={14} /> {tr("重新加载", " Reload UI")}
                </button>
              )}
              {browserNotifPerm !== "unsupported" && onRequestBrowserNotif && (
                <button
                  type="button"
                  className={`a2a-expect-pill ${
                    browserNotifPerm === "granted" && browserNotifEnabled ? "is-on" : ""
                  }`}
                  onClick={onRequestBrowserNotif}
                  title={
                    browserNotifPerm === "granted"
                      ? browserNotifEnabled
                        ? tr("当前已开启浏览器通知（点击关闭）", "Browser notifications enabled (click to disable)")
                        : tr("当前已关闭浏览器通知（点击开启）", "Browser notifications muted (click to enable)")
                      : browserNotifPerm === "denied"
                      ? tr("浏览器通知已被站点拦截，请在地址栏权限中放行", "Browser notifications blocked; allow in site permissions")
                      : tr("点击开启浏览器桌面通知", "Click to enable desktop notifications")
                  }
                >
                  {browserNotifPerm === "granted"
                    ? browserNotifEnabled
                      ? <><Icon name="bell" size={13} /> {tr("通知已开", " Notifs On")}</>
                      : <><Icon name="bell-off" size={13} /> {tr("通知已关", " Notifs Off")}</>
                    : browserNotifPerm === "denied"
                    ? <><Icon name="ban" size={13} /> {tr("通知被拒", " Blocked")}</>
                    : <><Icon name="bell" size={13} /> {tr("开启通知", " Enable Notifs")}</>}
                </button>
              )}
              {remoteMode && onLogout && (
                <button type="button" className="btn btn-xs btn-ghost" onClick={onLogout}>
                  <Icon name="logout" size={14} /> {tr("退出登录", " Sign Out")}
                </button>
              )}
            </div>
          </div>
          <label className="field-label">
            {tr("助理对话底层引擎（支持 agy / Codex / OpenCode 三引擎）", "Assistant Backend Engine (agy / Codex / OpenCode)")}
          </label>
          <select
            value={assistantEngineCfg?.engine || "auto"}
            onChange={(e) => onChangeAssistantEngine?.({ engine: e.target.value })}
          >
            <option value="auto">
              {tr(`自动选择（当前生效：${effEngLabel}）`, `Auto (Active: ${effEngLabel})`)}
            </option>
 <option value="agy">{tr("agy（支持原生听歌与直传语音）", "agy (Native audio & voice support)")}</option>
 <option value="codex">{tr("Codex（无 agy 环境也能开箱即用）", "Codex (Works out of the box without agy)")}</option>
 <option value="opencode">{tr("OpenCode（接入 OpenCode ACP 多模型生态）", "OpenCode (OpenCode ACP multi-model ecosystem)")}</option>
          </select>

          {effEng === "codex" ? (
            <>
              <label className="field-label" style={{ marginTop: 8 }}>{tr("Codex 助理所用模型", "Codex Assistant Model")}</label>
              <select
                value={assistantEngineCfg?.codex_model || ""}
                onChange={(e) => onChangeAssistantEngine?.({ codex_model: e.target.value })}
              >
                <option value="">{tr("默认（跟随 Codex 设置）", "Default (Follow Codex settings)")}</option>
                {codexModels.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
              <label className="field-label" style={{ marginTop: 8 }}>{tr("Codex 助理推理强度 (Effort)", "Codex Assistant Reasoning Effort")}</label>
              <select
                value={assistantEngineCfg?.codex_effort || ""}
                onChange={(e) => onChangeAssistantEngine?.({ codex_effort: e.target.value })}
              >
                <option value="">{tr("默认（跟随 Codex 设置）", "Default (Follow Codex settings)")}</option>
                {getCodexEfforts(snapshot, assistantEngineCfg?.codex_model || "").map((ef) => (
                  <option key={ef.id} value={ef.id}>
                    {ef.name}
                  </option>
                ))}
              </select>
            </>
          ) : effEng === "opencode" ? (
            <>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginTop: 8 }}>
                <label className="field-label" style={{ margin: 0 }}>{tr("OpenCode 助理所用模型", "OpenCode Assistant Model")}</label>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  disabled={opencodeModelsLoading}
                  onClick={() => onRefreshOpenCodeModels?.(true)}
                  title={tr("重新探测本机 OpenCode 可用模型", "Re-probe available local OpenCode models")}
                >
                  {opencodeModelsLoading ? tr("探测中…", "Probing…") : tr("↻ 刷新模型", "↻ Refresh Models")}
                </button>
              </div>
              <select
                value={assistantEngineCfg?.opencode_model || ""}
                onChange={(e) => onChangeAssistantEngine?.({ opencode_model: e.target.value })}
              >
                <option value="">
                  {opencodeModelsLoading && ocModels.length === 0
                    ? tr("正在探测 OpenCode 模型…", "Probing OpenCode models…")
                    : tr("默认（跟随 OpenCode 设置）", "Default (Follow OpenCode settings)")}
                </option>
                {assistantEngineCfg?.opencode_model &&
                  !ocModels.some((m) => m.id === assistantEngineCfg.opencode_model) && (
                    <option value={assistantEngineCfg.opencode_model}>
                      {assistantEngineCfg.opencode_model}
                    </option>
                  )}
                {ocModels.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
              {availEng.opencode === false && (
                <p className="muted-sm" style={{ margin: "4px 0 0", color: "var(--amber, #f59e0b)" }}>
                  {tr(
                    "未在本机 PATH 检测到 opencode 可执行文件，请确认已安装 OpenCode CLI。",
                    "opencode binary not found in local PATH. Please ensure OpenCode CLI is installed."
                  )}
                </p>
              )}
            </>
          ) : (
            <>
              <label className="field-label" style={{ marginTop: 8 }}>
                {tr(
                  `${brand.name}「提炼前情 / 巡检简报 / 助理对话」所用模型`,
                  `${brand.name} Model (Recaps / Briefings / Assistant Chat)`
                )}
              </label>
              <select value={agenticModel} onChange={(e) => onChangeAgenticModel(e.target.value)}>
                <option value="">{tr("默认（跟随 agy 设置）", "Default (Follow agy settings)")}</option>
                {models.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.name}
                  </option>
                ))}
              </select>
            </>
          )}
          <p className="muted-sm" style={{ margin: 0 }}>
            {tr(
              `提示：想更换助理名字、立绘、头像或说话性格时，直接拖图或在对话框里跟${brand.name}说，或直接导入/导出角色包即可实时生效。`,
              `Tip: To customize your assistant's name, portrait, avatar, or personality, drop an image, tell ${brand.name} in chat, or import/export a Character Pack below.`
            )}
          </p>

          <div className="card-block subtle" style={{ marginTop: 8 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div style={{ flex: 1, minWidth: 180 }}>
                <strong style={{ fontSize: 13 }}>
                  <Icon name="bolt" size={14} /> {tr("底层引擎参数与诊断", "Engine Defaults & Diagnostics")}
                </strong>
                <div className="muted-sm" style={{ marginTop: 2 }}>
                  {tr(
                    "按 agy / Codex / OpenCode / Kiro 分别配置默认模型、权限模式、推理强度、Fast、自动审批与工作目录",
                    "Configure per-engine defaults (model, mode, effort, Fast tier, auto-approve, working directory) and CLI health"
                  )}
                </div>
              </div>
              <button type="button" className="btn btn-xs btn-ghost" onClick={() => setActiveTab("engines")}>
                {tr("管理引擎 →", "Manage Engines →")}
              </button>
            </div>
          </div>

          <div className="card-block subtle" style={{ marginTop: 8 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 10, minWidth: 160 }}>
                <img
                  src={brand.avatar}
                  alt={brand.name}
                  style={{ width: 34, height: 34, borderRadius: 8, objectFit: "cover", flexShrink: 0 }}
                />
                <div>
                  <strong><Icon name="mask" size={13} /> {tr(`角色包（${brand.name}）`, ` Character Pack (${brand.name})`)}</strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr(
                      "打包名称、立绘/头像、卧底皮肤、说话风格与音色（零密钥零聊天记录，可一键分享）",
                      "Bundles name, portrait/avatar, undercover skin, style & voice (no keys or chat logs, safe to share)"
                    )}
                  </div>
                </div>
              </div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", flexShrink: 0 }}>
                <button type="button" className="btn btn-xs btn-ghost" disabled={packBusy} onClick={handleExportPack}>
                  <Icon name="upload" size={14} /> {tr("导出", " Export")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  disabled={packBusy}
                  onClick={() => packInputRef.current?.click()}
                >
                  {packBusy ? tr("导入中…", "Importing…") : <><Icon name="download" size={13} /> {tr("导入", " Import")}</>}
                </button>
                <button type="button" className="btn btn-xs btn-ghost" disabled={packBusy} onClick={handleResetPack}>
                  {tr("↺ 恢复纯净", "↺ Reset")}
                </button>
                <input
                  ref={packInputRef}
                  type="file"
                  accept=".zip,.swarmpack.zip,application/zip"
                  style={{ display: "none" }}
                  onChange={handleImportPackFile}
                />
              </div>
            </div>
            {packMsg.text && (
              <div
                className="muted-sm"
                style={{
                  marginTop: 6,
                  color: packMsg.ok ? "var(--green, #4ade80)" : "var(--red, #f87171)",
                }}
              >
                <Icon name={packMsg.ok ? "check" : "alert"} size={13} /> 
                {packMsg.text}
              </div>
            )}
          </div>

          <div className="card-block subtle" style={{ marginTop: 4 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
              <span><Icon name="brain" size={14} /> {tr("个人思维镜像与静默预测", " Mind Mirror & Silent Predictions")}</span>
              <button type="button" className="btn btn-xs btn-accent" onClick={onOpenStyleMirror}>
                {tr("打开思维镜像", "Open Mind Mirror")}
              </button>
            </div>
          </div>

          {otaInfo && (
            <div className="card-block subtle" style={{ marginTop: 4 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                <div style={{ flex: 1, minWidth: 180 }}>
                  <strong style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                    <Icon name="package" size={14} />
                    <span>{tr("公网代码包热更新", "OTA Code Updates")}</span>
                    {otaInfo?.update_available && (
                      <span className="menu-update-pill">
                        <span className="update-red-dot" aria-hidden="true" />
                        {tr("发现新版本", "New Version")}
                      </span>
                    )}
                  </strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr("当前版本：", "Current: ")}
                    <code>{otaInfo?.current?.version || tr("本地开发版", "local dev")}</code>
                    {otaInfo?.remote?.version ? (
                      <>
                        {tr(" · 公网最新：", " · Latest: ")}
                        <code>{otaInfo.remote.version}</code>
                      </>
                    ) : null}
                    {otaInfo?.auto_update ? tr(" · 空闲自动更新已开", " · Auto-update on idle") : ""}
                  </div>
                  {otaInfo?.remote?.notes && (
                    <div className="muted-sm" style={{ marginTop: 2 }}>
                      {tr("更新说明：", "Release notes: ")}
                      {otaInfo.remote.notes}
                    </div>
                  )}
                  {(otaMsg || otaInfo?.last_result || otaInfo?.last_error) && (
                    <div
                      className="muted-sm"
                      style={{
                        marginTop: 3,
                        color: otaInfo?.last_error ? "var(--red, #f87171)" : "var(--green, #4ade80)",
                      }}
                    >
                      {otaMsg || otaInfo?.last_error || otaInfo?.last_result}
                    </div>
                  )}
                  {otaInfo?.daemon_restart_required && (
                    <div
                      className="muted-sm"
                      style={{
                        marginTop: 5,
                        padding: "6px 9px",
                        borderRadius: 8,
                        background: "var(--amber-bg)",
                        border: "1px solid var(--amber-border)",
                        color: "var(--amber)",
                      }}
                    >
                      <Icon name="alert" size={13} />{" "}
                      {tr(
                        "底层 Daemon（3722）含新代码更新，OTA 不会自动重启它以免中断运行中的任务。请在方便时点击下方「预约重启」或手动重启 3722 生效。",
                        "3722 Daemon has updated code. OTA never restarts the daemon automatically; use Graceful Restart below or restart 3722 manually when ready."
                      )}
                    </div>
                  )}
                </div>
                <div style={{ display: "flex", gap: 6, flexShrink: 0, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    disabled={otaBusy || otaDelegating || !otaInfo?.configured}
                    onClick={handleCheckUpdate}
                  >
                    {otaBusy ? tr("处理中…", "Working…") : tr("检查更新", "Check Updates")}
                  </button>
                  {otaInfo?.update_available && onDelegateOtaToAssistant && (
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={otaBusy || otaDelegating}
                      onClick={() =>
                        onDelegateOtaToAssistant({
                          targetVersion: otaInfo?.remote?.version || "",
                          notes: otaInfo?.remote?.notes || "",
                        })
                      }
                      title={tr(
                        "推荐：让常驻助理先检查本机是否有自定义代码改动，再安全合并或覆盖更新",
                        "Recommended: let your assistant inspect local code edits before upgrading safely"
                      )}
                    >
                      <Icon name="sparkle" size={13} />{" "}
                      {otaDelegating ? tr("正在派发…", "Delegating…") : tr("交给助理安全更新", "Update via Assistant")}
                    </button>
                  )}
                  {otaInfo?.update_available && (
                    <button
                      type="button"
                      className={`btn btn-xs ${onDelegateOtaToAssistant ? "btn-ghost" : "btn-primary"}`}
                      disabled={otaBusy || otaDelegating}
                      onClick={handleApplyUpdate}
                      title={tr(
                        "直接下载并覆盖本机代码（仅建议未手改过本机代码的纯净节点使用）",
                        "Direct overwrite update (recommended only for unmodified clean installs)"
                      )}
                    >
                      <Icon name="download" size={13} /> {tr("直接覆盖更新", "Direct Overwrite")}
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          <div className="card-block subtle" style={{ marginTop: 4 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div style={{ flex: 1, minWidth: 180 }}>
                <strong><Icon name="clock" size={14} /> {tr("跑完自动重启底层（3722）", " Graceful Daemon Restart (3722)")}</strong>
                <div className="muted-sm" style={{ marginTop: 2 }}>
                  {drainRestarting
                    ? tr("正在无感重启 3722 Daemon…", "Restarting 3722 Daemon gracefully…")
                    : drainArmed
                    ? tr(
                        `已预约 · 当前 ${drainState?.busy_count || 0} 个任务运行中${drainState?.queued_count ? `，${drainState.queued_count} 条排队` : ""}，全员空闲 12 秒后自动重启`,
                        `Armed · ${drainState?.busy_count || 0} running${drainState?.queued_count ? `, ${drainState.queued_count} queued` : ""}; will restart 12s after all idle`
                      )
                    : tr(
                        "不打断当前在跑的长任务，等所有任务与排队自然结束后自动重启生效（支持手机远程预约）",
                        "Waits for all running & queued tasks to finish before restarting cleanly (works remotely too)"
                      )}
                </div>
                {drainState?.last_result && !drainArmed && !drainRestarting && (
                  <div className="muted-sm" style={{ marginTop: 3, color: "var(--green, #4ade80)" }}>
                    <Icon name="check" size={14} /> {drainState.last_result}
                  </div>
                )}
                {drainState?.last_error && (
                  <div className="muted-sm" style={{ marginTop: 3, color: "var(--red, #f87171)" }}>
                    <Icon name="alert" size={14} /> {drainState.last_error}
                  </div>
                )}
              </div>
              <button
                type="button"
                className={`btn btn-xs ${drainArmed ? "btn-danger" : "btn-primary"}`}
                style={{ flexShrink: 0 }}
                disabled={drainRestarting}
                onClick={() => (drainArmed ? onCancelDrain?.() : onArmDrain?.())}
              >
                {drainRestarting ? tr("重启中…", "Restarting…") : drainArmed ? tr("取消预约", "Cancel") : tr("预约重启", "Schedule Restart")}
              </button>
            </div>
          </div>
            </>
          )}

          {activeTab === "engines" && (
            <EngineSettingsPanel
              snapshot={snapshot}
              engineSettings={engineSettings}
              diagnostics={engineDiagnostics}
              loading={engineSettingsLoading}
              opencodeModels={opencodeModels}
              opencodeModelsLoading={opencodeModelsLoading}
              onRefreshOpenCodeModels={onRefreshOpenCodeModels}
              onRefreshProbe={onRefreshEngineSettings}
              onUpdateEngine={onUpdateEngineSettings}
              onInstallAssistDispatched={onInstallAssistDispatched}
              sshHosts={sshHosts}
              onRefreshSshHosts={onRefreshSshHosts}
            />
          )}

          {activeTab === "security" && (
            <>
          {e2eeInfo ? (
            <div className="card-block subtle" style={{ marginTop: 0 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                <div style={{ flex: 1, minWidth: 180 }}>
                  <strong><Icon name="shield" size={14} /> {tr("端到端全加密（E2EE）", " End-to-End Encryption (E2EE)")}</strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {e2eeInfo.enabled ? (
                      <>
                        {e2eeInfo.strict
                          ? tr("已开启 · 仅允许全加密通道连接", "Enabled · E2EE-Only Mode")
                          : tr("已开启 · 兼容模式（普通入口与全加密并存）", "Enabled · Compatible Mode")}
                        {e2eeInfo.totp_enabled ? tr(" · 2FA 已开", " · 2FA On") : ""}
                        {e2eeInfo.key_id ? (
                          <>
                            {" · "}
                            {tr("指纹 ", "Key ID ")}
                            <code>{e2eeInfo.key_id}</code>
                          </>
                        ) : null}
                      </>
                    ) : (
                      tr("默认关闭 · 主动开启后远程将仅通过公开可信前端加密访问", "Off by default · Once enabled, remote access goes exclusively through the trusted E2EE frontend")
                    )}
                  </div>
                  <div className="muted-sm" style={{ marginTop: 3 }}>
                    {tr("GitHub 公开可信前端：", "Trusted GitHub Pages UI: ")}
                    <a href={E2EE_GITHUB_PAGES_URL} target="_blank" rel="noreferrer">
                      <code>{E2EE_GITHUB_PAGES_URL}</code>
                    </a>
                  </div>
                  {e2eeInfo.enabled && (
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 6 }}>
                      <button
                        type="button"
                        className="btn btn-xs btn-primary"
                        disabled={e2eeBusy}
                        onClick={() => handleOpenOrCopyE2eeHandoff("open")}
                      >
                        <Icon name="link" size={12} /> {tr("一键打开全加密前端（免输中继密码）", "Open E2EE Frontend (No Relay Password)")}
                      </button>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={e2eeBusy}
                        onClick={() => handleOpenOrCopyE2eeHandoff("copy")}
                      >
                        <Icon name="copy" size={12} /> {tr("复制手机直达链接", "Copy Mobile Handoff Link")}
                      </button>
                    </div>
                  )}
                  {!e2eeCanManage && (
                    <div className="muted-sm" style={{ marginTop: 3, color: "var(--amber)" }}>
                      {tr("为防止中继篡改，请在本机 127.0.0.1:3721 或已解锁的 GitHub 全加密前端中修改此配置。", "For security, manage E2EE settings from localhost (127.0.0.1:3721) or the unlocked GitHub E2EE frontend.")}
                    </div>
                  )}
                  {e2eeMsg.text && (
                    <div
                      className="muted-sm"
                      style={{ marginTop: 3, color: e2eeMsg.ok ? "var(--green, #4ade80)" : "var(--red, #f87171)" }}
                    >
                      {e2eeMsg.text}
                    </div>
                  )}
                </div>
                {e2eeCanManage && (
                  <div style={{ display: "flex", gap: 6, flexShrink: 0, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={e2eeBusy}
                      onClick={() => setE2eeEditOpen((v) => !v)}
                    >
                      {e2eeEditOpen
                        ? tr("收起", "Close")
                        : e2eeInfo.enabled
                        ? tr("修改口令", "Change Passphrase")
                        : tr("设置加密口令", "Set Passphrase")}
                    </button>
                    {e2eeInfo.enabled && (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={e2eeBusy}
                        onClick={handleDisableE2ee}
                      >
                        {tr("关闭", "Disable")}
                      </button>
                    )}
                  </div>
                )}
              </div>

              {e2eeCanManage && e2eeInfo.enabled && (
                <label style={{ display: "flex", alignItems: "flex-start", gap: 8, marginTop: 8, cursor: "pointer", fontSize: 12.5 }}>
                  <input
                    type="checkbox"
                    checked={Boolean(e2eeInfo.strict)}
                    disabled={e2eeBusy}
                    onChange={(e) => handleToggleE2eeStrict(e.target.checked)}
                    style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
                  />
                  <div>
                    <div style={{ fontWeight: 600 }}>
                      {tr("开启「强制全加密」", "Enforce Strict E2EE Mode")}
                    </div>
                    <div className="muted-sm" style={{ marginTop: 2 }}>
                      {tr("勾选后本机桥接会直接拒收中继明文请求，只接受 GitHub 可信前端的加密通道（本机 127.0.0.1 照常直连）。", "Blocks all plaintext relay traffic; only encrypted requests from the trusted frontend are accepted (localhost unaffected).")}
                    </div>
                  </div>
                </label>
              )}

              {e2eeCanManage && e2eeEditOpen && (
                <form onSubmit={handleSaveE2eePassphrase} style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 10 }}>
                  <div
                    style={{
                      padding: "8px 10px",
                      borderRadius: 8,
                      border: "1px solid var(--amber-border)",
                      background: "var(--amber-bg)",
                      fontSize: 12,
                      lineHeight: 1.55,
                    }}
                  >
                    <strong><Icon name="alert" size={13} /> {tr("重要提醒（请务必阅读）", "Important Warning")}</strong>
                    <div style={{ marginTop: 3 }}>
                      {tr(
                        "开启端到端全加密后，远程访问只能通过 GitHub 公开可信前端（https://swfly.github.io/Swarmunity/）凭此口令连接；中继和门户均无法查看或找回口令，千万不要忘记！（如确实忘记，只能回到这台电脑本机 127.0.0.1:3721 重新设置）",
                        "Once enabled, remote access only works via the trusted GitHub Pages frontend with this passphrase. Neither the relay nor portal can recover it—do NOT forget it! (Reset is only possible locally at 127.0.0.1:3721.)"
                      )}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <input
                      type="password"
                      value={e2eePass1}
                      onChange={(e) => setE2eePass1(e.target.value)}
                      placeholder={tr("输入自定义加密口令（至少 8 位）", "Custom passphrase (min 8 chars)")}
                      autoComplete="new-password"
                      style={{ flex: 1, minWidth: 180 }}
                    />
                    <input
                      type="password"
                      value={e2eePass2}
                      onChange={(e) => setE2eePass2(e.target.value)}
                      placeholder={tr("再次确认加密口令", "Confirm passphrase")}
                      autoComplete="new-password"
                      style={{ flex: 1, minWidth: 180 }}
                    />
                  </div>
                  <label style={{ display: "flex", alignItems: "flex-start", gap: 8, cursor: "pointer", fontSize: 12 }}>
                    <input
                      type="checkbox"
                      checked={e2eeAck}
                      onChange={(e) => setE2eeAck(e.target.checked)}
                      style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
                    />
                    <span>
                      {tr(
                        "我已记牢此加密口令，知晓开启后远程只能通过全加密前端连接，且中继无法找回口令",
                        "I have memorized this passphrase and understand remote access requires the E2EE frontend and cannot be recovered by the relay"
                      )}
                    </span>
                  </label>
                  <div style={{ display: "flex", justifyContent: "flex-end", gap: 6 }}>
                    <button type="button" className="btn btn-xs btn-ghost" onClick={() => setE2eeEditOpen(false)}>
                      {tr("取消", "Cancel")}
                    </button>
                    <button type="submit" className="btn btn-xs btn-primary" disabled={e2eeBusy || !e2eeAck}>
                      {e2eeBusy ? tr("正在派生密钥…", "Deriving key…") : tr("确认并开启全加密", "Confirm & Enable E2EE")}
                    </button>
                  </div>
                </form>
              )}

              {e2eeCanManage && e2eeInfo.enabled && (
                <div style={{ marginTop: 10, paddingTop: 10, borderTop: "1px solid var(--border)" }}>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                    <div style={{ flex: 1, minWidth: 160 }}>
                      <strong style={{ fontSize: 12.5 }}>{tr("可选两步验证（2FA / TOTP）", "Optional 2FA (TOTP Authenticator)")}</strong>
                      <div className="muted-sm" style={{ marginTop: 2 }}>
                        {e2eeInfo.totp_enabled
                          ? tr("已开启：远程解锁除加密口令外，还需输入手机验证器 6 位动态码。", "Enabled: remote unlock also requires a 6-digit authenticator code.")
                          : tr("未开启：支持 Google Authenticator / 1Password / Apple 密码等通用 6 位动态码。", "Disabled: compatible with Google Authenticator, 1Password, Apple Passwords, etc.")}
                      </div>
                    </div>
                    <div style={{ display: "flex", gap: 6, flexShrink: 0 }}>
                      {e2eeInfo.totp_enabled ? (
                        <button type="button" className="btn btn-xs btn-ghost" disabled={e2eeBusy} onClick={handleDisableTotp}>
                          {tr("关闭 2FA", "Disable 2FA")}
                        </button>
                      ) : (
                        <button type="button" className="btn btn-xs btn-ghost" disabled={e2eeBusy} onClick={handleBeginTotpSetup}>
                          {totpSetup ? tr("重新生成", "Regenerate") : tr("开启 2FA（可选）", "Enable 2FA (Optional)")}
                        </button>
                      )}
                    </div>
                  </div>
                  {totpSetup && !e2eeInfo.totp_enabled && (
                    <form onSubmit={handleConfirmTotpSetup} style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 8 }}>
                      <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap" }}>
                        {totpSetup.qr_svg_data_uri && (
                          <img
                            src={totpSetup.qr_svg_data_uri}
                            alt="2FA QR Code"
                            style={{ width: 132, height: 132, borderRadius: 8, background: "#fff", padding: 4 }}
                          />
                        )}
                        <div style={{ flex: 1, minWidth: 180, display: "flex", flexDirection: "column", gap: 6 }}>
                          <div className="muted-sm">
                            {tr("用手机验证器扫描左侧二维码，或手动添加下方密钥：", "Scan the QR code with your authenticator app, or enter this secret manually:")}
                          </div>
                          <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                            <code style={{ fontSize: 12, wordBreak: "break-all" }}>{totpSetup.secret_b32}</code>
                            <button
                              type="button"
                              className="btn btn-xs btn-ghost"
                              onClick={() => navigator.clipboard?.writeText(totpSetup.secret_b32)}
                            >
                              <Icon name="copy" size={12} />
                            </button>
                          </div>
                          <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                            <input
                              type="text"
                              inputMode="numeric"
                              maxLength={8}
                              value={totpCode}
                              onChange={(e) => setTotpCode(e.target.value)}
                              placeholder={tr("输入 6 位验证码确认", "Enter 6-digit code")}
                              style={{ width: 150, fontFamily: "monospace" }}
                            />
                            <button type="submit" className="btn btn-xs btn-primary" disabled={e2eeBusy}>
                              {tr("验证并激活", "Verify & Activate")}
                            </button>
                            <button type="button" className="btn btn-xs btn-ghost" onClick={() => setTotpSetup(null)}>
                              {tr("取消", "Cancel")}
                            </button>
                          </div>
                        </div>
                      </div>
                    </form>
                  )}
                </div>
              )}
            </div>
          ) : (
            <div className="card-block subtle" style={{ marginTop: 0 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                <div style={{ flex: 1, minWidth: 180 }}>
                  <strong><Icon name="shield" size={14} /> {tr("端到端全加密（E2EE）", " End-to-End Encryption (E2EE)")}</strong>
                  <div className="muted-sm" style={{ marginTop: 3 }}>
                    {e2eeUnavailable
                      ? tr(
                          "当前后台服务（3721）尚未加载端到端加密接口，点击右侧「重新加载」刷新界面服务后即可配置。",
                          "The UI backend (3721) hasn't loaded the E2EE endpoints yet. Click Reload UI to refresh it."
                        )
                      : tr("正在读取端到端加密状态…", "Loading E2EE status…")}
                  </div>
                </div>
                {e2eeUnavailable && onReloadUi && (
                  <button type="button" className="btn btn-xs btn-primary" onClick={onReloadUi}>
                    <Icon name="refresh" size={13} /> {tr("重新加载", "Reload UI")}
                  </button>
                )}
              </div>
            </div>
          )}

          {remoteMode && relayAuthMe?.is_admin && (
            <div className="card-block subtle" style={{ marginTop: 4 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <div>
                  <strong>
                    <Icon name="shield" size={14} /> {tr("中继审批与邀请码", " Relay Admin & Invite Codes")}
                    {Number(relayAuthMe.pending_registrations || 0) > 0 && (
                      <span
                        style={{
                          marginLeft: 8,
                          padding: "1px 7px",
                          borderRadius: 999,
                          fontSize: 11,
                          background: "rgba(242, 169, 59, 0.18)",
                          border: "1px solid var(--amber-border)",
                          color: "var(--amber)",
                        }}
                      >
                        {tr(`${relayAuthMe.pending_registrations} 待审批`, `${relayAuthMe.pending_registrations} pending`)}
                      </span>
                    )}
                  </strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr("生成邀请码、审批新节点注册申请、管理已接入节点", "Generate invite codes, approve new nodes, and manage connected hosts")}
                  </div>
                </div>
                <a
                  href={appUrl("/admin")}
                  className="btn btn-xs btn-primary"
                  style={{ textDecoration: "none", whiteSpace: "nowrap" }}
                >
                  {tr("打开管理台", "Open Admin")}
                </a>
              </div>
            </div>
          )}

          {remoteMode && (
            <div className="card-block subtle" style={{ marginTop: 4 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
                <div>
                  <strong><Icon name="key" size={14} /> {tr("远程连接密码", " Remote Access Password")}</strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr(
                      "仅修改网页登录密码（不影响后台隧道连接）；修改后其他旧设备需重新登录",
                      "Changes web login password only (tunnel unaffected); other devices will need to sign in again"
                    )}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => {
                    setPwOpen((v) => !v);
                    setPwMsg({ ok: false, text: "" });
                  }}
                >
                  {pwOpen ? tr("收起", "Collapse") : tr("修改密码", "Change Password")}
                </button>
              </div>
              {pwOpen && (
                <form onSubmit={handleChangePassword} style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 10 }}>
                  <input
                    type="password"
                    autoComplete="current-password"
                    value={curPw}
                    onChange={(e) => setCurPw(e.target.value)}
                    placeholder={tr("当前连接密码", "Current password")}
                    disabled={pwBusy}
                  />
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={newPw}
                    onChange={(e) => setNewPw(e.target.value)}
                    placeholder={tr("新密码（至少 6 位）", "New password (min 6 chars)")}
                    disabled={pwBusy}
                  />
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={confirmPw}
                    onChange={(e) => setConfirmPw(e.target.value)}
                    placeholder={tr("再次输入新密码", "Confirm new password")}
                    disabled={pwBusy}
                  />
                  <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                    <button type="button" className="btn btn-xs btn-ghost" disabled={pwBusy} onClick={() => setPwOpen(false)}>
                      {tr("取消", "Cancel")}
                    </button>
                    <button type="submit" className="btn btn-xs btn-primary" disabled={pwBusy}>
                      {pwBusy ? tr("保存中…", "Saving…") : <><Icon name="save" size={13} /> {tr("保存新密码", " Save Password")}</>}
                    </button>
                  </div>
                </form>
              )}
              {pwMsg.text && (
                <div
                  className="muted-sm"
                  style={{
                    marginTop: 6,
                    color: pwMsg.ok ? "var(--green, #4ade80)" : "var(--red, #f87171)",
                  }}
                >
                  <Icon name={pwMsg.ok ? "check" : "alert"} size={13} /> 
                  {pwMsg.text}
                </div>
              )}
            </div>
          )}
            </>
          )}

          {activeTab === "system" && (
            <>
          <div className="card-block subtle" style={{ marginTop: 0 }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div style={{ flex: 1, minWidth: 180 }}>
                <strong><Icon name="plug" size={14} /> {tr("社区插件（.swarmplugin.zip）", " Community Plugins (.swarmplugin.zip)")}</strong>
                <div className="muted-sm" style={{ marginTop: 2 }}>
                  {tr("按需安装趣味扩展与小工具，存放于私有 ", "Install optional extensions in private ")}
                  <code>data/plugins/</code>
                  {tr("，OTA 升级不覆盖、不污染主内核", " — survives OTA updates cleanly")}
                  {pluginsState?.safeMode
                    ? tr(" · 当前处于 ?safe=1 安全模式（已临时停用前端插件）", " · Safe mode (?safe=1) active — UI plugins paused")
                    : ""}
                </div>
              </div>
              <div style={{ display: "flex", gap: 6, flexShrink: 0, flexWrap: "wrap" }}>
                <input
                  ref={pluginInputRef}
                  type="file"
                  accept=".zip,.swarmplugin.zip"
                  style={{ display: "none" }}
                  onChange={handleImportPlugin}
                />
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  disabled={pluginBusy}
                  onClick={handleReloadPlugins}
                  title={tr("重新扫描 data/plugins/ 目录", "Rescan data/plugins/ directory")}
                >
                  {tr("↻ 扫描", "↻ Scan")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  disabled={pluginBusy}
                  onClick={() => pluginInputRef.current?.click()}
                >
                  {pluginBusy ? tr("处理中…", "Working…") : <><Icon name="package" size={13} /> {tr("导入插件", " Import Plugin")}</>}
                </button>
              </div>
            </div>

            {Array.isArray(pluginsState?.plugins) && pluginsState.plugins.length > 0 ? (
              <div className="plugin-list">
                {pluginsState.plugins.map((plg) => {
                  const loadedEntry = pluginsState?.loadedMap?.[plg.id];
                  const SettingsComp =
                    plg.enabled && typeof loadedEntry?.mod?.SettingsPanel === "function"
                      ? loadedEntry.mod.SettingsPanel
                      : null;
                  const errTxt =
                    plg.manifest_error ||
                    plg.backend_error ||
                    pluginsState?.runtimeErrors?.[plg.id] ||
                    "";
                  return (
                    <div key={plg.id} className={`plugin-card ${plg.enabled ? "is-on" : ""}`}>
                      <div className="plugin-card-head">
                        <div className="plugin-card-meta">
                          <div className="plugin-card-title">
                            <strong>{plg.name || plg.id}</strong>
                            <span className="plugin-ver">v{plg.version}</span>
                            {plg.author && <span className="muted-sm">by {plg.author}</span>}
                            {plg.has_backend && (
                              <span className={`plugin-tag ${plg.backend_loaded ? "ok" : ""}`}>
                                API{plg.backend_loaded ? <> <Icon name="check" size={11} /></> : ""}
                              </span>
                            )}
                            {plg.ui_target === "desktop_only" && (
                              <span
                                className="plugin-tag"
                                title={tr("该插件仅适配桌面端宽屏界面", "Desktop-only UI plugin")}
                              >
                                {tr("仅桌面端", "Desktop Only")}
                              </span>
                            )}
                          </div>
                          {plg.description && (
                            <div className="muted-sm" style={{ marginTop: 2 }}>
                              {plg.description}
                            </div>
                          )}
                          {errTxt && (
                            <div className="muted-sm" style={{ marginTop: 3, color: "var(--red, #f87171)" }}>
                              <Icon name="alert" size={14} /> {errTxt}
                            </div>
                          )}
                        </div>
                        <div className="plugin-card-actions">
                          <button
                            type="button"
                            className={`a2a-expect-pill ${plg.enabled ? "is-on" : ""}`}
                            disabled={pluginBusy || Boolean(plg.manifest_error)}
                            onClick={() => handleTogglePlugin(plg)}
                          >
                            {plg.enabled ? tr("已启用", "Enabled") : tr("已停用", "Disabled")}
                          </button>
                          <a
                            href={appUrl(`/api/plugins/${encodeURIComponent(plg.id)}/export`)}
                            className="btn btn-xs btn-ghost"
                            style={{ textDecoration: "none" }}
                            title={tr("导出为 .swarmplugin.zip 分享", "Export as .swarmplugin.zip to share")}
                          >
                            {tr("导出", "Export")}
                          </a>
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            disabled={pluginBusy}
                            onClick={() => handleUninstallPlugin(plg)}
                          >
                            {tr("卸载", "Uninstall")}
                          </button>
                        </div>
                      </div>
                      {SettingsComp && (
                        <div className="plugin-settings-slot">
                          <PluginErrorBoundary
                            pluginId={plg.id}
                            resetKey={loadedEntry.versionKey}
                            fallback={null}
                            onError={pluginsState.reportPluginError}
                          >
                            <SettingsComp
                              {...(pluginsState.sharedProps || {})}
                              sdk={loadedEntry.sdk}
                              plugin={plg}
                            />
                          </PluginErrorBoundary>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="muted-sm" style={{ marginTop: 8 }}>
                {tr("暂未安装插件。朋友打包好的 ", "No plugins installed yet. Import any ")}
                <code>.swarmplugin.zip</code>
                {tr(" 可直接点右上角导入，开发规范见 ", " above, or see ")}
                <code>docs/PLUGIN_GUIDE.md</code>
                {tr("。", ".")}
              </div>
            )}

            {pluginMsg.text && (
              <div
                className="muted-sm"
                style={{
                  marginTop: 6,
                  color: pluginMsg.ok ? "var(--green, #4ade80)" : "var(--red, #f87171)",
                }}
              >
                <Icon name={pluginMsg.ok ? "check" : "alert"} size={13} /> 
                {pluginMsg.text}
              </div>
            )}
          </div>

          {(remoteMode || forceRelayPref) && (
            <div className="card-block subtle" style={{ marginTop: 4 }}>
              <label style={{ display: "flex", alignItems: "flex-start", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={forceRelayPref}
                  onChange={(e) => {
                    const checked = Boolean(e.target.checked);
                    setForceRelayState(checked);
                    setForceRelayPref(checked);
                  }}
                  style={{ marginTop: 3 }}
                />
                <span>
                  <strong>{tr("强制留在公网中继（禁用同机直连）", "Stay on Relay (Disable Same-PC Local Redirect)")}</strong>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr(
                      "关闭时，桌面端在中继域名打开本机节点会自动 250ms 探测并直连 127.0.0.1:3721（零中继流量）；也可在地址栏加 ?force_relay=1 临时强制走中继。",
                      "When off, desktop browsers on relay domains auto-detect 127.0.0.1:3721 within 250ms for zero-relay traffic. You can also append ?force_relay=1."
                    )}
                  </div>
                </span>
              </label>
            </div>
          )}

          <div className="card-block subtle" style={{ marginTop: 4 }}>
            <div>
              <strong>{tr("运行状态", "Runtime Status")}</strong>
              {tr("：", ": ")}
              {remoteMode
                ? <><Icon name="network" size={13} /> {tr(
                    `远程接入 (${healthInfo?.node_id || ""}) · ${healthInfo?.node_online ? "家里主机在线" : "离线"}`,
                    `Remote (${healthInfo?.node_id || ""}) · ${healthInfo?.node_online ? "Host Online" : "Offline"}`
                  )}</>
                : healthInfo?.daemon_ok
                ? tr(
                    `在线 (Daemon PID ${d.pid || "?"} · agy ${d.acp_alive ? "在线" : "待机"} · Codex ${d.codex_alive ? "在线" : "待机"})`,
                    `Online (Daemon PID ${d.pid || "?"} · agy ${d.acp_alive ? "Online" : "Standby"} · Codex ${d.codex_alive ? "Online" : "Standby"})`
                  )
                : tr("连接中…", "Connecting…")}
            </div>
            {!remoteMode && (
              <div className="block-actions" style={{ marginTop: 6 }}>
                <button type="button" className="btn btn-sm btn-danger" onClick={onStopDaemon}>
                  {tr("关闭底层 Swarm Daemon", "Stop Swarm Daemon")}
                </button>
              </div>
            )}
          </div>
            </>
          )}
        </div>

        <div className="modal-settings-foot">
          <button type="button" className="btn btn-primary" onClick={onClose}>
            {tr("完成", "Done")}
          </button>
        </div>
      </div>
    </div>
  );
}

export function HandoffModal({
  open,
  item,
  initialTargetEngine = "",
  initialDirectFallback = false,
  snapshot = null,
  sshHosts = [],
  opencodeModels = [],
  opencodeModelsLoading = false,
  onRefreshOpenCodeModels,
  suggestion,
  activeJob,
  onClose,
  onStart,
}) {
  const { tr } = useI18n();
  const [nextFocus, setNextFocus] = useState("");
  const [hibernateOld, setHibernateOld] = useState(true);
  const [targetEngine, setTargetEngine] = useState("");
  const [targetModel, setTargetModel] = useState("");
  const [targetEffort, setTargetEffort] = useState("");
  const [targetSshHost, setTargetSshHost] = useState("");
  const [targetCwd, setTargetCwd] = useState("");
  const [directFallback, setDirectFallback] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const backdrop = useBackdropClose(onClose);

  const sourceEngine = String(item?.source_type || "agy").toLowerCase();
  const sourceSshHost = String(item?.ssh_host || item?.memory?.ssh_host || "").trim();
  const sourceCwd = String(item?.cwd || "").trim();
  const isErrorState = Boolean(item && (item.state === "error" || item.worker?.status === "error"));

  useEffect(() => {
    if (!open || !item) return;
    setNextFocus("");
    setHibernateOld(true);
    setTargetEngine(initialTargetEngine || "");
    setTargetModel("");
    setTargetEffort(
      (initialTargetEngine || sourceEngine) === sourceEngine
        ? item.reasoning_effort || item.memory?.reasoning_effort || ""
        : ""
    );
    setTargetSshHost(sourceSshHost);
    setTargetCwd("");
    setDirectFallback(Boolean(initialDirectFallback || item.state === "error" || item.worker?.status === "error"));
    setSubmitting(false);
  }, [open, item?.work_id, initialTargetEngine, initialDirectFallback, sourceSshHost]);

  const effectiveEngine = targetEngine || sourceEngine;
  const isCrossHost = targetSshHost !== sourceSshHost;
  const localRecentDirs = useMemo(() => {
    const seen = new Set();
    const out = [];
    for (const it of snapshot?.items || []) {
      if (!it || it.ssh_host || !it.cwd) continue;
      const d = String(it.cwd).trim();
      if (!d || seen.has(d.toLowerCase())) continue;
      seen.add(d.toLowerCase());
      out.push(d);
      if (out.length >= 5) break;
    }
    return out;
  }, [snapshot?.items]);
  const ocModels = opencodeModels.length > 0 ? opencodeModels : snapshot?.opencode_models || [];

  useEffect(() => {
    if (!open || effectiveEngine !== "opencode") return;
    if (ocModels.length === 0 && !opencodeModelsLoading) {
      onRefreshOpenCodeModels?.(false);
    }
  }, [open, effectiveEngine, ocModels.length, opencodeModelsLoading, onRefreshOpenCodeModels]);

  if (!open || !item) return null;

  const isRunning = item.state === "running" || item.worker?.status === "running";
  const jobRunning = activeJob?.status === "running";
  const isCrossEngine = effectiveEngine !== sourceEngine;

  const engineLabel = (eng) => engineDisplayName(eng, snapshot);
  const engineOptions = getSnapshotEngines(snapshot)
    .filter((e) => isEnginePickerVisible(e, snapshot) || e.id === sourceEngine)
    .map((e) => ({
      value: e.id,
      icon: e.id === "agy" ? "swarm" : (e.icon || "plug"),
      label: e.name || engineDisplayName(e.id, snapshot),
    }));

  const availableTargetModels = getEngineModels(snapshot, effectiveEngine, null, ocModels);
  const targetEfforts = getEngineEfforts(snapshot, effectiveEngine, targetModel);

  async function handleSubmit(e) {
    e?.preventDefault?.();
    if (submitting || isRunning || jobRunning) return;
    setSubmitting(true);
    try {
      await onStart(item, {
        nextFocus: nextFocus.trim(),
        hibernateOld,
        targetEngine: targetEngine === sourceEngine ? "" : targetEngine,
        targetModel: targetModel.trim(),
        targetEffort: targetEfforts.length > 0 ? targetEffort.trim() : "",
        targetSshHost: isCrossHost ? targetSshHost : undefined,
        targetCwd: targetCwd.trim(),
        directFallback,
      });
    } finally {
      setSubmitting(false);
    }
  }

  const hostOptions = Array.isArray(sshHosts) ? sshHosts : [];
  const showHostSwitch = Boolean(sourceSshHost || hostOptions.length > 0);
  const sourceEnvLabel = sourceSshHost || tr("本机", "Local PC");
  const targetEnvLabel = targetSshHost || tr("本机", "Local PC");

  return (
    <div className="modal-backdrop" {...backdrop}>
      <div className="modal">
        <div className="modal-head">
          <h3>
            {isCrossHost
              ? <><Icon name="remote-host" size={13} /> {tr(`跨环境交接（${sourceEnvLabel} → ${targetEnvLabel}）`, ` Cross-Host Handoff (${sourceEnvLabel} → ${targetEnvLabel})`)}</>
              : isCrossEngine
              ? <><Icon name="branch" size={13} /> {tr("跨引擎切换接力（Handoff）", " Cross-Engine Handoff")}</>
              : <><Icon name="repeat" size={13} /> {tr("标准交接开新（Handoff）", " Standard Session Handoff")}</>}
          </h3>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>
        <form className="modal-body" onSubmit={handleSubmit}>
          <div className="card-block subtle" style={{ fontSize: 12.5, lineHeight: 1.55 }}>
            <div>
              <strong>{tr("当前会话", "Current Session")}</strong>
              {tr("：", ": ")}
              {item.title}
              {item.project ? ` · ${item.project}` : ""} · <strong>{engineLabel(sourceEngine)}</strong>
              {tr(
                `（${item.message_count || 0} 条消息${Number(item.session_size_bytes || 0) >= 1024 * 1024 ? ` · 底层 ${(Number(item.session_size_bytes) / (1024 * 1024)).toFixed(1)} MB` : ""}${Number(item.media_size_bytes || 0) >= 1024 * 1024 ? ` · 媒体缓存 ${(Number(item.media_size_bytes) / (1024 * 1024)).toFixed(1)} MB` : ""}${suggestion?.short && suggestion?.kind !== "size" && suggestion?.kind !== "media" ? ` · ${suggestion.short}` : ""}）`,
                ` (${item.message_count || 0} msgs${Number(item.session_size_bytes || 0) >= 1024 * 1024 ? ` · DB ${(Number(item.session_size_bytes) / (1024 * 1024)).toFixed(1)} MB` : ""}${Number(item.media_size_bytes || 0) >= 1024 * 1024 ? ` · Media ${(Number(item.media_size_bytes) / (1024 * 1024)).toFixed(1)} MB` : ""}${suggestion?.short && suggestion?.kind !== "size" && suggestion?.kind !== "media" ? ` · ${suggestion.short}` : ""})`
              )}
            </div>
            {suggestion?.kind === "media" && (
              <div style={{ marginTop: 6, color: "var(--amber-fg, #b45309)", fontSize: 12 }}>
                {tr(
                  `提示：该会话 .tempmediaStorage 已累积 ${(Number(item.media_size_bytes || 0) / (1024 * 1024)).toFixed(1)} MB 媒体缓存${Number(item.media_file_count || 0) > 0 ? `（${item.media_file_count} 个文件）` : ""}，agy 每步工具调用会反复打包上传活跃窗口内的 PDF/图片/视频，交接开新可彻底释放上传流量。`,
                  `Note: .tempmediaStorage holds ${(Number(item.media_size_bytes || 0) / (1024 * 1024)).toFixed(1)} MB of cached media. Handoff starts a fresh session without re-uploading old PDFs/images/videos.`
                )}
              </div>
            )}
            <div className="muted-sm" style={{ marginTop: 4 }}>
              {isCrossEngine
                ? tr(
                    `将从 ${engineLabel(sourceEngine)} 无损交接至 ${engineLabel(effectiveEngine)} 接棒，自动清洗不兼容模型并继承目录、备忘与未发草稿。`,
                    `Cleanly hands off from ${engineLabel(sourceEngine)} to ${engineLabel(effectiveEngine)}, carrying over working directory, memo, and unsent drafts.`
                  )
                : tr(
                    "标准流程：① 由旧会话自己按 5 节模板落盘高保真交接文档 → ② 自动开新会话继承目录/引擎/备忘与未发草稿 → ③ 旧会话归档休眠，避免同名混淆。",
                    "Standard flow: 1) Old session writes a structured 5-section handoff doc → 2) New session inherits dir, engine, memo & drafts → 3) Old session hibernates cleanly."
                  )}
            </div>
          </div>

          {isRunning && (
            <div className="card-block" style={{ borderColor: "var(--amber-border)", background: "var(--amber-bg)", fontSize: 12.5 }}>
              <Icon name="alert" size={14} /> {tr(
                "该会话当前正在运行中，请等本轮回复完成后再发起交接，以免打断当前工作。",
                "This session is currently running. Wait for the turn to finish before starting a handoff."
              )}
            </div>
          )}

          {isErrorState && (
            <div className="card-block" style={{ borderColor: "var(--coral-border)", background: "var(--coral-bg)", fontSize: 12.5 }}>
              <Icon name="alert" size={14} /> {tr(
                `原会话当前处于异常/报错状态${item.worker?.last_error ? `（${String(item.worker.last_error).slice(0, 90)}）` : ""}，将自动改用本地历史兜底提取上下文，无需旧引擎响应即可切换接力。`,
                `Original session is in an error state${item.worker?.last_error ? ` (${String(item.worker.last_error).slice(0, 90)})` : ""}. Local history fallback will extract context automatically without needing the old engine.`
              )}
            </div>
          )}

          {jobRunning && (
            <div className="card-block" style={{ borderColor: "var(--amber-border)", background: "var(--amber-bg)", fontSize: 12.5 }}>
              <Icon name="hourglass" size={14} /> {activeJob.phase_label || tr("正在执行交接中…", "Handoff in progress…")}
            </div>
          )}

          {showHostSwitch && (
            <>
              <label className="field-label">
                {tr("目标运行位置（支持远端 ↔ 本机无缝交接）", "Target Execution Host (Remote ↔ Local Handoff)")}
              </label>
              <div className="ssh-host-strip">
                <button
                  type="button"
                  className={`ssh-host-pill ${!targetSshHost ? "is-active" : ""}`}
                  onClick={() => {
                    setTargetSshHost("");
                    setTargetCwd(sourceSshHost ? (localRecentDirs[0] || "") : "");
                  }}
                >
                  <Icon name="monitor" size={13} /> {tr("本机", "Local PC")}
                  {!sourceSshHost && <span className="muted-sm">{tr("（当前）", " (Current)")}</span>}
                </button>
                {hostOptions.map((h) => {
                  const isCurrent = sourceSshHost === h.id;
                  return (
                    <button
                      key={h.id}
                      type="button"
                      className={`ssh-host-pill ${targetSshHost === h.id ? "is-active" : ""}`}
                      onClick={() => {
                        setTargetSshHost(h.id);
                        setTargetCwd(isCurrent ? "" : (h.default_cwd || ""));
                        if (effectiveEngine === "kiro") {
                          setTargetEngine("codex");
                          setTargetModel("");
                          setTargetEffort("");
                        }
                      }}
                      title={`${h.target}${h.port && Number(h.port) !== 22 ? `:${h.port}` : ""}`}
                    >
                      <Icon name="remote-host" size={13} /> {h.label || h.id}
                      {isCurrent && <span className="muted-sm">{tr("（当前）", " (Current)")}</span>}
                    </button>
                  );
                })}
              </div>
              {isCrossHost && (
                <>
                  <label className="field-label" style={{ marginTop: 4 }}>
                    {targetSshHost
                      ? tr(`目标远程目录（${targetEnvLabel}，留空走主机默认）`, `Target Remote Directory (${targetEnvLabel})`)
                      : tr("目标本机目录（留空默认本机主目录）", "Target Local Directory (blank = home folder)")}
                  </label>
                  <input
                    type="text"
                    value={targetCwd}
                    onChange={(e) => setTargetCwd(e.target.value)}
                    placeholder={
                      targetSshHost
                        ? (hostOptions.find((h) => h.id === targetSshHost)?.default_cwd || "/home/user/project")
                        : tr("例如 G:\\MyProject（留空默认用户主目录）", "e.g. G:\\MyProject (blank = home)")
                    }
                  />
                  {!targetSshHost && localRecentDirs.length > 0 && (
                    <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 2 }}>
                      {localRecentDirs.map((dir) => (
                        <button
                          key={dir}
                          type="button"
                          className={`btn btn-xs ${targetCwd === dir ? "btn-primary" : "btn-ghost"}`}
                          style={{ maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis" }}
                          onClick={() => setTargetCwd(dir)}
                          title={dir}
                        >
                          {dir}
                        </button>
                      ))}
                    </div>
                  )}
                </>
              )}
            </>
          )}

          <label className="field-label">{tr("接棒引擎（选当前引擎即普通交接）", "Target Engine (same engine = standard handoff)")}</label>
          <div className="handoff-engine-grid">
            {engineOptions.map((opt) => {
              const selected = effectiveEngine === opt.value;
              const isCurrentSame = opt.value === sourceEngine;
              return (
                <button
                  key={opt.value}
                  type="button"
                  className={`handoff-engine-btn ${selected ? "active" : ""}`}
                  onClick={() => {
                    const nextVal = opt.value === sourceEngine ? "" : opt.value;
                    if (nextVal !== targetEngine) {
                      setTargetEngine(nextVal);
                      setTargetModel("");
                      setTargetEffort("");
                    }
                  }}
                >
                  <span className="ui-inline">{opt.icon ? <Icon name={opt.icon} size={13} /> : null} {opt.label}</span>
                  {isCurrentSame && <span className="muted-sm">{tr("（当前）", " (Current)")}</span>}
                </button>
              );
            })}
          </div>

          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginTop: 4 }}>
            <label className="field-label" style={{ margin: 0 }}>
              {tr(`目标模型（${engineLabel(effectiveEngine)}，留空走默认）`, `Target Model (${engineLabel(effectiveEngine)}, blank = default)`)}
            </label>
            {effectiveEngine === "opencode" && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                disabled={opencodeModelsLoading}
                onClick={() => onRefreshOpenCodeModels?.(true)}
                title={tr("重新探测本机 OpenCode 可用模型", "Re-probe available local OpenCode models")}
              >
                {opencodeModelsLoading ? tr("探测中…", "Probing…") : tr("↻ 刷新模型", "↻ Refresh Models")}
              </button>
            )}
          </div>
          <select value={targetModel} onChange={(e) => setTargetModel(e.target.value)}>
            <option value="">
              {effectiveEngine === "opencode" && opencodeModelsLoading && availableTargetModels.length === 0
                ? tr("正在探测 OpenCode 模型…", "Probing OpenCode models…")
                : isCrossEngine
                ? tr(`默认（使用 ${engineLabel(effectiveEngine)} 默认模型）`, `Default (${engineLabel(effectiveEngine)} default model)`)
                : tr("默认（沿用原模型 / 引擎默认）", "Default (keep original / engine default)")}
            </option>
            {targetModel && !availableTargetModels.some((m) => m.id === targetModel) && (
              <option value={targetModel}>{targetModel}</option>
            )}
            {availableTargetModels.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </select>

          {targetEfforts.length > 0 && (
            <>
              <label className="field-label" style={{ marginTop: 4 }}>
                {tr(
                  `目标思考强度（${engineLabel(effectiveEngine)}，留空走默认）`,
                  `Target Thinking Level (${engineLabel(effectiveEngine)}, blank = default)`
                )}
              </label>
              <select value={targetEffort} onChange={(e) => setTargetEffort(e.target.value)}>
                <option value="">
                  {isCrossEngine
                    ? tr(`默认（使用 ${engineLabel(effectiveEngine)} 默认）`, `Default (${engineLabel(effectiveEngine)} default)`)
                    : tr(`默认（跟随原会话 / ${engineLabel(effectiveEngine)} 默认）`, `Default (keep original / ${engineLabel(effectiveEngine)} default)`)}
                </option>
                {targetEffort && !targetEfforts.some((ef) => ef.id === targetEffort) && (
                  <option value={targetEffort}>{targetEffort}</option>
                )}
                {targetEfforts.map((ef) => (
                  <option key={ef.id} value={ef.id}>
                    {ef.name}
                  </option>
                ))}
              </select>
            </>
          )}

          <label className="field-label">{tr("交代给新会话的下一步重点（可选）", "Next Focus for the New Session (Optional)")}</label>
          <textarea
            rows={3}
            autoFocus
            value={nextFocus}
            onChange={(e) => setNextFocus(e.target.value)}
            onKeyDown={(e) => {
              if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                e.preventDefault();
                handleSubmit(e);
              }
            }}
            placeholder={tr(
              "可选：给新会话的下一步指令（留空则先确认计划）…",
              "Optional next instruction (blank = confirm plan first)…"
            )}
          />

          <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5, color: "var(--text-soft)", cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={directFallback}
              onChange={(e) => setDirectFallback(e.target.checked)}
            />
            {tr(
              "直接基于本地历史兜底交接（跳过旧会话总结，适合额度耗尽 / 报错或快速切换）",
              "Use local history fallback directly (skips old session summary; ideal for quota limits, errors, or quick switches)"
            )}
          </label>
          <div className="muted-sm" style={{ marginTop: -4, fontSize: 11.5 }}>
            {tr(
              "提示：即使不勾选，若原会话异常、报错或额度耗尽，系统也会自动改用本地历史兜底交接。",
              "Tip: Even if unchecked, the system automatically falls back to local history if the original session errors or hits quota limits."
            )}
          </div>

          <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12.5, color: "var(--text-soft)", cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={hibernateOld}
              onChange={(e) => setHibernateOld(e.target.checked)}
            />
            {tr("交接完成后自动给旧会话标「(旧·交接)」并休眠", "Auto-tag old session as \"(Old·Handoff)\" and hibernate when done")}
          </label>

          <div className="modal-actions">
            <button type="button" className="btn btn-ghost" onClick={onClose}>
              {tr("取消", "Cancel")}
            </button>
            <button
              type="submit"
              className="btn btn-primary"
              disabled={submitting || isRunning || jobRunning}
            >
              {submitting
                ? tr("启动中…", "Starting…")
                : isCrossEngine
                ? <><Icon name="branch" size={13} /> {tr(`切换至 ${engineLabel(effectiveEngine)} 接棒`, ` Hand Off to ${engineLabel(effectiveEngine)}`)}</>
                : <><Icon name="repeat" size={13} /> {tr("开始标准交接", " Start Handoff")}</>}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function CollabModal({
  open,
  item,
  collabInfo,
  contacts = [],
  relayUrl = "",
  a2aConfigured = false,
  onClose,
  onSave,
  onCopyText,
}) {
  const { tr } = useI18n();
  const [hostName, setHostName] = useState("");
  const [allowedText, setAllowedText] = useState("");
  const [isPublic, setIsPublic] = useState(false);
  const [notifyViaA2A, setNotifyViaA2A] = useState(false);
  const [publicNotifyText, setPublicNotifyText] = useState("");
  const [notifyNote, setNotifyNote] = useState("");
  const [busy, setBusy] = useState(false);
  const backdrop = useBackdropClose(onClose);

  const isCollab = collabInfo?.mode === "collab";

  useEffect(() => {
    if (!open || !item) return;
    setHostName(collabInfo?.host_name || "");
    setAllowedText(Array.isArray(collabInfo?.allowed_nodes) ? collabInfo.allowed_nodes.join(", ") : "");
    setIsPublic(Boolean(collabInfo?.is_public));
    setNotifyViaA2A(false);
    setPublicNotifyText("");
    setNotifyNote("");
    setBusy(false);
  }, [open, item?.work_id, collabInfo?.mode, collabInfo?.host_name, collabInfo?.is_public]);

  if (!open || !item) return null;

  const parseAllowed = () => _parseAddressList(allowedText);
  const allowedList = parseAllowed();
  const publicNotifyList = _parseAddressList(publicNotifyText);
  const effectiveNotifyTargets = isPublic ? publicNotifyList : allowedList;

  async function submitMode(targetMode) {
    if (busy) return;
    setBusy(true);
    try {
      const wantNotify = targetMode === "collab" && Boolean(notifyViaA2A) && effectiveNotifyTargets.length > 0;
      await onSave(item, {
        mode: targetMode,
        host_name: hostName.trim(),
        allowed_nodes: allowedList,
        is_public: targetMode === "collab" ? Boolean(isPublic) : false,
        notify_via_a2a: wantNotify,
        notify_targets: wantNotify ? effectiveNotifyTargets : [],
        notify_note: wantNotify ? notifyNote.trim() : "",
      });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="modal-backdrop" {...backdrop}>
      <div className="modal" style={{ maxWidth: 480 }}>
        <div className="modal-head">
          <h3>{isCollab ? <><Icon name="users" size={13} /> {tr("协作 Session 设置", " Collab Session Settings")}</> : <><Icon name="user" size={13} /> {tr("转换为协作 Session", " Convert to Collab Session")}</>}</h3>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>
        <div className="modal-body" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="card-block subtle" style={{ fontSize: 12.5, lineHeight: 1.55 }}>
            <div>
              <strong>{tr("当前会话", "Current Session")}</strong>
              {tr("：", ": ")}
              {item.title} · <strong>{isCollab ? <><Icon name="users" size={13} /> {tr("协作 Session", " Collab Session")}</> : <><Icon name="user" size={13} /> {tr("普通 Session", " Solo Session")}</>}</strong>
              {collabInfo?.guest_mirror && (
                <span className="tag-chip" style={{ marginLeft: 6 }}>
                  {tr("助理只读会客镜像", "Assistant Read-Only Mirror")}
                </span>
              )}
            </div>
            <div className="muted-sm" style={{ marginTop: 4 }}>
              {tr(
                "模式切换会在上下文末端自动插入一条模式转换说明；处于协作模式时，每位参与者的发言都会自动附带「发言人：」署名，且访客仅能看到开启协作之后的新消息。",
                "Switching modes inserts a transition note at the end of context. In Collab mode, each message is attributed to its speaker, and visitors only see messages after collab started."
              )}
            </div>
          </div>

          {isCollab && collabInfo?.share_url && (
            <div className="card-block" style={{ borderColor: "var(--amber-border)", background: "var(--amber-bg)", fontSize: 12.5 }}>
              <div style={{ fontWeight: 600, marginBottom: 6 }}>
                <Icon name="link" size={14} />{" "}
                {collabInfo.is_public
                  ? tr("公开协作链接（任何人免登录即可直接打开）", "Public Collab Link (anyone can join without login)")
                  : tr("协作房间链接（发给名单内好友即可加入）", "Collab Room Link (share with allowed peers)")}
              </div>
              <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input
                  type="text"
                  readOnly
                  value={collabInfo.share_url}
                  style={{ flex: 1, fontSize: 12, fontFamily: "monospace" }}
                  onFocus={(e) => e.target.select()}
                />
                <button
                  type="button"
                  className="btn btn-xs btn-primary"
                  onClick={() => onCopyText?.(collabInfo.share_url, tr("协作链接", "Collab link"))}
                >
                  <Icon name="copy" size={14} /> {tr("复制", " Copy")}
                </button>
              </div>
            </div>
          )}

          {!isCollab && item.source_type !== "manual" && (
            <div className="card-block" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <a className="btn btn-accent btn-sm" style={{ alignSelf: "flex-start" }} href={appUrl(`?chatgroup=#work=${encodeURIComponent(item.work_id)}`)}>
                <Icon name="building" size={14} /> {tr("将此 Agent 接入多 Agent 群聊", "Attach Agent to Multi-Agent Room")}
              </a>
              <p className="muted-sm" style={{ margin: 0 }}>
                {tr(
                  "选择房间后单独授权。原会话保持私有，群成员只能看到发到群里的内容。",
                  "Choose a room and authorize explicitly. Your private transcript stays local; members only see what you publish."
                )}
              </p>
            </div>
          )}

          {isCollab && collabInfo?.relay_error && (
            <div className="muted-sm" style={{ color: "var(--coral)", fontSize: 12 }}>
              <Icon name="alert" size={14} /> {collabInfo.relay_error}
            </div>
          )}

          <div>
            <label className="field-label">{tr("你的发言署名", "Your Speaker Name")}</label>
            <input
              type="text"
              value={hostName}
              onChange={(e) => setHostName(e.target.value)}
              placeholder={tr("如 swfly（留空用节点名）", "e.g., Alex (default: node)")}
              maxLength={40}
            />
          </div>

          <label
            className="card-block subtle"
            style={{ display: "flex", alignItems: "flex-start", gap: 10, cursor: "pointer", fontSize: 12.5 }}
          >
            <input
              type="checkbox"
              checked={isPublic}
              onChange={(e) => setIsPublic(e.target.checked)}
              style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
            />
            <div>
              <div style={{ fontWeight: 600 }}>
                {tr("Public 公开房间（所有人可进入，含非 SMU 匿名访客）", "Public Room (anyone can join, including anonymous visitors)")}
              </div>
              <div className="muted-sm" style={{ marginTop: 3 }}>
                {tr(
                  "勾选后，任何拿到链接的人无需 Swarmunity 账号即可直接访问和发言；随时取消勾选或切回普通会话可立即收回。",
                  "Anyone with the link can join and chat without a Swarmunity account. Uncheck or switch back to Solo anytime to revoke."
                )}
              </div>
            </div>
          </label>

          {!isPublic && (
            <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
              <label className="field-label">
                {tr("允许加入的节点地址（必填，节点@域名，逗号分隔）", "Allowed Node Addresses (Required, node@domain, comma-separated)")}
              </label>
              <ContactPickerChips
                contacts={contacts}
                relayUrl={relayUrl}
                selected={allowedList}
                onToggle={(addr) => setAllowedText((prev) => _toggleAddressInText(prev, addr))}
              />
              <input
                type="text"
                value={allowedText}
                onChange={(e) => setAllowedText(e.target.value)}
                placeholder={tr("如 alice@example.com, bob@lab.org（逗号分隔）", "e.g., alice@example.com, bob@lab.org")}
              />
            </div>
          )}

          {a2aConfigured && (
            <div className="card-block subtle" style={{ display: "flex", flexDirection: "column", gap: 8, fontSize: 12.5 }}>
              <label style={{ display: "flex", alignItems: "flex-start", gap: 8, cursor: "pointer" }}>
                <input
                  type="checkbox"
                  checked={notifyViaA2A}
                  onChange={(e) => setNotifyViaA2A(e.target.checked)}
                  style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
                />
                <div>
                  <div style={{ fontWeight: 600 }}>
                    {isPublic
                      ? tr("同时发送站内信通知指定联系人", "Also notify selected contacts via A2A mail")
                      : tr("发送站内信通知以上联系人", "Notify allowed contacts via A2A mail")}
                  </div>
                  <div className="muted-sm" style={{ marginTop: 2 }}>
                    {tr(
                      "对方收到站内信后，无需跳新页面，点击即可在抽屉中直接进入本对话。",
                      "Recipients can open this collab conversation directly in a slide-over drawer from A2A mail."
                    )}
                  </div>
                </div>
              </label>
              {notifyViaA2A && isPublic && (
                <>
                  <ContactPickerChips
                    contacts={contacts}
                    relayUrl={relayUrl}
                    selected={publicNotifyList}
                    onToggle={(addr) => setPublicNotifyText((prev) => _toggleAddressInText(prev, addr))}
                    label={tr("选择要通知的联系人", "Choose contacts to notify")}
                  />
                  <input
                    type="text"
                    value={publicNotifyText}
                    onChange={(e) => setPublicNotifyText(e.target.value)}
                    placeholder={tr("输入要通知的节点@域名（逗号分隔）", "Enter node@domain to notify (comma-separated)")}
                  />
                </>
              )}
              {notifyViaA2A && (
                <input
                  type="text"
                  value={notifyNote}
                  onChange={(e) => setNotifyNote(e.target.value)}
                  maxLength={300}
                  placeholder={tr("附言（可选），如：一起来看下这个方案", "Optional note, e.g., Come take a look at this")}
                />
              )}
            </div>
          )}

          <div className="modal-actions" style={{ justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            {isCollab ? (
              <>
                <button
                  type="button"
                  className="btn btn-ghost"
                  style={{ color: "var(--coral)" }}
                  disabled={busy}
                  onClick={() => submitMode("solo")}
                >
                  {busy ? tr("切换中…", "Switching…") : <><Icon name="user" size={13} /> {tr("转为普通 Session", " Switch to Solo")}</>}
                </button>
                <div style={{ display: "flex", gap: 8 }}>
                  <button type="button" className="btn btn-ghost" onClick={onClose}>
                    {tr("关闭", "Close")}
                  </button>
                  <button type="button" className="btn btn-primary" disabled={busy} onClick={() => submitMode("collab")}>
                    {busy ? tr("保存中…", "Saving…") : <><Icon name="save" size={13} /> {tr("保存设置", " Save Settings")}</>}
                  </button>
                </div>
              </>
            ) : (
              <>
                <button type="button" className="btn btn-ghost" onClick={onClose}>
                  {tr("取消", "Cancel")}
                </button>
                <button type="button" className="btn btn-primary" disabled={busy} onClick={() => submitMode("collab")}>
                  {busy ? tr("转换中…", "Converting…") : <><Icon name="users" size={13} /> {tr("转换为协作 Session", " Enable Collab Mode")}</>}
                </button>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

export function AssistantGuestModal({
  open,
  assistantName,
  contacts = [],
  relayUrl = "",
  a2aConfigured = false,
  onClose,
  onCreated,
  onOpenWork,
  onCopyText,
}) {
  const { tr } = useI18n();
  const asst = assistantName && assistantName !== "Swarmunity" ? assistantName : tr("助理", "Assistant");
  const [title, setTitle] = useState("");
  const [hostName, setHostName] = useState("");
  const [guestIntro, setGuestIntro] = useState("");
  const [isPublic, setIsPublic] = useState(true);
  const [allowedText, setAllowedText] = useState("");
  const [notifyViaA2A, setNotifyViaA2A] = useState(false);
  const [publicNotifyText, setPublicNotifyText] = useState("");
  const [notifyNote, setNotifyNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState("");
  const [createdResult, setCreatedResult] = useState(null);
  const backdrop = useBackdropClose(onClose);

  useEffect(() => {
    if (!open) return;
    setTitle(`${asst}的会客厅`);
    setHostName("");
    setGuestIntro("");
    setIsPublic(true);
    setAllowedText("");
    setNotifyViaA2A(false);
    setPublicNotifyText("");
    setNotifyNote("");
    setBusy(false);
    setErrMsg("");
    setCreatedResult(null);
  }, [open, asst]);

  if (!open) return null;

  const allowedList = _parseAddressList(allowedText);
  const publicNotifyList = _parseAddressList(publicNotifyText);
  const effectiveNotifyTargets = isPublic ? publicNotifyList : allowedList;

  async function handleCreate(e) {
    e?.preventDefault?.();
    if (busy) return;
    const allowed = allowedList;
    if (!isPublic && allowed.length === 0) {
      setErrMsg(tr("请勾选「公开房间」或填写允许加入的节点地址（节点@域名）", "Check Public Room or enter allowed node@domain addresses"));
      return;
    }
    setBusy(true);
    setErrMsg("");
    try {
      const wantNotify = Boolean(notifyViaA2A) && effectiveNotifyTargets.length > 0;
      const res = await api("/api/assistant/guest-room", {
        method: "POST",
        body: JSON.stringify({
          title: title.trim() || `${asst}的会客厅`,
          host_name: hostName.trim(),
          guest_intro: guestIntro.trim(),
          is_public: isPublic,
          allowed_nodes: allowed,
          notify_via_a2a: wantNotify,
          notify_targets: wantNotify ? effectiveNotifyTargets : [],
          notify_note: wantNotify ? notifyNote.trim() : "",
        }),
      });
      setCreatedResult(res);
      onCreated?.(res);
    } catch (err) {
      setErrMsg(err?.message || tr("创建会客厅失败", "Failed to create guest lounge"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="modal-backdrop" {...backdrop}>
      <div className="modal" style={{ maxWidth: 500 }}>
        <div className="modal-head">
          <h3><Icon name="users" size={14} /> {tr(`开启${asst}会客厅`, `Open ${asst}'s Lounge`)}</h3>
          <button type="button" className="btn btn-sm btn-icon" onClick={onClose}>
            <Icon name="close" size={15} />
          </button>
        </div>
        <div className="modal-body" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="card-block subtle" style={{ fontSize: 12.5, lineHeight: 1.6 }}>
            <div>
              {tr(
                `从当前「${asst}」主会话分叉（Fork）一个独立镜像进入协作房间，保留此刻的人设风格与对你的了解，让朋友直接和它聊聊天。`,
                `Forks your active "${asst}" session into a standalone guest collab room, keeping its current persona and familiarity with you.`
              )}
            </div>
            <div className="muted-sm" style={{ marginTop: 4 }}>
              {tr(
                "安全隔离：仅保留「只读个人记忆」能力，自动锁定只读沙箱并拒绝一切写文件、跑命令及操作 Swarmunity 的请求；分叉前的私聊记录对访客完全不可见。",
                "Sandboxed: read-only personal memory access only. Writes, shell commands, and Swarmunity actions are blocked, and pre-fork private chats stay hidden."
              )}
            </div>
          </div>

          {createdResult ? (
            <>
              <div className="card-block" style={{ borderColor: "var(--amber-border)", background: "var(--amber-bg)", fontSize: 12.5 }}>
                <div style={{ fontWeight: 600, marginBottom: 6 }}>
                  <Icon name="link" size={14} />{" "}
                  {createdResult.collab?.share_url
                    ? tr("会客厅已就绪，复制链接发给朋友即可开聊", "Guest lounge ready — copy the link to share")
                    : tr("会客厅已创建（本地协作模式）", "Guest lounge created (local collab mode)")}
                </div>
                {createdResult.collab?.share_url ? (
                  <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                    <input
                      type="text"
                      readOnly
                      value={createdResult.collab.share_url}
                      style={{ flex: 1, fontSize: 12, fontFamily: "monospace" }}
                      onFocus={(e) => e.target.select()}
                    />
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      onClick={() => onCopyText?.(createdResult.collab.share_url, tr("会客厅链接", "Guest lounge link"))}
                    >
                      <Icon name="copy" size={14} /> {tr("复制", "Copy")}
                    </button>
                  </div>
                ) : (
                  <div className="muted-sm" style={{ color: "var(--coral)" }}>
                    {createdResult.collab?.relay_error || tr("未配置中继，暂无法生成外网链接", "Relay not configured")}
                  </div>
                )}
              </div>
              <div className="modal-actions" style={{ justifyContent: "flex-end", gap: 8 }}>
                <button type="button" className="btn btn-ghost" onClick={onClose}>
                  {tr("关闭", "Close")}
                </button>
                {createdResult.work_id && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => {
                      onOpenWork?.(createdResult.work_id);
                      onClose?.();
                    }}
                  >
                    {tr("进入会话查看", "Open Session")}
                  </button>
                )}
              </div>
            </>
          ) : (
            <form onSubmit={handleCreate} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <div>
                <label className="field-label">{tr("房间名称", "Room Title")}</label>
                <input
                  type="text"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  placeholder={`${asst}的会客厅`}
                  maxLength={120}
                />
              </div>

              <div>
                <label className="field-label">{tr("你的称呼（留空默认用节点名）", "Your Name (optional)")}</label>
                <input
                  type="text"
                  value={hostName}
                  onChange={(e) => setHostName(e.target.value)}
                  placeholder={tr("如 swfly / 小明", "e.g., Alex")}
                  maxLength={40}
                />
              </div>

              <div>
                <label className="field-label">{tr("给助理的会客嘱咐（可选）", "Hosting Note for Assistant (optional)")}</label>
                <textarea
                  rows={2}
                  value={guestIntro}
                  onChange={(e) => setGuestIntro(e.target.value)}
                  placeholder={tr("如：可以跟朋友聊聊我最近做的项目和兴趣，私人琐事少提", "e.g., Feel free to talk about my projects and hobbies")}
                  maxLength={500}
                />
              </div>

              <label
                className="card-block subtle"
                style={{ display: "flex", alignItems: "flex-start", gap: 10, cursor: "pointer", fontSize: 12.5 }}
              >
                <input
                  type="checkbox"
                  checked={isPublic}
                  onChange={(e) => setIsPublic(e.target.checked)}
                  style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
                />
                <div>
                  <div style={{ fontWeight: 600 }}>
                    {tr("Public 公开房间（任何人免登录可进，适合发给非 SMU 朋友）", "Public Room (anyone can join without login)")}
                  </div>
                  <div className="muted-sm" style={{ marginTop: 3 }}>
                    {tr("随时可在该会话的「协作」设置里取消公开或切回普通会话关闭链接。", "You can uncheck Public or close the room anytime in its Collab settings.")}
                  </div>
                </div>
              </label>

              {!isPublic && (
                <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                  <label className="field-label">{tr("允许加入的节点地址（节点@域名，逗号分隔）", "Allowed Node Addresses (node@domain, comma-separated)")}</label>
                  <ContactPickerChips
                    contacts={contacts}
                    relayUrl={relayUrl}
                    selected={allowedList}
                    onToggle={(addr) => setAllowedText((prev) => _toggleAddressInText(prev, addr))}
                  />
                  <input
                    type="text"
                    value={allowedText}
                    onChange={(e) => setAllowedText(e.target.value)}
                    placeholder={tr("如 alice@example.com, bob@lab.org", "e.g., alice@example.com, bob@lab.org")}
                  />
                </div>
              )}

              {a2aConfigured && (
                <div className="card-block subtle" style={{ display: "flex", flexDirection: "column", gap: 8, fontSize: 12.5 }}>
                  <label style={{ display: "flex", alignItems: "flex-start", gap: 8, cursor: "pointer" }}>
                    <input
                      type="checkbox"
                      checked={notifyViaA2A}
                      onChange={(e) => setNotifyViaA2A(e.target.checked)}
                      style={{ marginTop: 2, width: 15, height: 15, flexShrink: 0 }}
                    />
                    <div>
                      <div style={{ fontWeight: 600 }}>
                        {isPublic
                          ? tr("同时发送站内信通知指定联系人", "Also notify selected contacts via A2A mail")
                          : tr("发送站内信通知以上联系人", "Notify allowed contacts via A2A mail")}
                      </div>
                      <div className="muted-sm" style={{ marginTop: 2 }}>
                        {tr("对方可在站内信中直接抽屉打开会客厅。", "Recipients can open this lounge directly in a drawer from A2A mail.")}
                      </div>
                    </div>
                  </label>
                  {notifyViaA2A && isPublic && (
                    <>
                      <ContactPickerChips
                        contacts={contacts}
                        relayUrl={relayUrl}
                        selected={publicNotifyList}
                        onToggle={(addr) => setPublicNotifyText((prev) => _toggleAddressInText(prev, addr))}
                        label={tr("选择要通知的联系人", "Choose contacts to notify")}
                      />
                      <input
                        type="text"
                        value={publicNotifyText}
                        onChange={(e) => setPublicNotifyText(e.target.value)}
                        placeholder={tr("输入要通知的节点@域名（逗号分隔）", "Enter node@domain to notify (comma-separated)")}
                      />
                    </>
                  )}
                  {notifyViaA2A && (
                    <input
                      type="text"
                      value={notifyNote}
                      onChange={(e) => setNotifyNote(e.target.value)}
                      maxLength={300}
                      placeholder={tr("附言（可选）", "Optional note")}
                    />
                  )}
                </div>
              )}

              {errMsg && (
                <div className="muted-sm" style={{ color: "var(--coral)", fontSize: 12.5 }}>
                  <Icon name="alert" size={14} /> {errMsg}
                </div>
              )}

              <div className="modal-actions" style={{ justifyContent: "flex-end", gap: 8 }}>
                <button type="button" className="btn btn-ghost" onClick={onClose} disabled={busy}>
                  {tr("取消", "Cancel")}
                </button>
                <button type="submit" className="btn btn-primary" disabled={busy}>
                  {busy ? tr("正在分叉镜像…", "Forking Mirror…") : <><Icon name="users" size={13} /> {tr("创建会客厅", "Create Guest Lounge")}</>}
                </button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
