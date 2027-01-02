import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Icon, fileTypeIconName } from "./Icons";
import { ActivityText } from "./ActivityText";
import { appUrl, fileKindIcon, fmtRelative, formatFileSize } from "../api";
import { useI18n } from "../i18n";
import { renderMarkdown } from "../markdown";
import { mediaRenderUrl } from "./ResultViewerModal";

const RESULT_EXT_SOURCE = "(?:exr|hdr|pfm|png|jpe?g|webp|gif|bmp|tiff?|html?|mp4|webm|svg|pdf|tar\\.gz|tgz|zip|tar|7z|rar)";
const RESULT_EXT_RE = new RegExp(`\\.${RESULT_EXT_SOURCE}$`, "i");
const BACKTICK_RESULT_RE = new RegExp("`([^`\\n\\s]+\\." + RESULT_EXT_SOURCE + ")`", "gi");
const WIN_RESULT_RE = new RegExp("(?<![a-zA-Z])[a-zA-Z]:[\\\\/][^\\s<>\"'`\\)\\]*|?,;]+\\." + RESULT_EXT_SOURCE, "gi");
const POSIX_RESULT_RE = new RegExp(
  "(?:^|[\\s\"'`(\\[=,:;])(\\/(?:Users|home|Volumes|opt|srv|workspace|workspaces|projects|tmp|var|mnt|data)\\/[^\\s<>\"'`\\)\\]*|?,;]+\\." + RESULT_EXT_SOURCE + ")",
  "gi"
);
const HDR_EXT_RE = /\.(exr|hdr|pfm)$/i;
const IMG_EXT_RE = /\.(exr|hdr|pfm|png|jpe?g|webp|gif|bmp|tiff?)$/i;
const ARCHIVE_EXT_RE = /\.(tar\.gz|tgz|zip|tar|7z|rar)$/i;

function normalizeExtractedPath(raw) {
  let s = String(raw || "").trim().replace(/^["'`<(]+/, "").replace(/["'`>),.;:!?]+$/, "");
  if (!s) return "";
  if (/^file:/i.test(s)) {
    try {
      const u = new URL(s);
      let p = decodeURIComponent(u.pathname || "");
      if (/^\/[a-zA-Z]:/.test(p)) p = p.slice(1);
      s = p;
    } catch (_) {
      s = s.replace(/^file:\/+/i, "");
    }
  }
  s = s.replace(/#L?\d+(?:-L?\d+)?$/i, "");
  return s.trim();
}

function joinRelativePath(baseCwd, rel) {
  const base = String(baseCwd || "").trim().replace(/[\\/]+$/, "");
  const cleanRel = String(rel || "").trim().replace(/^\.[\\/]/, "");
  if (!base || !cleanRel) return "";
  const isWin = /^[a-zA-Z]:[\\/]/.test(base);
  const sep = isWin ? "\\" : "/";
  const parts = (isWin ? base.replaceAll("/", "\\").split("\\") : base.split("/")).filter((p, idx) => idx === 0 || Boolean(p));
  for (const seg of cleanRel.split(/[\\/]+/)) {
    if (!seg || seg === ".") continue;
    if (seg === "..") {
      if (parts.length > 1) parts.pop();
    } else {
      parts.push(seg);
    }
  }
  if (isWin) return parts.join(sep);
  const joined = parts.join("/");
  return joined.startsWith("/") ? joined : `/${joined}`;
}

function resolveMediaTargetPath(raw, { cwd = "", sshHost = "" } = {}) {
  let p = normalizeExtractedPath(raw);
  if (!p || p.length > 360) return "";
  if (/^(?:https?:|data:|blob:)/i.test(p)) return "";
  if (/^ssh:\/\//i.test(p)) return p;
  const isWinAbs = /^[a-zA-Z]:[\\/]/.test(p);
  const isPosixAbs = p.startsWith("/");
  if (!isWinAbs && !isPosixAbs) {
    if (!cwd) return "";
    p = joinRelativePath(cwd, p);
    if (!p) return "";
  }
  const cleanHost = String(sshHost || "").trim().toLowerCase();
  if (cleanHost && p.startsWith("/")) {
    return `ssh://${cleanHost}${p}`;
  }
  return p;
}

function extractResultPaths(rawText, { cwd = "", sshHost = "" } = {}) {
  const src = String(rawText || "");
  if (!src) return [];
  // Strip fenced code blocks to avoid catching code template paths like `dummy.exr`
  const cleaned = src.replace(/```[\s\S]*?```/g, " ");
  const seen = new Set();
  const out = [];

  const push = (candidate, allowRelative = false) => {
    if (out.length >= 8) return;
    let p = normalizeExtractedPath(candidate);
    if (!p || p.length > 360) return;
    if (/^(?:https?:|data:|blob:)/i.test(p)) return;
    const isSshUri = /^ssh:\/\//i.test(p);
    const isWinAbs = /^[a-zA-Z]:[\\/]/.test(p);
    const isPosixAbs = /^\/(?:Users|home|Volumes|opt|srv|workspace|workspaces|projects|tmp|var|mnt|data)\//i.test(p);
    if (!isSshUri && !isWinAbs && !isPosixAbs) {
      if (!allowRelative || !cwd || !/^[A-Za-z0-9._\-\u4e00-\u9fff][^\s<>"'`)\]*|?,;]*$/.test(p)) return;
      p = joinRelativePath(cwd, p);
      if (!p) return;
    }
    if (!RESULT_EXT_RE.test(p)) return;
    const cleanHost = String(sshHost || "").trim().toLowerCase();
    if (cleanHost && !isSshUri && p.startsWith("/")) {
      p = `ssh://${cleanHost}${p}`;
    }
    const key = p.replaceAll("\\", "/").toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    const name = p.split(/[\\/]/).pop() || p;
    const kind = HDR_EXT_RE.test(p)
      ? "hdr"
      : IMG_EXT_RE.test(p)
      ? "image"
      : /\.pdf$/i.test(p)
      ? "pdf"
      : ARCHIVE_EXT_RE.test(p)
      ? "archive"
      : /\.html?$/i.test(p)
      ? "html"
      : /\.(mp4|webm)$/i.test(p)
      ? "video"
      : "svg";
    out.push({ path: p, name, kind });
  };

  // 1) Codex file citations
  let rest = cleaned.replace(/:codex-file-citation\{[^}\n]*path=["']([^"'\n]+)["'][^}\n]*\}/gi, (_, p) => {
    push(p, true);
    return " ";
  });
  // 2) Markdown images ![alt](path) or ![alt](<path with spaces>) (supports both relative & absolute paths)
  rest = rest.replace(/!\[[^\]\n]*\]\((?:<([^>\n]+)>|([^)\s]+))\)/g, (_, p1, p2) => {
    push(p1 || p2, true);
    return " ";
  });
  // 3) file:// URLs
  rest = rest.replace(/file:\/\/\/[^\s<>"'`)\]]+/gi, (m) => {
    push(m, false);
    return " ";
  });
  // 4) Backtick-quoted relative media/deliverable paths when session cwd is available
  if (cwd) {
    rest = rest.replace(BACKTICK_RESULT_RE, (m, p) => {
      push(p, true);
      return " ";
    });
  }
  // 5) Raw Windows drive paths ending in viewable media/report/archive extension
  rest = rest.replace(WIN_RESULT_RE, (m) => {
    push(m, false);
    return " ";
  });
  // 6) Raw macOS/Linux POSIX absolute paths ending in viewable media/report/archive extension
  for (const m of rest.matchAll(POSIX_RESULT_RE)) {
    push(m[1], false);
  }
  return out;
}

const ResultStrip = React.memo(function ResultStrip({ items, onPreviewMedia, msgKey = "" }) {
  const [hidden, setHidden] = useState({});
  const visible = items.filter((it) => !hidden[it.path]);
  if (visible.length === 0 || !onPreviewMedia) return null;

  const imgItems = visible.filter((it) => it.kind === "hdr" || it.kind === "image");
  const extraImgPaths = imgItems.map((it) => it.path);

  return (
    <div className="msg-results-strip">
      {visible.map((it) => {
        const isImg = it.kind === "hdr" || it.kind === "image";
        return (
          <button
            key={it.path}
            type="button"
            className="msg-res-card"
            onClick={() => onPreviewMedia(it.path, "", extraImgPaths)}
            title={`点击预览：${it.path}`}
          >
            {isImg ? (
              <div className="msg-res-thumb">
                <img
                  src={mediaRenderUrl(it.path, { maxDim: 360, tm: it.kind === "hdr" ? "aces" : "none", m: msgKey })}
                  alt={it.name}
                  loading="lazy"
                  onError={() => setHidden((prev) => ({ ...prev, [it.path]: true }))}
                />
                <span className={`rv-badge sm ${it.kind}`}>{it.kind === "hdr" ? "EXR" : "IMG"}</span>
              </div>
            ) : (
              <div className="msg-res-thumb is-file">
                <span className="msg-res-ico">
                  <Icon
                    name={
                      it.kind === "pdf"
                        ? "file-text"
                        : it.kind === "archive"
                        ? "download"
                        : it.kind === "html"
                        ? "network"
                        : it.kind === "video"
                        ? "video"
                        : "image"
                    }
                    size={22}
                  />
                </span>
                <span className={`rv-badge sm ${it.kind}`}>
                  {it.kind === "archive"
                    ? (it.name.match(/\.(tar\.gz|tgz|zip|tar|7z|rar)$/i)?.[1] || "FILE").toUpperCase()
                    : it.kind.toUpperCase()}
                </span>
              </div>
            )}
            <span className="msg-res-name">{it.name}</span>
          </button>
        );
      })}
      {imgItems.length >= 2 && (
        <button
          type="button"
          className="msg-res-compare-btn"
          onClick={() => onPreviewMedia(imgItems[0].path, imgItems[1].path, extraImgPaths)}
          title="打开 A/B 卷帘与误差对比"
        >
          <span>⇄</span>
          <span>A/B 对比</span>
        </button>
      )}
    </div>
  );
});

function shortToolLabel(raw, maxLen = 68) {
  const s = String(raw || "").replace(/\s+/g, " ").trim();
  if (s.length <= maxLen) return s;
  return s.slice(0, maxLen - 1) + "…";
}

const ToolRow = React.memo(function ToolRow({ tool, workId }) {
  const { tr } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const full = String(tool.title || "").trim();
  const isLong = full.length > 90 || full.includes("\n");
  const icoName = tool.status === "completed" ? "check" : tool.status === "failed" ? "close" : "bolt";
  const stCls = tool.status === "in_progress" ? "running" : tool.status === "failed" ? "failed" : "";

  if (tool.has_detail && workId) {
    return (
      <ActivityText
        className={`tool-row ${stCls}`}
        label={tr("工具详情", "Tool details")}
        text={full}
        icon={icoName}
        workId={workId}
        toolId={tool.id}
      />
    );
  }

  return (
    <div
      className={`tool-row ${stCls} ${isLong ? "expandable" : ""} ${expanded ? "is-open" : ""}`}
      onClick={() => isLong && setExpanded((v) => !v)}
      title={isLong ? (expanded ? "点击收起完整命令" : "点击展开完整命令") : full}
    >
      <span className="tool-row-ico"><Icon name={icoName} size={13} /></span>
      <span className="tool-row-text">{expanded ? full : shortToolLabel(full, 96)}</span>
    </div>
  );
});

const ProgressLogItem = React.memo(function ProgressLogItem({ text, idx }) {
  const html = useMemo(() => renderMarkdown(text), [text]);
  return (
    <div className="msg-progress-item">
      <div className="msg-progress-step">步骤 #{idx + 1}</div>
      <div className="md-body msg-progress-md" dangerouslySetInnerHTML={{ __html: html }} />
    </div>
  );
});

function sameStringArray(a, b) {
  if (a === b) return true;
  const la = Array.isArray(a) ? a.length : 0;
  const lb = Array.isArray(b) ? b.length : 0;
  if (la !== lb) return false;
  for (let i = 0; i < la; i++) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function sameObjectArray(a, b, keys) {
  if (a === b) return true;
  const la = Array.isArray(a) ? a.length : 0;
  const lb = Array.isArray(b) ? b.length : 0;
  if (la !== lb) return false;
  for (let i = 0; i < la; i++) {
    const xa = a[i];
    const xb = b[i];
    if (xa === xb) continue;
    if (!xa || !xb) return false;
    for (let k = 0; k < keys.length; k++) {
      const key = keys[k];
      if (xa[key] !== xb[key]) return false;
    }
  }
  return true;
}

function areSingleMessagePropsEqual(prev, next) {
  if (prev.workId !== next.workId || prev.sessionCwd !== next.sessionCwd || prev.sshHost !== next.sshHost) return false;
  if (
    prev.onCopyText !== next.onCopyText ||
    prev.onPreviewMedia !== next.onPreviewMedia ||
    prev.onRollbackMessage !== next.onRollbackMessage ||
    prev.canRollback !== next.canRollback ||
    prev.isLastMessage !== next.isLastMessage
  ) {
    return false;
  }
  const a = prev.msg;
  const b = next.msg;
  if (a === b) return true;
  if (!a || !b) return false;
  if (
    a.id !== b.id ||
    a.role !== b.role ||
    a.turn_id !== b.turn_id ||
    a.text !== b.text ||
    Boolean(a.streaming) !== Boolean(b.streaming) ||
    a.created_at !== b.created_at ||
    a.speaker !== b.speaker ||
    a.to_mode !== b.to_mode ||
    a.title !== b.title ||
    a.detail !== b.detail ||
    a.thinking !== b.thinking
  ) {
    return false;
  }
  if (!sameStringArray(a.progress_logs, b.progress_logs)) return false;
  if (!sameObjectArray(a.tools, b.tools, ["id", "status", "title", "has_detail"])) return false;
  if (!sameObjectArray(a.images, b.images, ["url", "dataUrl", "name"])) return false;
  if (!sameObjectArray(a.files, b.files, ["id", "url", "name", "size", "mime_type"])) return false;
  return true;
}

export const SingleMessage = React.memo(function SingleMessage({
  msg,
  workId,
  sessionCwd = "",
  sshHost = "",
  onCopyText,
  onPreviewMedia,
  onRollbackMessage,
  canRollback = false,
  isLastMessage = false,
}) {
  const { tr } = useI18n();
  const { effectiveText, effectiveProgress } = useMemo(() => {
    const rawProgress = Array.isArray(msg.progress_logs) ? msg.progress_logs.filter((s) => String(s || "").trim()) : [];
    let text = String(msg.text || "");
    let progress = rawProgress;
    // If turn finished with no separate tail text, promote the last progress entry to main text
    if (!msg.streaming && !text.trim() && rawProgress.length > 0) {
      text = rawProgress[rawProgress.length - 1];
      progress = rawProgress.slice(0, -1);
    } else if (!msg.streaming && text.trim() && rawProgress.length > 0) {
      // Safeguard for live SSE messages where a trailing bookkeeping tool (update_steps) demoted the full report
      const tools = Array.isArray(msg.tools) ? msg.tools : [];
      const lastToolTitle = String(tools[tools.length - 1]?.title || "").trim();
      const lastProg = String(rawProgress[rawProgress.length - 1] || "").trim();
      const tailTrim = text.trim();
      if (
        /^(?:run\s+)?(?:update_steps|task_boundary)(?:\b|:)/i.test(lastToolTitle) &&
        tailTrim.length <= 160 &&
        lastProg.length >= Math.max(160, tailTrim.length * 2)
      ) {
        text = `${lastProg}\n\n${tailTrim}`;
        progress = rawProgress.slice(0, -1);
      }
    }
    return { effectiveText: text, effectiveProgress: progress };
  }, [msg.text, msg.streaming, msg.progress_logs, msg.tools]);

  const mdOpts = useMemo(
    () => ({
      resolveImage: (rawUrl) => {
        const clean = String(rawUrl || "").trim();
        if (!clean) return null;
        if (/^https?:\/\//i.test(clean)) {
          return { src: clean, name: clean.split("/").pop() || "image", previewPath: "" };
        }
        const resolved = resolveMediaTargetPath(clean, { cwd: sessionCwd, sshHost });
        if (!resolved || !IMG_EXT_RE.test(resolved)) return null;
        const isHdr = HDR_EXT_RE.test(resolved);
        return {
          src: mediaRenderUrl(resolved, { maxDim: 960, tm: isHdr ? "aces" : "none" }),
          name: resolved.split(/[\\/]/).pop() || "image",
          previewPath: resolved,
        };
      },
    }),
    [sessionCwd, sshHost]
  );

  const html = useMemo(
    () => (msg.role === "assistant" && effectiveText ? renderMarkdown(effectiveText, mdOpts) : ""),
    [msg.role, effectiveText, mdOpts]
  );
  const resultItems = useMemo(() => {
    if (msg.role !== "assistant" || msg.streaming) return [];
    const ctx = { cwd: sessionCwd, sshHost };
    const fromFinal = effectiveText ? extractResultPaths(effectiveText, ctx) : [];
    if (fromFinal.length > 0) return fromFinal;
    if (effectiveProgress.length > 0) return extractResultPaths(effectiveProgress.join("\n"), ctx);
    return [];
  }, [msg.role, effectiveText, effectiveProgress, msg.streaming, sessionCwd, sshHost]);

  if (msg.role === "mode_switch") {
    return (
      <div className={`msg-mode-switch ${msg.to_mode === "collab" ? "is-collab" : "is-solo"}`}>
        <div className="msg-mode-switch-title">
          {msg.to_mode === "collab"
            ? <><Icon name="branch" size={13} /> {tr(msg.title || "已转换为协作 Session", "Switched to Collaborative Session")}</>
            : <><Icon name="user" size={13} /> {tr(msg.title || "已转换为普通 Session", "Switched to Solo Session")}</>}
        </div>
        <div className="msg-mode-switch-detail">
          {msg.to_mode === "collab"
            ? tr(msg.detail || "", "Multiple collaborators can participate; messages are attributed to each speaker.")
            : tr(msg.detail || "", "Collaboration ended and previous invite links were revoked.")}
        </div>
      </div>
    );
  }

  if (msg.role === "user") {
    const imgs = msg.images || [];
    const files = msg.files || [];
    const speakerLabel = msg.speaker ? String(msg.speaker) : tr("你", "You");
    return (
      <div className="msg-row user">
        <div className="msg-role-head">
          <span>
            {msg.speaker ? <strong style={{ color: "var(--amber)" }}>{speakerLabel}</strong> : speakerLabel} ·{" "}
            {fmtRelative(msg.created_at)}
          </span>
          {canRollback && onRollbackMessage && !msg.streaming && msg.id ? (
            <span className="msg-head-actions">
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => onRollbackMessage(msg, "before")}
                title={tr("回滚到此消息之前，并将原内容填回输入框以便修改重发", "Roll back before this message and restore text into composer")}
              >
                <Icon name="refresh" size={12} /> {tr("从此重来", "Rewind")}
              </button>
            </span>
          ) : null}
        </div>
        <div className="msg-bubble-user">
          {imgs.length > 0 && (
            <div className="msg-images-grid">
              {imgs.map((img, idx) => {
                const src = appUrl(img.url || img.dataUrl || "");
                return (
                  <a key={idx} href={src || "#"} target="_blank" rel="noopener noreferrer" className="msg-image-link" title={img.name || tr("查看大图", "View full image")}>
                    <img src={src} alt={img.name || tr("图片", "Image")} />
                  </a>
                );
              })}
            </div>
          )}
          {files.length > 0 && (
            <div className="msg-files-list">
              {files.map((f, idx) => {
                const href = appUrl(f.url || "");
                const sizeText = formatFileSize(f.size);
                return (
                  <a
                    key={f.id || f.url || idx}
                    href={href || "#"}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="msg-file-card"
                    title={f.name || tr("打开或下载文件", "Open or download file")}
                  >
                    <span className="msg-file-ico"><Icon name={fileTypeIconName(f.name, f.mime_type)} size={14} /></span>
                    <span className="msg-file-name">{f.name || tr("附件", "File")}</span>
                    {sizeText ? <span className="msg-file-size">{sizeText}</span> : null}
                  </a>
                );
              })}
            </div>
          )}
          {msg.text ? <div data-chat-body="user" className="msg-user-text">{msg.text}</div> : null}
        </div>
      </div>
    );
  }

  if (msg.role === "error") {
    return (
      <div className="msg-row error">
        <div className="msg-role-head">
          <span><Icon name="alert" size={14} /> {tr("错误", "Error")} · {fmtRelative(msg.created_at)}</span>
        </div>
        <div className="msg-bubble-error">{msg.text}</div>
      </div>
    );
  }

  const tools = msg.tools || [];
  const runningTool = [...tools].reverse().find((t) => t.status === "in_progress");
  const failedCount = tools.filter((t) => t.status === "failed").length;
  const doneCount = tools.filter((t) => t.status === "completed").length;
  const latestProgress = effectiveProgress[effectiveProgress.length - 1] || "";
  const latestProgressPreview = shortToolLabel(latestProgress, 56);

  return (
    <div className="msg-row assistant">
      <div className="msg-role-head">
        <span>Agent · {msg.streaming ? tr("实时输出中…", "Streaming…") : fmtRelative(msg.created_at)}</span>
        <span className="msg-head-actions">
          {canRollback && onRollbackMessage && !msg.streaming && !isLastMessage && msg.id ? (
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => onRollbackMessage(msg, "after")}
              title={tr("回滚到这条回复，放弃其后的所有轮次", "Roll back to this reply and discard subsequent turns")}
            >
              <Icon name="refresh" size={12} /> {tr("回滚至此", "Rollback Here")}
            </button>
          ) : null}
          {effectiveText ? (
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => onCopyText?.(effectiveText)}
              title={effectiveProgress.length > 0 ? tr("复制最终报告正文", "Copy final report") : tr("复制", "Copy")}
            >
              {effectiveProgress.length > 0 ? tr("复制报告", "Copy Report") : tr("复制", "Copy")}
            </button>
          ) : null}
        </span>
      </div>
      <div className={`msg-bubble-assistant ${msg.streaming ? "streaming" : ""}`}>
        {msg.thinking ? (
          <details className="msg-thinking">
            <summary><Icon name="chat" size={14} /> {tr("思考过程", "Thinking")}</summary>
            <div className="msg-thinking-body">{msg.thinking}</div>
          </details>
        ) : null}
        {tools.length > 0 ? (
          <details className={`msg-tools-box ${runningTool ? "is-running" : ""}`}>
            <summary className="msg-tools-summary">
              {runningTool ? (
                <>
                  <span><Icon name="bolt" size={14} /> {tr(`执行中（${doneCount}/${tools.length}）：`, `Running (${doneCount}/${tools.length}): `)}</span>
                  <span className="msg-tools-preview">{shortToolLabel(runningTool.title, 64)}</span>
                </>
              ) : (
                <>
                  <span>
                    <Icon name="wrench" size={14} /> {tr(`已执行 ${tools.length} 步工具调用`, `Ran ${tools.length} tool call${tools.length > 1 ? "s" : ""}`)}
                    {failedCount ? tr(`（${failedCount} 步失败）`, ` (${failedCount} failed)`) : ""}
                  </span>
                </>
              )}
            </summary>
            <div className="msg-tools-list">
              {tools.map((t, idx) => (
                <ToolRow key={t.id || idx} tool={t} workId={workId} />
              ))}
            </div>
          </details>
        ) : null}
        {effectiveProgress.length > 0 ? (
          <details className="msg-progress-box">
            <summary className="msg-progress-summary">
              <span className="msg-progress-badge"><Icon name="copy" size={13} /> {tr(`过程输出（${effectiveProgress.length} 段）`, `Progress (${effectiveProgress.length})`)}</span>
              <span className="msg-progress-preview">{latestProgressPreview}</span>
            </summary>
            <div className="msg-progress-list">
              {effectiveProgress.map((seg, idx) => (
                <ProgressLogItem key={idx} text={seg} idx={idx} />
              ))}
            </div>
          </details>
        ) : null}
        {effectiveProgress.length > 0 && effectiveText && !msg.streaming ? (
          <div className="msg-final-divider">
            <span><Icon name="pin" size={14} /> {tr("最终汇报", "Final Report")}</span>
          </div>
        ) : null}
        {effectiveText ? (
          <div data-chat-body="assistant" className="md-body" dangerouslySetInnerHTML={{ __html: html }} />
        ) : msg.streaming && latestProgress ? (
          <ActivityText
            key={latestProgress}
            className="streaming-dots"
            label={tr("最新进展", "Latest")}
            text={latestProgress}
            workId={workId}
            messageId={msg.id}
          />
        ) : msg.streaming ? (
          <div className="streaming-dots">
            <Icon name="bolt" size={13} /> {tr("正在思考并生成回复…", "Thinking and generating reply…")}
          </div>
        ) : null}
        {resultItems.length > 0 && <ResultStrip items={resultItems} onPreviewMedia={onPreviewMedia} msgKey={msg.id || msg.created_at || ""} />}
      </div>
    </div>
  );
}, areSingleMessagePropsEqual);

const HISTORY_REVEAL_STEP = 6;
const INITIAL_REVEALED_OLDER = 4;
const AUTO_LOAD_TOP_THRESHOLD_PX = 160;
const AUTO_LOAD_COOLDOWN_MS = 320;

export const MessageList = React.memo(function MessageList({
  messages,
  workId,
  sessionCwd = "",
  sshHost = "",
  hasMoreOlder = false,
  totalMessages = 0,
  loadingOlder = false,
  onLoadOlder,
  emptyText,
  onCopyText,
  onLocalLink,
  onPreviewMedia,
  onRollbackMessage,
  canRollback = false,
  scrollSignal,
  onNearBottomChange,
  scrollBottomTick = 0,
  bottomPadPx = null,
  extraClass = "",
}) {
  const { tr } = useI18n();
  const scrollerRef = useRef(null);
  const stickToBottomRef = useRef(true);
  const nearBottomReportedRef = useRef(true);
  const didInitialScrollRef = useRef(false);
  const lastSignalRef = useRef(null);
  const lastTailKeyRef = useRef("");
  const lastTailIdRef = useRef("");
  const lastScrollTopRef = useRef(0);
  const lastAutoLoadAtRef = useRef(0);
  const scrollAnchorRef = useRef(null);
  const [revealedOlderCount, setRevealedOlderCount] = useState(INITIAL_REVEALED_OLDER);

  // Split into older turns + latest turn (open with recent few turns visible, seamlessly load earlier upward)
  const { olderMsgs, latestMsgs } = useMemo(() => {
    const list = messages || [];
    let lastUserIdx = -1;
    for (let i = list.length - 1; i >= 0; i--) {
      if (list[i].role === "user") {
        lastUserIdx = i;
        break;
      }
    }
    if (lastUserIdx > 0) {
      return { olderMsgs: list.slice(0, lastUserIdx), latestMsgs: list.slice(lastUserIdx) };
    }
    return { olderMsgs: [], latestMsgs: list };
  }, [messages]);

  const visibleOlderMsgs = useMemo(
    () => (revealedOlderCount > 0 ? olderMsgs.slice(-revealedOlderCount) : []),
    [olderMsgs, revealedOlderCount]
  );

  const hiddenLoadedCount = Math.max(0, olderMsgs.length - visibleOlderMsgs.length);
  const serverUnloadedCount = hasMoreOlder ? Math.max(0, totalMessages - (messages || []).length) : 0;
  const remainingOlderCount = hiddenLoadedCount + serverUnloadedCount;
  const nextChunkSize = Math.min(HISTORY_REVEAL_STEP, remainingOlderCount);

  // Reset scroll tracking ONLY when switching to a different session
  useEffect(() => {
    if (lastSignalRef.current !== scrollSignal) {
      lastSignalRef.current = scrollSignal;
      didInitialScrollRef.current = false;
      stickToBottomRef.current = true;
      nearBottomReportedRef.current = true;
      onNearBottomChange?.(true);
      lastTailKeyRef.current = "";
      lastTailIdRef.current = "";
      lastScrollTopRef.current = 0;
      lastAutoLoadAtRef.current = 0;
      scrollAnchorRef.current = null;
      setRevealedOlderCount(INITIAL_REVEALED_OLDER);
    }
  }, [scrollSignal, onNearBottomChange]);

  // Pixel-accurate scroll anchoring when older messages are prepended (runs synchronously before paint!)
  useLayoutEffect(() => {
    const anchor = scrollAnchorRef.current;
    const el = scrollerRef.current;
    if (!anchor || !el) return;
    if (Date.now() - anchor.ts > 15000) {
      scrollAnchorRef.current = null;
      return;
    }
    const curVisibleCount = visibleOlderMsgs.length + latestMsgs.length;
    if (curVisibleCount <= anchor.prevVisibleCount) return;

    const delta = el.scrollHeight - anchor.prevScrollHeight;
    if (delta > 0) {
      // Auto-load keeps exact pixel lock for seamless scrolling; manual click at top gives a tiny 36px peek
      const peek = !anchor.auto && anchor.prevScrollTop < 24 ? Math.min(36, delta) : 0;
      const nextTop = Math.max(0, anchor.prevScrollTop + delta - peek);
      el.scrollTop = nextTop;
      lastScrollTopRef.current = nextTop;
    }
    scrollAnchorRef.current = null;
  }, [visibleOlderMsgs.length, latestMsgs.length]);

  const handleLoadMoreOlder = (opts = {}) => {
    if (remainingOlderCount <= 0) return;
    const isAuto = Boolean(opts?.auto);
    const needServerNow = revealedOlderCount + HISTORY_REVEAL_STEP > olderMsgs.length && hasMoreOlder;
    if (needServerNow && loadingOlder) return;

    const el = scrollerRef.current;
    if (el) {
      scrollAnchorRef.current = {
        prevScrollHeight: el.scrollHeight,
        prevScrollTop: el.scrollTop,
        prevVisibleCount: visibleOlderMsgs.length + latestMsgs.length,
        auto: isAuto,
        ts: Date.now(),
      };
    }
    stickToBottomRef.current = false;
    const targetReveal = revealedOlderCount + HISTORY_REVEAL_STEP;
    setRevealedOlderCount(targetReveal);

    // Proactively prefetch next small batch from server 1 step ahead so upward scrolling feels instant (0ms)
    if (hasMoreOlder && !loadingOlder && targetReveal + HISTORY_REVEAL_STEP > olderMsgs.length) {
      onLoadOlder?.(targetReveal + latestMsgs.length + HISTORY_REVEAL_STEP * 2);
    }
  };

  // Imperative jump-to-bottom trigger (e.g. mobile floating "↓ 回复" pill or user just sent a message)
  useEffect(() => {
    if (!scrollBottomTick) return;
    stickToBottomRef.current = true;
    nearBottomReportedRef.current = true;
    scrollAnchorRef.current = null;
    onNearBottomChange?.(true);
    const pin = () => {
      const el = scrollerRef.current;
      if (!el) return;
      el.scrollTop = el.scrollHeight;
      lastScrollTopRef.current = el.scrollTop;
    };
    requestAnimationFrame(() => {
      pin();
      requestAnimationFrame(pin);
    });
    const t = setTimeout(pin, 180);
    return () => clearTimeout(t);
  }, [scrollBottomTick, onNearBottomChange]);

  const handleScroll = () => {
    const el = scrollerRef.current;
    if (!el) return;
    const curTop = el.scrollTop;
    const prevTop = lastScrollTopRef.current;
    lastScrollTopRef.current = curTop;

    const distFromBottom = el.scrollHeight - curTop - el.clientHeight;
    const isScrollable = el.scrollHeight > el.clientHeight + 80;
    stickToBottomRef.current = distFromBottom < 64;

    if (onNearBottomChange) {
      let nextNear = nearBottomReportedRef.current;
      if (!isScrollable || distFromBottom < 48) {
        nextNear = true;
      } else if (distFromBottom > 110) {
        nextNear = false;
      }
      if (nextNear !== nearBottomReportedRef.current) {
        nearBottomReportedRef.current = nextNear;
        onNearBottomChange(nextNear);
      }
    }

    // Auto-load older messages smoothly BEFORE hitting scrollTop === 0 (avoids mobile pull-to-refresh!)
    const scrollingUp = curTop < prevTop;
    if (
      didInitialScrollRef.current &&
      scrollingUp &&
      curTop <= AUTO_LOAD_TOP_THRESHOLD_PX &&
      remainingOlderCount > 0 &&
      !scrollAnchorRef.current &&
      Date.now() - lastAutoLoadAtRef.current >= AUTO_LOAD_COOLDOWN_MS
    ) {
      lastAutoLoadAtRef.current = Date.now();
      handleLoadMoreOlder({ auto: true });
    }
  };

  useEffect(() => {
    const el = scrollerRef.current;
    const list = messages || [];
    if (!el || list.length === 0) return;

    const last = list[list.length - 1];
    const lastId = String(last?.id || "");
    const prevTailId = lastTailIdRef.current;
    lastTailIdRef.current = lastId;

    // Track ONLY the tail message so prepending older history at the head NEVER yanks scroll back to bottom
    const tailKey = `${lastId}:${(last?.text || "").length}:${last?.streaming ? 1 : 0}:${(last?.progress_logs || []).length}:${(last?.tools || []).length}`;
    const isInitialLoad = !didInitialScrollRef.current;
    const tailChanged = tailKey !== lastTailKeyRef.current;
    lastTailKeyRef.current = tailKey;

    const pinToBottom = () => {
      if (scrollerRef.current && stickToBottomRef.current && !scrollAnchorRef.current) {
        scrollerRef.current.scrollTop = scrollerRef.current.scrollHeight;
        lastScrollTopRef.current = scrollerRef.current.scrollTop;
      }
    };

    if (isInitialLoad) {
      didInitialScrollRef.current = true;
      requestAnimationFrame(() => {
        if (scrollerRef.current) {
          scrollerRef.current.scrollTop = scrollerRef.current.scrollHeight;
          lastScrollTopRef.current = scrollerRef.current.scrollTop;
          stickToBottomRef.current = true;
          nearBottomReportedRef.current = true;
          onNearBottomChange?.(true);
        }
      });
      return;
    }

    // If a brand-new user message was just appended (including optimistic send), ALWAYS scroll to it
    // even if the user had previously scrolled up reading older history!
    const isNewUserSend =
      tailChanged &&
      last?.role === "user" &&
      (Boolean(last?._optimistic) || (Boolean(lastId) && lastId !== prevTailId));

    if (isNewUserSend) {
      scrollAnchorRef.current = null;
      stickToBottomRef.current = true;
      nearBottomReportedRef.current = true;
      onNearBottomChange?.(true);
      requestAnimationFrame(() => {
        pinToBottom();
        requestAnimationFrame(pinToBottom);
      });
      const t = setTimeout(pinToBottom, 180);
      return () => clearTimeout(t);
    }

    // Only follow new agent output if the user is ALREADY at the bottom; never fight upward scrolling!
    if (tailChanged && stickToBottomRef.current && !scrollAnchorRef.current) {
      requestAnimationFrame(pinToBottom);
    }
  }, [messages, scrollSignal, onNearBottomChange]);

  // Keep pinned at bottom when dynamic mobile composer height changes (e.g. expanding/collapsing prediction bar)
  useEffect(() => {
    if (bottomPadPx == null) return;
    if (stickToBottomRef.current && scrollerRef.current) {
      requestAnimationFrame(() => {
        if (scrollerRef.current && stickToBottomRef.current) {
          scrollerRef.current.scrollTop = scrollerRef.current.scrollHeight;
        }
      });
    }
  }, [bottomPadPx]);

  const handleClick = (e) => {
    const copyBtn = e.target.closest("[data-copy-code]");
    if (copyBtn) {
      const pre = copyBtn.closest(".md-code-wrap")?.querySelector("pre code");
      if (pre) {
        onCopyText?.(pre.textContent || "");
        copyBtn.textContent = tr("已复制", "Copied");
        setTimeout(() => {
          if (copyBtn.isConnected) copyBtn.textContent = tr("复制", "Copy");
        }, 1200);
      }
      return;
    }
    const inlineImg = e.target.closest("img.md-inline-img[data-preview-path]");
    if (inlineImg) {
      e.preventDefault();
      e.stopPropagation();
      const previewPath = inlineImg.dataset.previewPath || "";
      if (previewPath) {
        const msgBox = inlineImg.closest(".msg-row");
        const siblings = msgBox
          ? Array.from(msgBox.querySelectorAll("img.md-inline-img[data-preview-path]"))
              .map((el) => el.dataset.previewPath || "")
              .filter(Boolean)
          : [previewPath];
        onPreviewMedia?.(previewPath, "", siblings);
      }
      return;
    }
    const localLink = e.target.closest("a.md-local-link, a[href^='file:']");
    if (localLink) {
      e.preventDefault();
      e.stopPropagation();
      const url = localLink.dataset.localUrl || localLink.getAttribute("href") || "";
      if (url) onLocalLink?.(url, Boolean(e.shiftKey || e.altKey));
    }
  };

  return (
    <div
      data-chat-scope={`work:${workId}`}
      className={`session-chat-scroll ${extraClass}`.trim()}
      style={bottomPadPx != null ? { paddingBottom: `${bottomPadPx}px` } : undefined}
      ref={scrollerRef}
      onScroll={handleScroll}
      onClick={handleClick}
    >
      {!messages || messages.length === 0 ? (
        <div className="empty-state">{emptyText || tr("新会话已就绪，直接在下方输入消息开始对话。", "Session ready. Type a message below to start.")}</div>
      ) : (
        <div className="session-messages">
          {(remainingOlderCount > 0 || visibleOlderMsgs.length > INITIAL_REVEALED_OLDER) && (
            <div className="older-turns-bar">
              {remainingOlderCount > 0 ? (
                <button
                  type="button"
                  className="older-load-btn"
                  disabled={loadingOlder && hiddenLoadedCount === 0}
                  onClick={() => handleLoadMoreOlder({ auto: false })}
                >
                  {loadingOlder && hiddenLoadedCount === 0
                    ? tr("正在加载更早历史…", "Loading older messages…")
                    : tr(
                        `↑ 上滑自动加载更早 ${nextChunkSize} 条（还有 ${remainingOlderCount} 条）`,
                        `↑ Load ${nextChunkSize} older messages (${remainingOlderCount} left)`
                      )}
                </button>
              ) : (
                <span className="older-all-done">{tr("已到最早一条历史对话", "Start of conversation")}</span>
              )}
            </div>
          )}
          {visibleOlderMsgs.map((m, idx) => (
            <SingleMessage
              key={m.id || `old-${m.created_at || ""}-${m.role}-${visibleOlderMsgs.length - idx}`}
              msg={m}
              workId={workId}
              sessionCwd={sessionCwd}
              sshHost={sshHost}
              onCopyText={onCopyText}
              onPreviewMedia={onPreviewMedia}
              onRollbackMessage={onRollbackMessage}
              canRollback={canRollback}
              isLastMessage={latestMsgs.length === 0 && idx === visibleOlderMsgs.length - 1}
            />
          ))}
          {latestMsgs.map((m, idx) => (
            <SingleMessage
              key={m.id || `cur-${idx}`}
              msg={m}
              workId={workId}
              sessionCwd={sessionCwd}
              sshHost={sshHost}
              onCopyText={onCopyText}
              onPreviewMedia={onPreviewMedia}
              onRollbackMessage={onRollbackMessage}
              canRollback={canRollback}
              isLastMessage={idx === latestMsgs.length - 1}
            />
          ))}
        </div>
      )}
    </div>
  );
});
