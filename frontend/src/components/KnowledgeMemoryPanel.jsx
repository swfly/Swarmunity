import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "./Icons";
import { api, fmtRelative } from "../api";
import { useI18n } from "../i18n";
import { renderMarkdown } from "../markdown";

const SOURCE_LABELS = {
  assistant_chat: ["主助理聊天", "Assistant Chat"],
  a2a_mail: ["A2A 站内信", "A2A Mail"],
  sessions_and_handoffs: ["会话进度与交接", "Sessions & Handoffs"],
  plugin_events: ["插件投递事件", "Plugin Events"],
};

const CORE_MEMORY_PAGES = [
  "people.md",
  "projects.md",
  "commitments.md",
  "assistant.md",
  "profile.md",
  "stories.md",
];

const BRANCH_META = {
  people: { icon: "users", zh: "人脉档案", en: "People" },
  projects: { icon: "layers", zh: "项目进度", en: "Projects" },
  commitments: { icon: "bell", zh: "约定与等待", en: "Commitments" },
  assistant: { icon: "sparkle", zh: "助理与默契", en: "Assistant" },
  profile: { icon: "user", zh: "个人背景", en: "Profile" },
  stories: { icon: "book", zh: "人生片段与共同记忆", en: "Stories & Memories", preserve: true },
};

function scopeLabel(scope, tr) {
  const s = String(scope || "assistant_only");
  if (s === "assistant_only") return tr("仅主助理", "Assistant Only");
  if (s === "routines_read") return tr("助理 + 例程", "Assistant + Routines");
  if (s === "workers_read") return tr("Worker 可读", "Workers Readable");
  if (s.startsWith("project:")) return `${tr("项目", "Project")}: ${s.slice(8)}`;
  return s;
}

export function KnowledgeMemoryPanel({ active }) {
  const { tr } = useI18n();
  const [snap, setSnap] = useState(null);
  const [loading, setLoading] = useState(false);
  const [selectedPath, setSelectedPath] = useState("people.md");
  const [pageData, setPageData] = useState(null);
  const [pageLoading, setPageLoading] = useState(false);
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState({ text: "", kind: "" });

  // Editor drafts
  const [draftTitle, setDraftTitle] = useState("");
  const [draftSummary, setDraftSummary] = useState("");
  const [draftTags, setDraftTags] = useState("");
  const [draftBody, setDraftBody] = useState("");
  const [draftScope, setDraftScope] = useState("assistant_only");
  const [customProjectScope, setCustomProjectScope] = useState("");

  // Search state
  const [searchQ, setSearchQ] = useState("");
  const [includeArchive, setIncludeArchive] = useState(false);
  const [searchResults, setSearchResults] = useState(null);

  // New page modal-inline state
  const [creating, setCreating] = useState(false);
  const [newPath, setNewPath] = useState("");
  const [newTitle, setNewTitle] = useState("");
  const [newSummary, setNewSummary] = useState("");

  // Sources / Runs collapsible section
  const [showMetaDrawer, setShowMetaDrawer] = useState(false);

  const pollTimerRef = useRef(null);

  const flash = useCallback((text, kind = "ok") => {
    setNotice({ text, kind });
    setTimeout(() => {
      setNotice((prev) => (prev.text === text ? { text: "", kind: "" } : prev));
    }, 3500);
  }, []);

  const fetchSnapshot = useCallback(async (quiet = false) => {
    if (!quiet) setLoading(true);
    try {
      const data = await api("/api/memory");
      setSnap(data);
      return data;
    } catch (err) {
      if (!quiet) flash(err?.message || tr("读取个人档案失败", "Failed to load memory"), "error");
      return null;
    } finally {
      if (!quiet) setLoading(false);
    }
  }, [flash, tr]);

  const fetchPage = useCallback(async (path) => {
    if (!path) {
      setPageData(null);
      return;
    }
    setPageLoading(true);
    try {
      const res = await api(`/api/memory/page?path=${encodeURIComponent(path)}`);
      const p = res?.page || null;
      setPageData(p);
      if (p) {
        setDraftTitle(p.title || "");
        setDraftSummary(p.summary || "");
        setDraftTags((p.tags || []).join(", "));
        setDraftBody(p.body || "");
        const sc = p.scope || "assistant_only";
        if (sc.startsWith("project:")) {
          setDraftScope("project:");
          setCustomProjectScope(sc.slice(8));
        } else {
          setDraftScope(sc);
          setCustomProjectScope("");
        }
      }
    } catch (_) {
      setPageData(null);
    } finally {
      setPageLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!active) return;
    fetchSnapshot(false).then((data) => {
      const pages = data?.pages || [];
      if (pages.length && !pages.some((p) => p.path === selectedPath)) {
        setSelectedPath(pages[0].path);
      }
    });
  }, [active]);

  useEffect(() => {
    if (!active || !selectedPath) return;
    setEditing(false);
    fetchPage(selectedPath);
  }, [active, selectedPath, fetchPage]);

  // Poll while hydrating in background
  useEffect(() => {
    if (pollTimerRef.current) {
      clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (!active || !snap?.hydrating) return;
    pollTimerRef.current = setInterval(async () => {
      const next = await fetchSnapshot(true);
      if (next && !next.hydrating) {
        clearInterval(pollTimerRef.current);
        pollTimerRef.current = null;
        if (selectedPath) fetchPage(selectedPath);
        if (next.last_error) {
          flash(next.last_error, "error");
        } else if (next.last_run_summary) {
          flash(next.last_run_summary, "ok");
        }
      }
    }, 2000);
    return () => {
      if (pollTimerRef.current) clearInterval(pollTimerRef.current);
    };
  }, [active, snap?.hydrating, fetchSnapshot, fetchPage, selectedPath, flash]);

  // Debounced local 0-token search
  useEffect(() => {
    const q = searchQ.trim();
    if (!q) {
      setSearchResults(null);
      return;
    }
    const t = setTimeout(async () => {
      try {
        const res = await api(
          `/api/memory/search?q=${encodeURIComponent(q)}&archive=${includeArchive ? "1" : "0"}&limit=12`
        );
        setSearchResults(res?.results || []);
      } catch (_) {
        setSearchResults([]);
      }
    }, 180);
    return () => clearTimeout(t);
  }, [searchQ, includeArchive]);

  const pages = snap?.pages || [];
  const groupedPages = useMemo(() => {
    const groups = new Map();
    for (const p of pages) {
      const branch = p.branch || "general";
      if (!groups.has(branch)) groups.set(branch, []);
      groups.get(branch).push(p);
    }
    return Array.from(groups.entries());
  }, [pages]);

  const effectiveScopeValue = () => {
    if (draftScope === "project:") {
      const slug = customProjectScope.trim();
      return slug ? `project:${slug}` : "assistant_only";
    }
    return draftScope;
  };

  const handleSavePage = async () => {
    if (!pageData || saving) return;
    setSaving(true);
    try {
      const tags = draftTags
        .split(/[,，]/)
        .map((x) => x.trim())
        .filter(Boolean);
      const res = await api("/api/memory/page", {
        method: "PUT",
        body: JSON.stringify({
          path: pageData.path,
          title: draftTitle.trim() || pageData.title,
          summary: draftSummary.trim(),
          scope: effectiveScopeValue(),
          tags,
          body: draftBody,
        }),
      });
      setPageData(res.page);
      if (res.memory) setSnap(res.memory);
      setEditing(false);
      flash(tr("已保存并同步目录", "Saved and synced index"), "ok");
    } catch (err) {
      flash(err?.message || tr("保存失败", "Save failed"), "error");
    } finally {
      setSaving(false);
    }
  };

  const handleQuickPatchPage = async (patch) => {
    if (!pageData) return;
    try {
      const res = await api("/api/memory/page", {
        method: "PUT",
        body: JSON.stringify({ path: pageData.path, ...patch }),
      });
      setPageData(res.page);
      if (res.memory) setSnap(res.memory);
    } catch (err) {
      flash(err?.message || tr("更新失败", "Update failed"), "error");
    }
  };

  const handleArchivePage = async () => {
    if (!pageData) return;
    try {
      const res = await api("/api/memory/page/archive", {
        method: "POST",
        body: JSON.stringify({ path: pageData.path, reason: "manual archive" }),
      });
      if (res.memory) {
        setSnap(res.memory);
        const remaining = res.memory.pages || [];
        setSelectedPath(remaining[0]?.path || "");
      }
      flash(tr(`已归档 ${pageData.path}`, `Archived ${pageData.path}`), "ok");
    } catch (err) {
      flash(err?.message || tr("归档失败", "Archive failed"), "error");
    }
  };

  const handleCreatePage = async (e) => {
    e.preventDefault();
    const rawP = newPath.trim();
    if (!rawP) return;
    try {
      const res = await api("/api/memory/page", {
        method: "PUT",
        body: JSON.stringify({
          path: rawP,
          title: newTitle.trim() || undefined,
          summary: newSummary.trim(),
          body: "",
        }),
      });
      if (res.memory) setSnap(res.memory);
      setCreating(false);
      setNewPath("");
      setNewTitle("");
      setNewSummary("");
      setSelectedPath(res.page.path);
      setEditing(true);
      flash(tr(`已创建 ${res.page.path}`, `Created ${res.page.path}`), "ok");
    } catch (err) {
      flash(err?.message || tr("创建失败", "Create failed"), "error");
    }
  };

  const handleHydrate = async (force = false) => {
    try {
      const res = await api("/api/memory/hydrate", {
        method: "POST",
        body: JSON.stringify({ force, sync: false }),
      });
      if (res?.busy) {
        flash(res.detail || tr("正在整理中…", "Hydration already running…"), "ok");
      } else {
        setSnap((prev) => (prev ? { ...prev, hydrating: true } : prev));
        flash(
          force
            ? tr("已启动全量重整，完成后自动刷新…", "Started full re-hydration…")
            : tr("已启动整页刷新整理（无变化将 0 消耗跳过）…", "Started memory refresh ($0 if unchanged)…"),
          "ok"
        );
      }
    } catch (err) {
      flash(err?.message || tr("启动整理失败", "Failed to start hydration"), "error");
    }
  };

  const handleToggleSource = async (srcKey, enabled) => {
    try {
      const next = await api("/api/memory/config", {
        method: "PATCH",
        body: JSON.stringify({ sources: { [srcKey]: enabled } }),
      });
      setSnap(next);
    } catch (err) {
      flash(err?.message || tr("保存配置失败", "Failed to update config"), "error");
    }
  };

  const handleRestoreSnapshot = async (snapId) => {
    if (!snapId) return;
    try {
      const res = await api(`/api/memory/snapshots/${encodeURIComponent(snapId)}/restore`, {
        method: "POST",
      });
      if (res.memory) {
        setSnap(res.memory);
        if (selectedPath) fetchPage(selectedPath);
      }
      flash(tr("已回滚到选定快照", "Restored snapshot"), "ok");
    } catch (err) {
      flash(err?.message || tr("回滚失败", "Restore failed"), "error");
    }
  };

  const renderedHtml = useMemo(() => {
    if (!pageData?.body) return "";
    try {
      return renderMarkdown(pageData.body);
    } catch (_) {
      return pageData.body;
    }
  }, [pageData?.body]);

  const hydrating = Boolean(snap?.hydrating);
  const sourcesCfg = snap?.config?.sources || {};
  const snapshots = snap?.snapshots || [];
  const runs = snap?.runs || [];

  return (
    <div className="km-root">
      {/* Metrics & Action Toolbar */}
      <div className="km-toolbar">
        <div className="km-toolbar-meta">
          <span className="tag-chip">
            {tr(`活跃 ${snap?.enabled_count ?? 0}/${snap?.page_count ?? 0} 页`, `${snap?.enabled_count ?? 0}/${snap?.page_count ?? 0} active`)}
          </span>
          {(snap?.archived_count || 0) > 0 && (
            <span className="tag-chip">
              {tr(`归档 ${snap.archived_count}`, `${snap.archived_count} archived`)}
            </span>
          )}
          <span className="km-last-run">
            {snap?.last_hydrated_at
              ? `${tr("上次整理", "Last run")} ${fmtRelative(snap.last_hydrated_at)}`
              : tr("尚未整理过", "Not hydrated yet")}
          </span>
        </div>

        <div className="km-toolbar-actions">
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            onClick={() => setShowMetaDrawer((v) => !v)}
          >
            <Icon name="settings" size={13} /> {tr("数据源", "Sources")}
          </button>
          {snapshots.length > 0 && (
            <select
              className="btn btn-xs btn-ghost km-snap-select"
              value=""
              onChange={(e) => {
                if (e.target.value) handleRestoreSnapshot(e.target.value);
              }}
              title={tr("一键回滚到之前的快照", "Restore an earlier memory snapshot")}
            >
              <option value="">{tr("快照回滚…", "Snapshots…")}</option>
              {snapshots.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.reason || s.id} ({s.created_at ? fmtRelative(s.created_at) : ""})
                </option>
              ))}
            </select>
          )}
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            disabled={hydrating}
            onClick={() => handleHydrate(true)}
            title={tr("忽略水位线，对当前数据做一次完整梳理", "Re-scan all enabled sources from scratch")}
          >
            <Icon name="refresh" size={13} spin={hydrating} /> {tr("全量重整", "Full Sync")}
          </button>
          <button
            type="button"
            className="btn btn-xs btn-primary"
            disabled={hydrating}
            onClick={() => handleHydrate(false)}
          >
            {hydrating ? (
              <><Icon name="hourglass" size={13} /> {tr("整理中…", "Hydrating…")}</>
            ) : (
              <><Icon name="sparkle" size={13} /> {tr("刷新整理", "Refresh")}</>
            )}
          </button>
        </div>
      </div>

      {notice.text && (
        <div className={`km-notice ${notice.kind === "error" ? "is-error" : "is-ok"}`}>
          {notice.text}
        </div>
      )}

      {showMetaDrawer && (
        <div className="km-meta-drawer">
          <div className="km-meta-drawer-head">
            <strong>{tr("刷新数据源开关（仅检测到新变化时才消耗模型整页刷新）", "Refresh Sources ($0 when unchanged)")}</strong>
            <label className="km-check-label">
              <input
                type="checkbox"
                checked={Boolean(snap?.config?.auto_hydrate ?? true)}
                onChange={async (e) => {
                  const next = await api("/api/memory/config", {
                    method: "PATCH",
                    body: JSON.stringify({ auto_hydrate: e.target.checked }),
                  });
                  setSnap(next);
                }}
              />
              {tr(`每 ${snap?.config?.hydrate_interval_hours || 12} 小时后台自动整理`, `Auto-hydrate every ${snap?.config?.hydrate_interval_hours || 12}h`)}
            </label>
          </div>
          <div className="km-source-checks">
            {Object.entries(SOURCE_LABELS).map(([k, [zh, en]]) => (
              <label key={k} className="km-check-label">
                <input
                  type="checkbox"
                  checked={sourcesCfg[k] !== false}
                  onChange={(e) => handleToggleSource(k, e.target.checked)}
                />
                {tr(zh, en)}
              </label>
            ))}
          </div>
          {runs.length > 0 && (
            <div className="km-runs-list">
              <span className="km-runs-title">{tr("最近整理记录", "Recent Hydration Runs")}</span>
              {runs.slice(-4).reverse().map((r, idx) => (
                <div key={idx} className="km-run-row">
                  <span className="mono" style={{ opacity: 0.7 }}>{r.at ? fmtRelative(r.at) : ""}</span>
                  <span style={{ color: r.status === "error" ? "var(--coral)" : r.status === "skipped" ? "var(--text-muted)" : "var(--jade)" }}>
                    [{r.status}]
                  </span>
                  <span>{r.summary}</span>
                  {Array.isArray(r.changed) && r.changed.length > 0 && (
                    <span className="mono" style={{ opacity: 0.75 }}>({r.changed.join(", ")})</span>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Main 2-Pane Tree (Desktop) / Horizontal Page Pills + Full-Width Reader (Mobile) */}
      <div className="knowledge-memory-grid km-grid">
        {/* Left Tree / Mobile Pills & Search */}
        <div className="km-sidebar">
          <div className="km-search-row">
            <input
              type="text"
              className="field-input km-search-input"
              value={searchQ}
              onChange={(e) => setSearchQ(e.target.value)}
              placeholder={tr("秒搜人名/项目/关键词…", "Search people, projects…")}
            />
            <button
              type="button"
              className="btn btn-xs btn-ghost km-new-btn"
              onClick={() => setCreating((v) => !v)}
              title={tr("新建主题页或子页", "New topic or subpage")}
            >
              +
            </button>
          </div>

          {searchQ.trim() && (
            <label className="km-archive-toggle">
              <input type="checkbox" checked={includeArchive} onChange={(e) => setIncludeArchive(e.target.checked)} />
              {tr("同时搜索历史归档", "Include cold archive")}
            </label>
          )}

          {creating && (
            <form onSubmit={handleCreatePage} className="km-create-form">
              <input
                type="text"
                className="field-input"
                value={newPath}
                onChange={(e) => setNewPath(e.target.value)}
                placeholder={tr("路径如 people/alice.md", "Path e.g. people/alice.md")}
                required
              />
              <input
                type="text"
                className="field-input"
                value={newTitle}
                onChange={(e) => setNewTitle(e.target.value)}
                placeholder={tr("标题（可选）", "Title (optional)")}
              />
              <input
                type="text"
                className="field-input"
                value={newSummary}
                onChange={(e) => setNewSummary(e.target.value)}
                placeholder={tr("一句话摘要", "One-line summary")}
              />
              <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setCreating(false)}>
                  {tr("取消", "Cancel")}
                </button>
                <button type="submit" className="btn btn-xs btn-primary">
                  {tr("创建", "Create")}
                </button>
              </div>
            </form>
          )}

          {/* Search results or Page Tree / Mobile Horizontal Pills */}
          {searchResults !== null ? (
            <div className="km-search-results">
              <div className="km-search-count">
                {tr(`命中 ${searchResults.length} 条`, `${searchResults.length} hit(s)`)}
              </div>
              {searchResults.map((hit) => (
                <button
                  key={hit.path}
                  type="button"
                  className="km-hit-btn"
                  onClick={() => {
                    if (!hit.archived) {
                      setSelectedPath(hit.path);
                      setSearchQ("");
                    }
                  }}
                  style={{ cursor: hit.archived ? "default" : "pointer" }}
                >
                  <div className="km-hit-title">
                    {hit.title} {hit.archived && <span className="tag-chip">{tr("归档", "Archived")}</span>}
                  </div>
                  <div className="mono km-hit-path">{hit.path}</div>
                  {hit.snippet && <div className="km-hit-snippet">{hit.snippet}</div>}
                </button>
              ))}
            </div>
          ) : loading && !pages.length ? (
            <div className="km-empty-hint">{tr("加载档案树…", "Loading memory tree…")}</div>
          ) : (
            <div className="km-tree-groups">
              {groupedPages.map(([branch, list]) => {
                const bm = BRANCH_META[branch] || null;
                return (
                  <div key={branch} className={`km-tree-group ${branch === "stories" ? "is-stories" : ""}`}>
                    <div className={`km-tree-branch ${branch === "stories" ? "is-stories" : ""}`}>
                      {bm ? <Icon name={bm.icon} size={11} /> : null}
                      <span>{bm ? tr(bm.zh, bm.en) : branch}</span>
                    </div>
                    {list.map((p) => {
                      const isSel = p.path === selectedPath;
                      const isStoryPage = p.branch === "stories" || p.path === "stories.md" || p.path.startsWith("stories/");
                      return (
                        <button
                          key={p.path}
                          type="button"
                          className={`km-page-btn ${isSel ? "is-active" : ""} ${isStoryPage ? "is-stories" : ""} ${p.enabled ? "" : "is-disabled"}`}
                          onClick={() => setSelectedPath(p.path)}
                        >
                          <div className="km-page-btn-top">
                            <span className="km-page-btn-title">{p.title}</span>
                            <span className="km-page-btn-icons">
                              {p.locked && <Icon name="lock" size={11} />}
                              {!p.enabled && <span className="km-off-badge">{tr("关", "OFF")}</span>}
                            </span>
                          </div>
                          <div className="mono km-page-btn-sub">
                            {p.path} · {p.chars}c
                          </div>
                        </button>
                      );
                    })}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Right Detail / Markdown Editor */}
        <div className="km-detail">
          {pageLoading && !pageData ? (
            <div className="km-empty-hint">{tr("读取中…", "Loading page…")}</div>
          ) : !pageData ? (
            <div className="km-empty-hint">
              {tr("请从目录选择一页档案查看或编辑。", "Select a memory page to inspect or edit.")}
            </div>
          ) : (
            <>
              <div className="km-detail-head">
                <div className="km-detail-title-wrap">
                  <div className="km-detail-title-row">
                    <h4>{pageData.title}</h4>
                    <span className="tag-chip mono">{pageData.path}</span>
                    <span className="tag-chip">{scopeLabel(pageData.scope, tr)}</span>
                    {(pageData.branch === "stories" || pageData.path === "stories.md" || pageData.path.startsWith("stories/")) && (
                      <span
                        className="tag-chip km-preserve-pill"
                        title={tr("增量沉淀页面：自动整理严禁剪枝已有真实故事", "Preserve & Merge: auto-refresh never prunes existing true stories")}
                      >
                        <Icon name="book" size={11} /> {tr("增量珍藏", "Preserve & Merge")}
                      </span>
                    )}
                  </div>
                  {pageData.summary && <div className="km-detail-summary">{pageData.summary}</div>}
                </div>

                <div className="km-detail-actions">
                  <button
                    type="button"
                    className={`btn btn-xs ${pageData.enabled ? "btn-primary" : "btn-ghost"}`}
                    onClick={() => handleQuickPatchPage({ enabled: !pageData.enabled })}
                    title={tr("关闭后主助理将完全不读取这一页", "When disabled, the assistant will not read this page")}
                  >
                    {pageData.enabled ? tr("已启用", "Enabled") : tr("已停用", "Disabled")}
                  </button>
                  <button
                    type="button"
                    className={`btn btn-xs ${pageData.locked ? "btn-accent" : "btn-ghost"}`}
                    onClick={() => handleQuickPatchPage({ locked: !pageData.locked })}
                    title={tr("锁定后后台自动整理绝不会覆盖这一页", "Locked pages are never modified by auto-hydration")}
                  >
                    <Icon name="lock" size={12} /> {pageData.locked ? tr("已锁定", "Locked") : tr("未锁定", "Unlocked")}
                  </button>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    onClick={() => setEditing((v) => !v)}
                  >
                    <Icon name="edit" size={12} /> {editing ? tr("预览", "Preview") : tr("编辑", "Edit")}
                  </button>
                  {!CORE_MEMORY_PAGES.includes(pageData.path) && (
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      onClick={handleArchivePage}
                      title={tr("移入冷归档（不占日常注意力，仍可搜索）", "Move to cold archive (searchable, excluded from active index)")}
                    >
                      {tr("归档", "Archive")}
                    </button>
                  )}
                </div>
              </div>

              {editing ? (
                <div className="km-editor">
                  <div className="km-edit-meta-grid">
                    <input
                      type="text"
                      className="field-input"
                      value={draftTitle}
                      onChange={(e) => setDraftTitle(e.target.value)}
                      placeholder={tr("页面标题", "Page Title")}
                    />
                    <div className="km-scope-row">
                      <select
                        className="field-input"
                        value={draftScope}
                        onChange={(e) => setDraftScope(e.target.value)}
                        style={{ flex: 1 }}
                      >
                        <option value="assistant_only">{tr("仅主助理可见（默认隐私）", "Assistant Only (Private)")}</option>
                        <option value="routines_read">{tr("主助理 + 后台例程可读", "Assistant + Routines")}</option>
                        <option value="workers_read">{tr("允许编程 Worker 读取", "Workers Readable")}</option>
                        <option value="project:">{tr("仅指定项目 Worker 可读…", "Specific Project Only…")}</option>
                      </select>
                      {draftScope === "project:" && (
                        <input
                          type="text"
                          className="field-input km-project-input"
                          value={customProjectScope}
                          onChange={(e) => setCustomProjectScope(e.target.value)}
                          placeholder={tr("项目名", "Project")}
                        />
                      )}
                    </div>
                  </div>
                  <input
                    type="text"
                    className="field-input"
                    value={draftSummary}
                    onChange={(e) => setDraftSummary(e.target.value)}
                    placeholder={tr("一句话摘要（显示在总目录 INDEX.md）", "One-line summary (shown in INDEX.md)")}
                  />
                  <input
                    type="text"
                    className="field-input"
                    value={draftTags}
                    onChange={(e) => setDraftTags(e.target.value)}
                    placeholder={tr("标签（逗号分隔，如 people, a2a）", "Tags (comma-separated)")}
                  />
                  <textarea
                    className="field-input mono km-editor-textarea"
                    value={draftBody}
                    onChange={(e) => setDraftBody(e.target.value)}
                    placeholder={tr("支持标准 Markdown，建议每条关键事实末尾保留溯源如 [src:owner 2026-12-27]", "Markdown body…")}
                  />
                  <div className="km-editor-footer">
                    <span className="mono" style={{ fontSize: 11.5, color: draftBody.length > 9000 ? "var(--coral)" : "var(--text-muted)" }}>
                      {draftBody.length} / 10000 {tr("字", "chars")}
                    </span>
                    <div style={{ display: "flex", gap: 8 }}>
                      <button type="button" className="btn btn-xs btn-ghost" onClick={() => setEditing(false)}>
                        {tr("取消", "Cancel")}
                      </button>
                      <button type="button" className="btn btn-xs btn-primary" disabled={saving} onClick={handleSavePage}>
                        {saving ? tr("保存中…", "Saving…") : tr("保存更改", "Save Changes")}
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                <div
                  className="md-body km-body-md"
                  dangerouslySetInnerHTML={{ __html: renderedHtml }}
                />
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}
