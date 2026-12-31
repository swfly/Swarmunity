import { useChatTools } from "./ChatTools";
import React, { useEffect, useMemo, useRef, useState } from "react";
import { Icon, fileTypeIconName } from "./Icons";
import { appUrl, fileKindIcon, formatFileSize, getBrandAssets } from "../api";
import { tr, useI18n } from "../i18n";
import { renderInlineMd, renderMarkdown } from "../markdown";

function fmtSize(bytes) {
  return formatFileSize(bytes);
}

function summarizeTools(tools, t = tr) {
  if (!tools || tools.length === 0) return "";
  const hasAudio = tools.some((tl) => {
    const s = String(tl.title || "").toLowerCase();
    return /\.(mp3|wav|m4a|flac|ogg|aac|opus)\b/.test(s) || s.includes("aud-");
  });
  const hasCtl = tools.some((tl) => String(tl.title || "").toLowerCase().includes("zhongling.ctl"));
  if (hasAudio && hasCtl) {
    return <><Icon name="headphones" size={13} /> {t(`已听音频并查询了实时状态（${tools.length} 步）`, `Listened to audio & checked live status (${tools.length} steps)`)}</>;
  }
  if (hasAudio) return <><Icon name="headphones" size={13} /> {t("已聆听音频", "Listened to audio")}</>;
  if (hasCtl) return <><Icon name="bolt" size={13} /> {t(`已查询/操作实时状态（${tools.length} 步）`, `Queried/updated live status (${tools.length} steps)`)}</>;
  return <><Icon name="wrench" size={13} /> {t(`已执行 ${tools.length} 步工具`, `Ran ${tools.length} tool steps`)}</>;
}

export const AssistantAttachmentsPreview = React.memo(function AssistantAttachmentsPreview({ attachments, onRemove }) {
  const { tr } = useI18n();
  if (!attachments || attachments.length === 0) return null;
  return (
    <div className="chat-att-pending">
      {attachments.map((att) => (
        <div
          key={att.id || att.url}
          className={`chat-att-chip ${att.kind === "audio" ? "is-audio" : att.kind === "file" ? "is-file" : "is-img"}`}
        >
          {att.kind === "image" ? (
            <img src={appUrl(att.url)} alt={att.name} className="chat-att-thumb" />
          ) : (
            <span className="chat-att-ico">
              <Icon name={att.kind === "audio" ? "music" : fileTypeIconName(att.name, att.mime_type)} size={14} />
            </span>
          )}
          <span className="chat-att-name" title={att.name}>
            {att.name}
            {att.size ? ` (${fmtSize(att.size)})` : ""}
          </span>
          {onRemove && (
            <button type="button" className="chat-att-rm" onClick={() => onRemove(att.id || att.url)} aria-label={tr("移除", "Remove")}>
              ×
            </button>
          )}
        </div>
      ))}
    </div>
  );
});

function sameObjectArray(a, b, keys) {
  if (a === b) return true;
  const la = Array.isArray(a) ? a.length : 0;
  const lb = Array.isArray(b) ? b.length : 0;
  if (la !== lb) return false;
  if (la === 0) return true;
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

function sameHandoff(a, b) {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.kind === b.kind &&
    a.action === b.action &&
    a.peer_short === b.peer_short &&
    a.peer === b.peer &&
    a.instruction === b.instruction &&
    a.preview === b.preview
  );
}

function areAssistantMsgEqual(prevProps, nextProps) {
  const a = prevProps.msg;
  const b = nextProps.msg;
  if (a === b) return true;
  if (!a || !b) return false;
  if (
    a.id !== b.id ||
    a.role !== b.role ||
    a.content !== b.content ||
    Boolean(a.error) !== Boolean(b.error) ||
    Boolean(a.streaming) !== Boolean(b.streaming)
  ) {
    return false;
  }
  if (!sameHandoff(a.handoff, b.handoff)) return false;
  if (!sameObjectArray(a.attachments, b.attachments, ["id", "kind", "name", "url", "size", "mime_type"])) return false;
  if (!sameObjectArray(a.tools, b.tools, ["id", "status", "title"])) return false;
  if (!sameObjectArray(a.actions, b.actions, ["type", "label", "detail"])) return false;
  return true;
}

function parseLegacyA2AHandoff(content, t = tr) {
  const s = String(content || "");
  if (/^【[^】]{1,8}指示：代发站内信/.test(s)) {
    const peerM = s.match(/^- 目标节点：(.+)$/m);
    const instM = s.match(/^- [^：\n]{1,8}指示：(.+)$/m);
    const actM = s.match(/^- 动作类型：(.+)$/m);
    const peerRaw = (peerM?.[1] || "").trim();
    const peerShort = peerRaw.split("@")[0] || peerRaw || t("外部节点", "External Node");
    return {
      kind: "a2a_instruct",
      action: (actM?.[1] || "").includes("回复") ? "reply" : "compose",
      peer_short: peerShort,
      peer: peerRaw,
      instruction: (instM?.[1] || "").trim(),
      preview: "",
    };
  }
  if (!s.startsWith("【转交处理外联邮件")) return null;
  const peerM = s.match(/^- 来信(?:节点|人)：(.+)$/m);
  const instM = s.match(/^- 我的交代事项：(.+)$/m);
  const bodyM = s.match(/【最新来信[^\n]*】\n([\s\S]*?)(?:\n【最新来信|\n<\/EXTERNAL_PEER_MAIL>)/);
  const peerRaw = (peerM?.[1] || "").trim();
  const peerShort = peerRaw.split("@")[0] || peerRaw || t("外部节点", "External Node");
  const inst = (instM?.[1] || "").trim();
  const isDefaultInst = inst.startsWith("请结合本机实际情况帮我处理这封外联来信");
  const preview = (bodyM?.[1] || "").replace(/\s+/g, " ").trim().slice(0, 110);
  return {
    kind: "a2a_mail",
    peer_short: peerShort,
    peer: peerRaw,
    instruction: isDefaultInst ? "" : inst,
    preview,
  };
}

export const AssistantMessageBubble = React.memo(function AssistantMessageBubble({ msg }) {
  const { tr } = useI18n();
  const atts = msg.attachments || [];
  const tools = msg.tools || [];
  const toolSummary = useMemo(() => summarizeTools(tools, tr), [tools, tr]);
  const handoff = useMemo(() => {
    if (msg.role !== "user") return null;
    if (msg.handoff && (msg.handoff.kind === "a2a_mail" || msg.handoff.kind === "a2a_instruct")) {
      return msg.handoff;
    }
    return parseLegacyA2AHandoff(msg.content, tr);
  }, [msg.role, msg.handoff, msg.content, tr]);
  const hasHandoff = Boolean(handoff);
  const renderedHtml = useMemo(() => {
    if (hasHandoff || !msg.content) return "";
    return msg.role === "assistant" ? renderMarkdown(msg.content) : renderInlineMd(msg.content);
  }, [hasHandoff, msg.role, msg.content]);
  const handoffTitle =
    handoff?.kind === "a2a_instruct"
      ? handoff.action === "reply"
        ? <><Icon name="mail" size={13} /> {tr("指示回复", "Reply Instruction")}</>
        : <><Icon name="mail" size={13} /> {tr("指示发信", "Compose Instruction")}</>
      : <><Icon name="mail" size={13} /> {tr("转交站内信", "Forwarded Peer Mail")}</>;

  return (
    <div className={`chat-bubble ${msg.role} ${msg.error ? "is-error" : ""} ${msg.streaming ? "is-streaming" : ""}`}>
      {atts.length > 0 && (
        <div className="chat-bubble-atts">
          {atts.map((att, ai) =>
            att.kind === "audio" ? (
              <div key={att.id || ai} className="chat-audio-card">
                <div className="chat-audio-meta">
                  <span><Icon name="music" size={14} /> {att.name || tr("音频", "Audio")}</span>
                  {att.size ? <span className="muted-sm">{fmtSize(att.size)}</span> : null}
                </div>
                <audio controls preload="metadata" src={appUrl(att.url)} className="chat-audio-player" />
              </div>
            ) : att.kind === "file" ? (
              <a
                key={att.id || ai}
                href={appUrl(att.url)}
                target="_blank"
                rel="noopener noreferrer"
                className="chat-file-card"
                title={att.name || tr("下载附件", "Download file")}
              >
                <span className="msg-file-ico"><Icon name={fileTypeIconName(att.name, att.mime_type)} size={14} /></span>
                <span className="msg-file-name">{att.name || tr("附件", "File")}</span>
                {att.size ? <span className="msg-file-size">{fmtSize(att.size)}</span> : null}
              </a>
            ) : (
              <a
                key={att.id || ai}
                href={appUrl(att.url)}
                target="_blank"
                rel="noopener noreferrer"
                className="chat-img-att-link"
              >
                <img src={appUrl(att.url)} alt={att.name || tr("图片", "Image")} className="chat-img-att" />
              </a>
            )
          )}
        </div>
      )}

      {msg.role === "assistant" && tools.length > 0 && (
        <details className="chat-tools-mini">
          <summary>{toolSummary}</summary>
          <div className="chat-tools-mini-list">
            {tools.map((t, ti) => (
              <div key={t.id || ti} className="chat-tools-mini-row">
                <Icon name={t.status === "completed" ? "check" : "bolt"} size={13} /> {String(t.title || "tool").slice(0, 120)}
              </div>
            ))}
          </div>
        </details>
      )}

      {handoff ? (
        <div className="chat-handoff-card">
          <div className="chat-handoff-head">
            <span>{handoffTitle}</span>
            <span className="chat-handoff-peer">{handoff.peer_short || handoff.peer}</span>
          </div>
          {handoff.preview ? <div className="chat-handoff-preview">“{handoff.preview}”</div> : null}
          {handoff.instruction ? (
            <div className="chat-handoff-inst">{handoff.instruction}</div>
          ) : (
            <div className="chat-handoff-inst muted-sm">{tr("请查核后处理或汇报建议", "Please review and handle or suggest next steps")}</div>
          )}
        </div>
      ) : renderedHtml ? (
        msg.role === "assistant" ? (
          <div data-chat-body="assistant" className="md-body" dangerouslySetInnerHTML={{ __html: renderedHtml }} />
        ) : (
          <div data-chat-body="user" dangerouslySetInnerHTML={{ __html: renderedHtml }} />
        )
      ) : null}

      {(msg.actions || []).length > 0 && (
        <div className="chat-actions-applied">
          {msg.actions.map((a, ai) => {
            const isErr = String(a.type || "").endsWith("_error");
            return (
              <div key={ai} className={`action-pill ${isErr ? "error" : ""}`}>
                <Icon name={isErr ? "close" : "check"} size={13} /> {a.label}
                {a.detail ? `${tr("：", ": ")}${a.detail.slice(0, 70)}` : ""}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}, areAssistantMsgEqual);

export const WatchersStrip = React.memo(function WatchersStrip({
  watchers = [],
  routinesCount = 0,
  routinesPausedAll = false,
  onCancelWatcher,
  onOpenRoutines,
  compact = false,
}) {
  const { tr } = useI18n();
  const [expanded, setExpanded] = useState(false);
  const list = Array.isArray(watchers) ? watchers : [];
  if (list.length === 0 && !routinesCount) return null;

  const first = list[0];
  const summary =
    list.length === 0
      ? routinesPausedAll
        ? tr(`${routinesCount} 条定时（已暂停）`, `${routinesCount} routines (paused)`)
        : tr(`${routinesCount} 条待触发定时`, `${routinesCount} scheduled`)
      : list.length === 1
      ? `${first.source_title || first.source_work_id?.slice(0, 8)}${
          first.target_title ? ` → ${first.target_title}` : tr("（完成后提醒）", " (remind when done)")
        }`
      : tr(`${first.source_title || ""} 等 ${list.length} 条联动`, `${first.source_title || ""} & ${list.length} watchers`);

  return (
    <div className={`watchers-strip ${compact ? "compact" : ""}`}>
      <div className="watchers-strip-head">
        <button
          type="button"
          className="watchers-strip-toggle"
          onClick={() => {
            if (list.length === 0 && onOpenRoutines) {
              onOpenRoutines();
            } else {
              setExpanded((v) => !v);
            }
          }}
        >
          <span className="watchers-badge">
            <Icon name={list.length > 0 ? "eye" : "clock"} size={13} />{" "}
            {list.length > 0
              ? tr(`盯盘中 (${list.length})`, `Watching (${list.length})`)
              : tr(`定时 (${routinesCount})`, `Routines (${routinesCount})`)}
          </span>
          <span className="watchers-summary">{summary}</span>
          {list.length > 0 && <span className="watchers-chev">{expanded ? "▴" : "▾"}</span>}
        </button>
        {onOpenRoutines && (
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            onClick={() => onOpenRoutines()}
            title={tr("管理后台盯盘与定时提醒", "Manage watchers & scheduled routines")}
          >
            {tr("管理", "Manage")}
          </button>
        )}
        {!expanded && list.length === 1 && onCancelWatcher && (
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            onClick={() => onCancelWatcher(first.id)}
            title={tr("取消这条后台盯盘", "Cancel this background watcher")}
          >
            {tr("取消", "Cancel")}
          </button>
        )}
      </div>
      {expanded && (
        <div className="watchers-list">
          {list.map((w) => (
            <div key={w.id} className="watcher-row">
              <div className="watcher-row-main">
                <div className="watcher-row-title">
                  <strong>{w.source_title || w.source_work_id?.slice(0, 8)}</strong>
                  {w.target_title ? (
                    <>
                      <span className="muted-sm">{tr(" 结束后通知 → ", " finishes → notify ")}</span>
                      <strong>{w.target_title}</strong>
                    </>
                  ) : (
                    <span className="muted-sm">{tr(" 结束后提醒我", " finishes → remind me")}</span>
                  )}
                </div>
                {w.prompt && <div className="watcher-row-prompt">{w.prompt}</div>}
              </div>
              {onCancelWatcher && (
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => onCancelWatcher(w.id)}
                  title={tr("取消这条后台盯盘", "Cancel this background watcher")}
                >
                  {tr("取消", "Cancel")}
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
});

function shortStreamLabel(raw, maxLen = 68) {
  const s = String(raw || "").replace(/\s+/g, " ").trim();
  if (s.length <= maxLen) return s;
  return s.slice(0, maxLen - 1) + "…";
}

function fmtElapsedSec(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}m${r < 10 ? "0" : ""}${r}s`;
}

const AssistantStreamingBubble = React.memo(function AssistantStreamingBubble({
  streamingMessage,
  running,
  statusDetail,
  brand,
  undercover,
}) {
  const { tr } = useI18n();
  const [nowMs, setNowMs] = useState(() => Date.now());
  const localStartRef = useRef(Date.now());

  const streamContent = String(streamingMessage?.content || "");
  const streamThinking = String(streamingMessage?.thinking || "");
  const tools = Array.isArray(streamingMessage?.tools) ? streamingMessage.tools : [];

  useEffect(() => {
    localStartRef.current = Date.now();
  }, [streamingMessage?.id]);

  useEffect(() => {
    if (!running && !streamingMessage) return;
    const t = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(t);
  }, [running, streamingMessage]);

  const streamingHtml = useMemo(
    () => (streamContent ? renderMarkdown(streamContent) : ""),
    [streamContent]
  );

  const createdMs = streamingMessage?.created_at ? Date.parse(streamingMessage.created_at) : NaN;
  const startMs = !Number.isNaN(createdMs) ? Math.min(createdMs, localStartRef.current) : localStartRef.current;
  const elapsedSec = Math.max(0, Math.floor((nowMs - startMs) / 1000));

  const runningTool = [...tools].reverse().find((t) => t.status === "in_progress");
  const doneCount = tools.filter((t) => t.status === "completed").length;
  const failedCount = tools.filter((t) => t.status === "failed").length;
  const isTimerSleeping = String(statusDetail || "").includes("定时等待");

  const cleanStatus = useMemo(() => {
    const raw = String(statusDetail || "").trim();
    if (!raw) return "";
    return undercover ? raw.replaceAll(brand.name, tr("系统", "System")) : raw;
  }, [statusDetail, undercover, brand.name, tr]);

  const phaseLabel = isTimerSleeping
    ? tr("定时等待中", "Timer waiting")
    : runningTool
    ? tr(`执行工具 (${doneCount}/${tools.length})`, `Running tool (${doneCount}/${tools.length})`)
    : streamContent
    ? tr("输出中", "Streaming")
    : streamThinking
    ? tr("思考中", "Thinking")
    : tr("处理中", "Working");

  const thinkingTail = useMemo(() => {
    if (!streamThinking) return "";
    const lines = streamThinking.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    return shortStreamLabel(lines[lines.length - 1] || streamThinking, 56);
  }, [streamThinking]);

  return (
    <div className="chat-bubble assistant is-streaming">
      <div className="chat-stream-head">
        <span className="chat-stream-head-left">
          <span className={`chat-live-dot ${isTimerSleeping ? "is-idle" : ""}`} aria-hidden="true" />
          <span className="chat-stream-phase">{phaseLabel}</span>
        </span>
        {elapsedSec >= 2 && <span className="chat-stream-timer">{fmtElapsedSec(elapsedSec)}</span>}
      </div>

      {streamThinking ? (
        <details className="msg-thinking chat-stream-thinking">
          <summary>
            <Icon name="chat" size={13} /> {tr("思考过程", "Thinking")}
            {thinkingTail ? <span className="chat-thinking-preview"> · {thinkingTail}</span> : null}
          </summary>
          <div className="msg-thinking-body">{streamThinking}</div>
        </details>
      ) : null}

      {tools.length > 0 ? (
        <details className={`msg-tools-box chat-stream-tools ${runningTool ? "is-running" : ""}`}>
          <summary className="msg-tools-summary">
            {runningTool ? (
              <>
                <span>
                  <Icon name="bolt" size={13} /> {tr(`执行中（${doneCount}/${tools.length}）：`, `Running (${doneCount}/${tools.length}): `)}
                </span>
                <span className="msg-tools-preview">{shortStreamLabel(runningTool.title, 58)}</span>
              </>
            ) : (
              <span>
                <Icon name="wrench" size={13} /> {tr(`已执行 ${tools.length} 步工具调用`, `Ran ${tools.length} tool call${tools.length > 1 ? "s" : ""}`)}
                {failedCount ? tr(`（${failedCount} 步失败）`, ` (${failedCount} failed)`) : ""}
              </span>
            )}
          </summary>
          <div className="msg-tools-list">
            {tools.map((t, idx) => {
              const icoName = t.status === "completed" ? "check" : t.status === "failed" ? "close" : "bolt";
              const stCls = t.status === "in_progress" ? "running" : t.status === "failed" ? "failed" : "";
              return (
                <div key={t.id || idx} className={`tool-row ${stCls}`}>
                  <span className="tool-row-ico"><Icon name={icoName} size={13} /></span>
                  <span className="tool-row-text">{shortStreamLabel(t.title || "tool", 120)}</span>
                </div>
              );
            })}
          </div>
        </details>
      ) : null}

      {streamingHtml ? (
        <div data-chat-body="assistant" className="md-body chat-stream-md" dangerouslySetInnerHTML={{ __html: streamingHtml }} />
      ) : (
        <div className="chat-stream-wait">
          {cleanStatus || tr(`${brand.name}正在思考…`, `${brand.name} is thinking…`)}
        </div>
      )}
    </div>
  );
});

export const AssistantChatTimeline = React.memo(function AssistantChatTimeline({
  messages,
  streamingMessage,
  running,
  statusDetail,
  emptyHint,
  undercover = false,
}) {
  const { tr } = useI18n();
  const brand = getBrandAssets(undercover);
  const { beforeStream, afterStream } = useMemo(() => {
    const list = messages || [];
    const streamTs = streamingMessage?.created_at ? Date.parse(streamingMessage.created_at) : NaN;
    const before = [];
    const after = [];
    if ((running || streamingMessage) && !Number.isNaN(streamTs)) {
      for (const m of list) {
        const mt = m?.created_at ? Date.parse(m.created_at) : NaN;
        if (!Number.isNaN(mt) && mt > streamTs) {
          after.push(m);
        } else {
          before.push(m);
        }
      }
    } else {
      before.push(...list);
    }
    return { beforeStream: before, afterStream: after };
  }, [messages, running, streamingMessage?.created_at]);

  const hasAny = (messages && messages.length > 0) || Boolean(streamingMessage) || running;
  if (!hasAny) {
    return (
      <div className="chat-bubble assistant">
        {emptyHint ||
          (undercover
            ? tr(
                "系统助理已就绪。可发送文本、音频或图片进行分析讨论，或直接查询与调度后台的 agy / Codex 会话。",
                "System assistant is ready. Send text, audio, or images to discuss, or query and manage background agy / Codex sessions."
              )
            : tr(
                `嗨，我是${brand.name}。平时可以随便找我聊天、发音频或图片给我；想查或管后台的 agy / Codex 会话时，直接开口吩咐就行。`,
                `Hi, I'm ${brand.name}. Chat with me anytime, send audio or images, or ask me to inspect and manage your background agy / Codex sessions.`
              ))}
      </div>
    );
  }

  return (
    <>
      {beforeStream.map((m, idx) => (
        <AssistantMessageBubble key={m.id || idx} msg={m} />
      ))}
      {(running || streamingMessage) && (
        <AssistantStreamingBubble
          streamingMessage={streamingMessage}
          running={running}
          statusDetail={statusDetail}
          brand={brand}
          undercover={undercover}
        />
      )}
      {afterStream.map((m, idx) => (
        <AssistantMessageBubble key={m.id || `after-${idx}`} msg={m} />
      ))}
    </>
  );
});

export const AssistantChatComposer = React.memo(function AssistantChatComposer({
  mobile = false,
  chatBusy = false,
  chatQueue = [],
  undercover = false,
  brandName = "",
  draftRef,
  onSendChat,
  onCancelChat,
  onRemoveChatQueue,
  onSteerChatQueue,
  onUploadChatFile,
  toast,
}) {
  const { tr } = useI18n();
  const [chatInput, setChatInput] = useState(() => draftRef?.current?.text || "");
  const [chatAtts, setChatAtts] = useState(() => draftRef?.current?.atts || []);
  const [chatUploading, setChatUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(null);
  const [steeringQueueId, setSteeringQueueId] = useState("");
  const uploadAbortRef = useRef(null);
  const chatFileInputRef = useRef(null);

  const updateChatInput = (val) => {
    setChatInput(val);
    if (draftRef?.current) draftRef.current.text = val;
  };

  const updateChatAtts = (updater) => {
    setChatAtts((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      if (draftRef?.current) draftRef.current.atts = next;
      return next;
    });
  };

  const handleAddChatFiles = async (fileList) => {
    const arr = Array.from(fileList || []);
    if (!arr.length || !onUploadChatFile) return;
    setChatUploading(true);
    try {
      let currentCount = chatAtts.length;
      for (const f of arr) {
        if (currentCount >= 4) {
          toast?.("单条最多附带 4 个文件", "warn");
          break;
        }
        const ctrl = new AbortController();
        uploadAbortRef.current = ctrl;
        const saved = await onUploadChatFile(f, {
          signal: ctrl.signal,
          onProgress: (p) => setUploadProgress(p),
        });
        setUploadProgress(null);
        uploadAbortRef.current = null;
        if (ctrl.signal.aborted) break;
        if (saved) {
          currentCount += 1;
          updateChatAtts((prev) => (prev.length >= 4 ? prev : [...prev, saved]));
        }
      }
    } finally {
      setUploadProgress(null);
      uploadAbortRef.current = null;
      setChatUploading(false);
    }
  };

  const renderUploadProgress = () => {
    if (!uploadProgress) return null;
    const pct = Math.max(0, Math.min(100, Number(uploadProgress.percent) || 0));
    return (
      <div className="upload-progress-bar-wrap">
        <div className="upload-progress-row">
          <span className="upload-progress-name" title={uploadProgress.name}>
            <Icon name="hourglass" size={12} /> {uploadProgress.name}
          </span>
          <span className="upload-progress-meta">
            {fmtSize(uploadProgress.loaded)} / {fmtSize(uploadProgress.total)} ({pct}%)
          </span>
          <button
            type="button"
            className="btn btn-xs btn-ghost"
            onClick={() => uploadAbortRef.current?.abort()}
          >
            {tr("取消", "Cancel")}
          </button>
        </div>
        <div className="upload-progress-track">
          <div className="upload-progress-fill" style={{ width: `${pct}%` }} />
        </div>
      </div>
    );
  };

  const inputRef = useRef(null);
  const side = useChatTools("assistant", brandName || tr("主助理", "Assistant"), inputRef, updateChatInput, chatInput);

  const submitCurrent = () => {
    if ((!chatInput.trim() && chatAtts.length === 0) || chatUploading) return;
    if (side.route(chatInput)) return;
    const txt = chatInput.trim();
    const atts = chatAtts;
    updateChatInput("");
    updateChatAtts([]);
    onSendChat?.(txt, atts);
  };

  if (mobile) {
    return (
      <form
        className="m-composer"
        style={{ paddingBottom: "calc(64px + env(safe-area-inset-bottom))" }}
        onSubmit={(e) => {
          e.preventDefault();
          submitCurrent();
        }}
      >
        {chatQueue.length > 0 && (
          <div
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 4,
              marginBottom: 6,
              padding: "6px 10px",
              borderRadius: 8,
              background: "var(--bg-soft, rgba(255,255,255,0.04))",
              border: "1px solid var(--border)",
              fontSize: 12,
            }}
          >
            <div className="muted-sm" style={{ fontWeight: 600 }}>
              <Icon name="hourglass" size={14} /> {tr(`排队待顺延（${chatQueue.length}）`, `Queued (${chatQueue.length})`)}
            </div>
            {chatQueue.map((q, idx) => (
              <div
                key={q.id}
                style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}
              >
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", flex: 1, minWidth: 0 }}>
                  {idx + 1}. {q.content || (q.attachments?.length ? `[${q.attachments.length} 附件]` : "")}
                </span>
                <div style={{ display: "flex", alignItems: "center", gap: 4, flexShrink: 0 }}>
                  {chatBusy && onSteerChatQueue && (
                    <button
                      type="button"
                      className="btn btn-xs btn-primary"
                      disabled={steeringQueueId === q.id}
                      title={tr("立即把这条排队消息插进当前轮次", "Interject into active turn")}
                      onClick={async () => {
                        if (steeringQueueId === q.id) return;
                        setSteeringQueueId(q.id);
                        try {
                          await onSteerChatQueue(q.id);
                        } finally {
                          setSteeringQueueId("");
                        }
                      }}
                    >
                      <Icon name="bolt" size={12} /> {steeringQueueId === q.id ? "…" : tr("插话", "Steer")}
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    onClick={() => onRemoveChatQueue?.(q.id)}
                  >
                    <Icon name="close" size={15} />
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
        {renderUploadProgress()}
        <AssistantAttachmentsPreview
          attachments={chatAtts}
          onRemove={(id) => updateChatAtts((prev) => prev.filter((a) => (a.id || a.url) !== id))}
        />
        <div className="m-composer-row">
          <input
            ref={chatFileInputRef}
            type="file"
            multiple
            style={{ display: "none" }}
            onChange={(e) => {
              handleAddChatFiles(e.target.files);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            className="m-icon-btn"
            disabled={chatUploading}
            onClick={() => chatFileInputRef.current?.click()}
            title="上传图片、音频或文档/表格"
            aria-label="上传图片、音频或文件"
          >
            {chatUploading ? <Icon name="hourglass" size={14} /> : <Icon name="paperclip" size={14} />}
          </button>
          {side.toggle}{side.tools}
          <textarea
            ref={inputRef}
            onSelect={side.remember}
            onInput={side.remember}
            className="m-input"
            rows={1}
            value={chatInput}
            onChange={(e) => updateChatInput(e.target.value)}
            placeholder={chatBusy ? tr("排队或 /side 旁聊", "Queue or /side") : tr("消息、文件或 /side", "Message, files or /side")}
          />
          {chatBusy && (
            <button type="button" className="btn btn-danger m-send-btn" onClick={onCancelChat} title="停止当前生成/等待">
              <Icon name="stop" size={15} />
            </button>
          )}
          {(!chatBusy || chatInput.trim() || chatAtts.length > 0) && (
            <button
              type="submit"
              className="btn btn-primary m-send-btn"
              disabled={chatUploading || (!chatInput.trim() && chatAtts.length === 0)}
              title={side.label || (chatBusy ? "加入排队，上一条完成后自动顺延执行" : "发送")}
            >
              {side.label || (chatBusy ? tr("排队", "Queue") : tr("发送", "Send"))}
            </button>
          )}
        </div>
      </form>
    );
  }

  return (
    <form
      className="chat-input-wrap"
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault();
        if (e.dataTransfer?.files?.length) handleAddChatFiles(e.dataTransfer.files);
      }}
      onSubmit={(e) => {
        e.preventDefault();
        submitCurrent();
      }}
    >
      {chatQueue.length > 0 && (
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: 4,
            marginBottom: 8,
            padding: "6px 10px",
            borderRadius: 8,
            background: "var(--bg-soft, rgba(255,255,255,0.04))",
            border: "1px solid var(--border)",
            fontSize: 12,
          }}
        >
          <div className="muted-sm" style={{ fontWeight: 600 }}>
            <Icon name="hourglass" size={14} /> {tr(`已排队待顺延执行（${chatQueue.length}）`, `Queued next (${chatQueue.length})`)}
          </div>
          {chatQueue.map((q, idx) => (
            <div
              key={q.id}
              style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}
            >
              <span
                style={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                  minWidth: 0,
                  flex: 1,
                }}
                title={q.content}
              >
                {idx + 1}. {q.content || (q.attachments?.length ? `[${q.attachments.length} 附件]` : "")}
              </span>
              <div style={{ display: "flex", alignItems: "center", gap: 4, flexShrink: 0 }}>
                {chatBusy && onSteerChatQueue && (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={steeringQueueId === q.id}
                    title={tr("立即把这条排队消息插进当前轮次", "Interject this queued message into the active turn")}
                    onClick={async () => {
                      if (steeringQueueId === q.id) return;
                      setSteeringQueueId(q.id);
                      try {
                        await onSteerChatQueue(q.id);
                      } finally {
                        setSteeringQueueId("");
                      }
                    }}
                  >
                    <Icon name="bolt" size={12} /> {steeringQueueId === q.id ? tr("插话中…", "Steering…") : tr("插话", "Steer")}
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => onRemoveChatQueue?.(q.id)}
                  title={tr("移出排队", "Remove from queue")}
                >
                  <Icon name="close" size={15} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
      {renderUploadProgress()}
      <AssistantAttachmentsPreview
        attachments={chatAtts}
        onRemove={(id) => updateChatAtts((prev) => prev.filter((a) => (a.id || a.url) !== id))}
      />
      <div className="chat-input-bar">
        <input
          ref={chatFileInputRef}
          type="file"
          multiple
          style={{ display: "none" }}
          onChange={(e) => {
            handleAddChatFiles(e.target.files);
            e.target.value = "";
          }}
        />
        <button
          type="button"
          className="btn btn-ghost chat-attach-btn"
          disabled={chatUploading}
          onClick={() => chatFileInputRef.current?.click()}
          title={undercover ? "上传图片、音频或文档/表格文件" : `发图片、音频或文档/表格给${brandName}`}
        >
          <Icon name={chatUploading ? "hourglass" : "paperclip"} size={14} />
        </button>
        {side.toggle}{side.tools}
        <textarea
          ref={inputRef}
          onSelect={side.remember}
          onInput={side.remember}
          rows={2}
          value={chatInput}
          onChange={(e) => updateChatInput(e.target.value)}
          onPaste={(e) => {
            const files = Array.from(e.clipboardData?.files || []);
            if (files.length > 0) {
              e.preventDefault();
              handleAddChatFiles(files);
            }
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
              e.preventDefault();
              submitCurrent();
            }
          }}
          placeholder={
            chatBusy
              ? tr("处理中，发送排队 · /side 旁聊", "Send to queue · /side for side chat")
              : undercover
              ? tr("输入指令或拖入文件…", "Type or drop files…")
              : tr("闲聊、发文件或直接吩咐 · /side 旁聊", "Chat, drop files or assign · /side for side chat")
          }
        />
        {chatBusy && (
          <button type="button" className="btn btn-danger" onClick={onCancelChat} title={tr("停止当前生成/等待", "Stop generating")}>
            <Icon name="stop" size={14} /> {tr("停止", "Stop")}
          </button>
        )}
        {(!chatBusy || chatInput.trim() || chatAtts.length > 0) && (
          <button
            type="submit"
            className="btn btn-primary"
            disabled={chatUploading || (!chatInput.trim() && chatAtts.length === 0)}
            title={side.label || (chatBusy ? tr("加入排队，上一条完成后自动顺延执行", "Queue to run right after current turn") : tr("发送", "Send"))}
          >
            {side.label || (chatBusy ? <><Icon name="hourglass" size={13} /> {tr("排队发", "Queue")}</> : tr("发送", "Send"))}
          </button>
        )}
      </div>
    </form>
  );
});
