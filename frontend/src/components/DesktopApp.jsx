import CodexOptions from './CodexOptions';
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Icon, IconText, fileTypeIconName } from "./Icons";
import { useComposerPluginHooks } from "../chatPluginHooks";
import {
  STATE_LABELS,
  appUrl,
  engineDisplayName,
  engineIconName,
  fileKindIcon,
  fmtDuration,
  fmtRelative,
  formatFileSize,
  formatSessionSize,
  getBrandAssets,
  getCodexEfforts,
  getEngineEfforts,
  getEngineModels,
  getEngineModes,
  getHandoffSuggestion,
  isAgentSource,
  isHibernatedItem,
  isImageFile,
  pickAlternativeEngine,
  readImageFileToPending,
  sortAttentionItems,
  sortRunningItems,
  sortStableItems,
} from "../api";
import { useI18n, tr as globalTr } from "../i18n";
import { renderInlineMd, renderMarkdown } from "../markdown";
import { PluginToolbarSlot } from "../plugins";
import { useBackdropClose } from "../hooks/useBackdropClose";
import { AskQuestionCard, extractPendingAskQuestions } from "./AskQuestionCard";
import { AssistantChatComposer, AssistantChatTimeline, WatchersStrip } from "./AssistantChatBody";
import { MessageList } from "./MessageList";
import { ActivityText } from "./ActivityText";
import { PredictionBar } from "./PredictionBar";
import { CodexGoalBar } from "./CodexGoalBar";
import { SessionMemoryPanel } from "./SessionMemoryPanel";

const CollabRoomView = React.lazy(() => import("./CollabRoomView"));
import { formatUsagePillText, formatUsagePillTitle } from "./UsageModal";

const EMPTY_MESSAGES = [];

function mascotSpeechFromCounts(counts, agentAttnCount, undercover = false) {
  const total = Number(counts?.total || 0);
  const attn = Number(agentAttnCount ?? counts?.needs_attention ?? 0);
  const run = Number(counts?.running || 0);
  const ideas = Number(counts?.ideas_pending || 0);
  if (undercover) {
    if (total === 0) return globalTr("工作区暂无对话，点击右上角「+ 新建」开始第一个任务。", "Workspace is empty. Click \"+ New\" at top right to start.");
    if (attn > 0) return globalTr(`待处理：${attn} 个对话等待回复，可点击「等你输入」筛选查看。`, `Pending: ${attn} session(s) waiting for your reply.`);
    if (run > 0) return globalTr(`后台有 ${run} 个任务执行中，完成后将自动通知。`, `${run} task(s) running in the background.`);
    if (ideas > 0) return globalTr(`各任务状态正常，草稿箱中有 ${ideas} 条待办记录。`, `All clear. ${ideas} draft note(s) saved.`);
    return globalTr("所有任务运行正常，点击此处可打开系统助理。", "All tasks look healthy. Click here to open Assistant.");
  }
  if (total === 0) return globalTr("这里还空着呢，点右上角「+ 新建」开始第一个对话吧～", "Nothing here yet — click \"+ New\" to start your first session!");
  if (attn > 0) return globalTr(`有 ${attn} 个对话等你回复，琥珀高亮卡片就是哦，点「等你输入」可一键筛选～`, `${attn} session(s) waiting for your reply — highlighted in amber!`);
  if (run > 0) return globalTr(`${run} 个任务正在后台跑着，我帮你盯着，跑完叫你。`, `${run} task(s) running in the background. I'll watch them for you.`);
  if (ideas > 0) return globalTr(`当前都挺稳，还有 ${ideas} 条未发想法存在草稿箱里。`, `Everything's smooth. You have ${ideas} unsent draft(s).`);
  return globalTr("当前所有对话都稳着呢，有新想法点我聊聊～", "All sessions look steady — click me anytime to chat!");
}

const WorkCard = React.memo(function WorkCard({ it, fallbackEngine = "", isCollab = false, onOpen, onPrefetch, onWake, onConvertManualToAgent, onOpenHandoff, handoffJob }) {
  const { tr } = useI18n();
  const hoverTimerRef = useRef(null);
  const ideas = it.memory?.ideas || [];
  const queuedIdeas = ideas.filter((i) => i.status === "ready");
  const draftIdeas = ideas.filter((i) => i.status === "draft");
  const hibernated = isHibernatedItem(it);
  const isAgentAttn = it.source_type !== "manual" && !hibernated && Boolean(it.needs_attention);
  const displayState = hibernated ? "hibernated" : it.state;
  const stateCls =
    displayState === "error" ? "is-error" : isAgentAttn ? "is-attention" : displayState === "running" ? "is-running" : "";
  const stateLabel = STATE_LABELS[displayState] || displayState;
  const waitStr = it.waiting_seconds > 0 && isAgentAttn ? ` · ${fmtDuration(it.waiting_seconds)}` : "";
  const snippet = it.last_agent_preview || it.last_user_preview || tr("（空白会话，点开直接开始对话）", "(Empty session — click to start chatting)");
  const handoffHint = getHandoffSuggestion(it);
  const sizeLabel = Number(it.session_size_bytes || 0) >= 10 * 1024 * 1024 ? formatSessionSize(it.session_size_bytes) : "";
  const mediaLabel = Number(it.media_size_bytes || 0) >= 10 * 1024 * 1024 ? formatSessionSize(it.media_size_bytes) : "";
  const jobRunning = handoffJob?.status === "running";

  useEffect(() => {
    return () => {
      if (hoverTimerRef.current) clearTimeout(hoverTimerRef.current);
    };
  }, []);

  return (
    <article
      className={`work-card ${stateCls}`}
      onMouseEnter={() => {
        if (!onPrefetch) return;
        if (hoverTimerRef.current) clearTimeout(hoverTimerRef.current);
        hoverTimerRef.current = setTimeout(() => {
          hoverTimerRef.current = null;
          onPrefetch(it.work_id);
        }, 100);
      }}
      onMouseLeave={() => {
        if (hoverTimerRef.current) {
          clearTimeout(hoverTimerRef.current);
          hoverTimerRef.current = null;
        }
      }}
      onPointerDown={() => onPrefetch?.(it.work_id)}
      onClick={() => onOpen(it.work_id)}
    >
      <div className="card-top">
        <h3 className="card-title">{it.title}</h3>
        <div className="card-top-right">
          {it.ssh_host ? (
            <span
              className="card-remote-corner"
              title={tr(`远程 SSH 会话 · ${it.ssh_label || it.ssh_host}`, `Remote SSH session · ${it.ssh_label || it.ssh_host}`)}
            >
              <Icon name="remote-host" size={13} />
            </span>
          ) : null}
          <span className={`state-badge state-${displayState}`}>
            {stateLabel}
            {waitStr}
          </span>
        </div>
      </div>
      <div className="card-meta-tags">
        {isAgentSource(it) ? (
          <span className={`tag-chip engine-${it.source_type}`}>
            <Icon name={it.source_type === "agy" ? "swarm" : engineIconName(it.source_type)} size={13} /> {engineDisplayName(it.source_type)}
          </span>
        ) : (
          <span className="tag-chip"><Icon name="file-text" size={13} /> {tr("手动", "Manual")}</span>
        )}
        {it.ssh_host ? (
          <span className="tag-chip tag-ssh" title={`SSH · ${it.ssh_label || it.ssh_host}`}>
            <Icon name="remote-host" size={12} /> {it.ssh_label || it.ssh_host}
          </span>
        ) : null}
        <span className="tag-chip">{it.project}</span>
        {isCollab ? <span className="tag-chip collab-chip"><Icon name="users" size={13} /> {tr("协作", "Collab")}</span> : null}
        {it.connected && !hibernated ? (
          <span className="tag-chip swarm">{tr("在线", "Live")}</span>
        ) : hibernated ? (
          <span className="tag-chip offline"><Icon name="sleep" size={13} /> {tr("已休眠", "Hibernated")}</span>
        ) : null}
        {it.cwd ? <span className="tag-chip mono">{it.cwd}</span> : null}
      </div>
      {it.memory?.recap_one_line ? <div className="card-memory"><Icon name="pin" size={14} /> {it.memory.recap_one_line}</div> : null}
      <div className="card-snippet">{snippet}</div>
      {queuedIdeas.length > 0 ? (
        <div className="card-idea-preview is-queue">
          <span>
            <strong><Icon name="hourglass" size={14} /> {tr(`排队待发（${queuedIdeas.length}）：`, `Queued (${queuedIdeas.length}): `)}</strong>
            {queuedIdeas[0].text.slice(0, 52)}
          </span>
        </div>
      ) : draftIdeas.length > 0 ? (
        <div className="card-idea-preview">
          <span>
            <strong><Icon name="bulb" size={14} /> {tr(`${draftIdeas.length} 条草稿：`, `${draftIdeas.length} draft(s): `)}</strong>
            {draftIdeas[0].text.slice(0, 56)}
          </span>
        </div>
      ) : null}
      {jobRunning ? (
        <div className="card-handoff-hint is-running" onClick={(e) => e.stopPropagation()}>
          <span><Icon name="hourglass" size={14} /> {handoffJob.phase_label || tr("正在执行标准交接…", "Running handoff…")}</span>
        </div>
      ) : it.source_type !== "manual" && (it.state === "error" || it.worker?.status === "error") ? (
        <div
          className="card-handoff-hint is-error"
          role="button"
          tabIndex={0}
          title={tr("原会话异常或额度耗尽，点击一键换其他引擎接力（自动本地历史兜底）", "Session hit an error or quota limit. Click to switch engine with local history fallback.")}
          onClick={(e) => {
            e.stopPropagation();
            onOpenHandoff?.(it, {
              targetEngine: fallbackEngine,
              directFallback: true,
            });
          }}
        >
          <span><Icon name="alert" size={14} /> {tr("会话报错 / 额度受限", "Error / Quota Limit")}</span>
          <span className="card-handoff-cta">{tr("换其他引擎接力 →", "Switch Engine →")}</span>
        </div>
      ) : handoffHint ? (
        <div
          className="card-handoff-hint"
          role="button"
          tabIndex={0}
          title={
            handoffHint.kind === "media"
              ? tr("该会话 .tempmediaStorage 媒体缓存已超标（PDF/图片/视频），agy 每步工具调用会反复打包上传活跃媒体且易撞 EOF 重传，建议交接开新彻底释放上传流量", "Session .tempmediaStorage media cache exceeds 30 MB — agy re-uploads active PDFs/images/videos on every tool turn. Click to Handoff to a clean session.")
              : handoffHint.kind === "size"
              ? tr("会话底层文件已超过 50 MB，/compact 无法缩小只增不减的本地文件，建议按标准流程交接开新并休眠旧会话", "Session storage exceeds 50 MB (/compact cannot shrink append-only .db files). Click to Handoff to a clean session.")
              : tr("对话轮次已很长，容易在多轮压缩后丢失早期细节，点击可按标准流程交接开新（不会自动触发）", "Long session — click to run a clean Handoff to a fresh continuation")
          }
          onClick={(e) => {
            e.stopPropagation();
            onOpenHandoff?.(it);
          }}
        >
          <span><Icon name="repeat" size={14} /> {handoffHint.reason}</span>
          <span className="card-handoff-cta">{tr("交接开新 →", "Handoff →")}</span>
        </div>
      ) : null}
      <div className="card-footer">
        <span>
          {fmtRelative(displayState === "running" && it.step_text_updated_at ? it.step_text_updated_at : it.updated_at)} · {tr(`${it.message_count} 条消息`, `${it.message_count} msgs`)}{sizeLabel ? ` · ${sizeLabel}` : ""}{mediaLabel ? ` · ${tr("媒体", "Media")} ${mediaLabel}` : ""}
        </span>
        <div className="card-quick-actions" onClick={(e) => e.stopPropagation()}>
          {it.source_type === "manual" && (
            <button
              type="button"
              className="btn btn-xs btn-primary"
              onClick={() => onConvertManualToAgent?.(it)}
              title={tr("将此手动卡就地转为 agy / Codex 会话", "Convert manual card in-place into a live agent session")}
            >
              <Icon name="rocket" size={14} /> {tr("转 Agent", "To Agent")}
            </button>
          )}
          {hibernated && (
            <button
              type="button"
              className="btn btn-xs btn-primary"
              onClick={() => onWake(it.work_id)}
              title={it.source_type === "manual" ? tr("恢复到活跃区", "Restore to active") : tr("唤醒并回到活跃区", "Wake to active")}
            >
              <Icon name="bolt" size={13} /> {it.source_type === "manual" ? tr("恢复", "Restore") : tr("唤醒", "Wake")}
            </button>
          )}
        </div>
      </div>
    </article>
  );
});

const DesktopSessionComposer = React.memo(function DesktopSessionComposer({
  selectedItem,
  snapshot,
  opencodeModels,
  predictionsState,
  handoffJobs,
  draftRef,
  focusTick = 0,
  onSendPrompt,
  onQueuePrompt,
  onAddIdea,
  onPopDraft,
  onPushDraftToQueue,
  onRecallQueued,
  onSteerQueuedIdea,
  onDeleteIdea,
  onPatchMemory,
  onHibernate,
  onOpenHandoff,
  onRefreshPrediction,
  onStyleFeedback,
  onUploadSessionFile,
  onBumpScrollBottom,
  rollbackPrefill,
  onConsumeRollbackPrefill,
  toast,
}) {
  const { tr } = useI18n();
  const initDraft = draftRef?.current?.workId === selectedItem.work_id ? draftRef.current : null;
  const [promptText, setPromptText] = useState(() => initDraft?.text || "");
  const [pendingImages, setPendingImages] = useState(() => initDraft?.images || []);
  const [pendingFiles, setPendingFiles] = useState(() => initDraft?.files || []);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(null);
  const [steeringIdeaId, setSteeringIdeaId] = useState("");
  const uploadAbortRef = useRef(null);
  const [sending, setSending] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const pickedPredRef = useRef(initDraft?.pickedPred || "");
  const promptInputRef = useRef(null);
  const fileInputRef = useRef(null);

  const syncDraft = (patch) => {
    if (!draftRef) return;
    const prev = draftRef.current && draftRef.current.workId === selectedItem.work_id
      ? draftRef.current
      : { workId: selectedItem.work_id, text: "", images: [], files: [], pickedPred: "", lastFocusTick: draftRef.current?.lastFocusTick || 0 };
    draftRef.current = { ...prev, workId: selectedItem.work_id, ...patch };
  };

  const lastPrefillTickRef = useRef(0);
  useEffect(() => {
    if (!rollbackPrefill || rollbackPrefill.workId !== selectedItem.work_id) return;
    if (!rollbackPrefill.tick || rollbackPrefill.tick === lastPrefillTickRef.current) return;
    lastPrefillTickRef.current = rollbackPrefill.tick;
    if (rollbackPrefill.text) {
      setPromptText(rollbackPrefill.text);
      syncDraft({ text: rollbackPrefill.text });
      setTimeout(() => promptInputRef.current?.focus?.(), 60);
    }
    onConsumeRollbackPrefill?.();
  }, [rollbackPrefill, selectedItem.work_id, onConsumeRollbackPrefill]);

  const updatePromptText = (updater) => {
    setPromptText((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      syncDraft({ text: next });
      return next;
    });
  };

  const updatePendingImages = (updater) => {
    setPendingImages((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      syncDraft({ images: next });
      return next;
    });
  };

  const updatePendingFiles = (updater) => {
    setPendingFiles((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      syncDraft({ files: next });
      return next;
    });
  };

  useEffect(() => {
    if (!focusTick) return;
    if (draftRef?.current && draftRef.current.lastFocusTick === focusTick) return;
    if (draftRef?.current) draftRef.current.lastFocusTick = focusTick;
    const t = setTimeout(() => promptInputRef.current?.focus(), 60);
    return () => clearTimeout(t);
  }, [focusTick, draftRef]);

  const handleAttachFiles = async (fileList) => {
    const arr = Array.from(fileList || []);
    if (!arr.length) return;
    let imgCount = pendingImages.length;
    let fileCount = pendingFiles.length;
    const nonImages = [];

    for (const f of arr) {
      if (isImageFile(f)) {
        if (imgCount >= 4) {
          toast("单条消息最多附带 4 张图片", "warn");
          continue;
        }
        const res = await readImageFileToPending(f);
        if (res?.error) toast(res.error, "warn");
        else if (res) {
          imgCount += 1;
          updatePendingImages((prev) => [...prev.slice(0, 3), res]);
        }
      } else {
        nonImages.push(f);
      }
    }

    if (nonImages.length > 0 && onUploadSessionFile) {
      setUploadingFiles(true);
      try {
        for (const f of nonImages) {
          if (fileCount >= 6) {
            toast("单条消息最多附带 6 个文件", "warn");
            break;
          }
          const ctrl = new AbortController();
          uploadAbortRef.current = ctrl;
          const saved = await onUploadSessionFile(f, {
            signal: ctrl.signal,
            onProgress: (p) => setUploadProgress(p),
          });
          setUploadProgress(null);
          uploadAbortRef.current = null;
          if (ctrl.signal.aborted) break;
          if (saved) {
            fileCount += 1;
            updatePendingFiles((prev) => (prev.length >= 6 ? prev : [...prev, saved]));
          }
        }
      } finally {
        setUploadProgress(null);
        uploadAbortRef.current = null;
        setUploadingFiles(false);
      }
    }
  };

  const handlePaste = async (e) => {
    const dtItems = e.clipboardData?.items;
    if (!dtItems) return;
    const files = [];
    for (const it of dtItems) {
      if (it.kind === "file") {
        const f = it.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length > 0) {
      e.preventDefault();
      await handleAttachFiles(files);
      const imgNum = files.filter((f) => isImageFile(f)).length;
      const docNum = files.length - imgNum;
 if (imgNum > 0 && docNum > 0) toast(`已粘贴 ${imgNum} 张图片与 ${docNum} 个文件`);
 else if (imgNum > 0) toast(`已粘贴 ${imgNum} 张图片`);
 else toast(`已附带 ${docNum} 个文件`);
    }
  };

  const { rememberCaret, dispatchComposerSubmit } = useComposerPluginHooks(
    `work:${selectedItem.work_id}`,
    promptInputRef,
    promptText,
    updatePromptText
  );

  const handleSend = async (overrideText = null, forcedOutcome = null) => {
    if (!selectedItem || sending || uploadingFiles) return;
    const finalPrompt = (overrideText !== null ? overrideText : promptText).trim();
    if (dispatchComposerSubmit(finalPrompt, { clear: () => updatePromptText(""), isOverride: overrideText !== null })) {
      return;
    }
    if (!finalPrompt && pendingImages.length === 0 && pendingFiles.length === 0) return;
    const isRun = selectedItem.worker?.status === "running" || selectedItem.state === "running";
    const curPred = predictionsState?.predictions?.[selectedItem.work_id];
    const hasReadyPred = curPred?.status === "ready" && (curPred?.suggestions || []).length > 0;

    setSending(true);
    try {
      if (isRun && overrideText === null) {
        const ok = await onQueuePrompt(selectedItem.work_id, finalPrompt, pendingImages, pendingFiles);
        if (ok !== false) {
          updatePromptText("");
          updatePendingImages([]);
          updatePendingFiles([]);
        }
      } else {
        // Record implicit or explicit style-prediction feedback without blocking send
        if (forcedOutcome) {
          onStyleFeedback?.(selectedItem.work_id, {
            outcome: forcedOutcome,
            chosen_text: finalPrompt,
            actual_user_text: finalPrompt,
            title: selectedItem.title,
            project: selectedItem.project,
          });
        } else if (pickedPredRef.current) {
          const same = finalPrompt === pickedPredRef.current.trim();
          onStyleFeedback?.(selectedItem.work_id, {
            outcome: same ? "accepted_direct" : "accepted_edited",
            chosen_text: pickedPredRef.current,
            actual_user_text: finalPrompt,
            title: selectedItem.title,
            project: selectedItem.project,
          });
        } else if (hasReadyPred && finalPrompt) {
          onStyleFeedback?.(selectedItem.work_id, {
            outcome: "ignored_overridden",
            actual_user_text: finalPrompt,
            title: selectedItem.title,
            project: selectedItem.project,
          });
        }
        pickedPredRef.current = "";
        syncDraft({ pickedPred: "" });

        const sendPayload = {
          prompt: finalPrompt,
          images: pendingImages.map((i) => ({ mime_type: i.mime_type, data: i.base64 || "", url: i.url || "", name: i.name })),
          files: pendingFiles.map((f) => ({
            id: f.id || "",
            kind: "file",
            name: f.name || "",
            url: f.url || "",
            mime_type: f.mime_type || "",
            size: Number(f.size || 0),
          })),
          model: selectedItem.model || null,
          mode: selectedItem.mode || "auto",
          reasoning_effort: selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? null,
          idea_id: null,
          auto_approve: Boolean(selectedItem.memory?.auto_approve ?? true),
        };
        const prevPrompt = promptText;
        const prevImages = pendingImages;
        const prevFiles = pendingFiles;
        if (overrideText === null) {
          updatePromptText("");
          updatePendingImages([]);
          updatePendingFiles([]);
        }
        onBumpScrollBottom?.();
        try {
          await onSendPrompt(selectedItem.work_id, sendPayload);
        } catch (err) {
          if (overrideText === null) {
            updatePromptText((cur) => (cur ? cur : prevPrompt));
            updatePendingImages((cur) => (cur.length ? cur : prevImages));
            updatePendingFiles((cur) => (cur.length ? cur : prevFiles));
          }
        }
      }
    } finally {
      setSending(false);
    }
  };

  const handlePopDraftClick = async (idea) => {
    const popped = await onPopDraft(selectedItem.work_id, idea, promptText, pendingImages, pendingFiles);
    if (typeof popped === "string") {
      updatePromptText(popped);
    } else if (popped) {
      updatePromptText(popped.text || "");
      updatePendingImages(popped.images || []);
      updatePendingFiles(popped.files || []);
    }
    setTimeout(() => promptInputRef.current?.focus(), 40);
  };

  const eng = selectedItem.source_type || "agy";
  const drawerModels = getEngineModels(snapshot, eng, selectedItem.worker, opencodeModels);
  const drawerModes = getEngineModes(snapshot, eng);
  const allIdeas = selectedItem.memory?.ideas || [];
  const queuedIdeas = allIdeas.filter((i) => i.status === "ready");
  const draftIdeas = allIdeas.filter((i) => i.status === "draft");
  const w = selectedItem.worker;
  const isSelectedRunning = w?.status === "running" || selectedItem.state === "running";

  return (
    <div
      className={`reply-composer ${dragOver ? "drag-over" : ""}`}
      onDragOver={(e) => {
        e.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={async (e) => {
        e.preventDefault();
        setDragOver(false);
        if (e.dataTransfer?.files?.length) await handleAttachFiles(e.dataTransfer.files);
      }}
    >
      {(selectedItem.state === "error" ||
        (w && (w.status === "running" || w.status === "waiting_permission" || w.status === "error"))) && (() => {
        const isErr = selectedItem.state === "error" || w?.status === "error";
        const status = w?.status_detail || "";
        const toolStatus = status.match(/^(调用工具|执行工具)[:：]\s*([\s\S]+)/);
        if (!isErr && w?.status === "running" && toolStatus) {
          const [, label, preview] = toolStatus;
          const legacy = eng === "codex" && !("status_tool_id" in w);
          const tools = legacy ? w.streaming_message?.tools || [] : [];
          const match = [...tools].reverse().find((t) => t.title?.startsWith(preview));
          return (
            <ActivityText
              key={w.status_tool_id || status}
              className="composer-live-status"
              label={label}
              text={match?.title || preview}
              workId={selectedItem.work_id}
              toolId={w.status_tool_id}
              partial={legacy && preview.length >= 60}
            />
          );
        }

        return (
          <div className={`composer-live-status ${isErr ? "error has-action" : ""}`}>
            <span className="composer-live-status-text">
              <Icon name={isErr ? "close" : w?.status === "waiting_permission" ? "key" : "bolt"} size={13} />{" "}
              {w?.status_detail || w?.last_error || (isErr ? "当前会话异常或额度受限" : w?.status)}
            </span>
            {isErr && (
              <button
                type="button"
                className="btn btn-xs btn-primary"
                disabled={handoffJobs?.[selectedItem.work_id]?.status === "running"}
                onClick={() =>
                  onOpenHandoff?.(selectedItem, {
                    targetEngine: pickAlternativeEngine(selectedItem.source_type, snapshot),
                    directFallback: true,
                  })
                }
              >
                <Icon name="branch" size={14} /> 换其他引擎接力
              </button>
            )}
          </div>
        );
      })()}

      {!isSelectedRunning && (
        <PredictionBar
          key={selectedItem.work_id}
          prediction={predictionsState?.predictions?.[selectedItem.work_id]}
          predicting={(predictionsState?.predicting_ids || []).includes(selectedItem.work_id)}
          onFill={(txt) => {
            pickedPredRef.current = txt;
            syncDraft({ pickedPred: txt });
            updatePromptText(txt);
            promptInputRef.current?.focus();
          }}
          onSendDirect={(txt) => handleSend(txt, "accepted_direct")}
          onParkSession={async () => {
            await onHibernate(selectedItem.work_id);
            onStyleFeedback?.(selectedItem.work_id, {
              outcome: "accepted_direct",
              chosen_text: "[休眠放一放]",
              actual_user_text: "[休眠放一放]",
              title: selectedItem.title,
              project: selectedItem.project,
            });
          }}
          onDismiss={() =>
            onStyleFeedback?.(selectedItem.work_id, {
              outcome: "dismissed",
              title: selectedItem.title,
              project: selectedItem.project,
            })
          }
          onRefresh={() => onRefreshPrediction?.(selectedItem.work_id)}
        />
      )}

      {queuedIdeas.length > 0 && (
        <div className="queue-strip">
          <div className="queue-strip-head">
            <span><Icon name="hourglass" size={13} /> {isSelectedRunning ? "本轮跑完自动发" : "待发队列（空闲中，不会自动发）"}</span>
          </div>
          {queuedIdeas.map((q, idx) => (
            <div key={q.id} className="queue-strip-row">
              <span className="queue-idx">#{idx + 1}</span>
              {(q.images || []).length > 0 && (
                <span className="queue-imgs">
                  {q.images.slice(0, 3).map((im, ii) => (
                    <img key={ii} src={appUrl(im.url)} alt={im.name || "图"} className="queue-thumb" />
                  ))}
                  {q.images.length > 3 && <span className="queue-img-more">+{q.images.length - 3}</span>}
                </span>
              )}
              {(q.files || []).length > 0 && (
                <span className="queue-files-badge" title={q.files.map((f) => f.name).join(", ")}>
                  <Icon name="paperclip" size={12} />×{q.files.length}
                </span>
              )}
              <span
                className="queue-text"
                title={
                  q.text ||
                  ((q.files || []).length > 0
                    ? `[文件×${q.files.length}]`
                    : `[图片×${(q.images || []).length}]`)
                }
              >
                {q.text ||
                  ((q.files || []).length > 0
                    ? `[文件×${q.files.length}] ${q.files[0]?.name || ""}`
                    : `[图片×${(q.images || []).length}]`)}
              </span>
              <div className="queue-row-btns">
                {isSelectedRunning && selectedItem.worker?.status !== "waiting_permission" && onSteerQueuedIdea && (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={steeringIdeaId === q.id}
                    title={tr("立即把这条排队消息插进正在执行的这一轮", "Interject this queued message into the active turn")}
                    onClick={async () => {
                      if (steeringIdeaId === q.id) return;
                      setSteeringIdeaId(q.id);
                      try {
                        onBumpScrollBottom?.();
                        await onSteerQueuedIdea(selectedItem.work_id, q.id);
                      } finally {
                        setSteeringIdeaId("");
                      }
                    }}
                  >
                    <Icon name="bolt" size={12} /> {steeringIdeaId === q.id ? tr("插话中…", "Steering…") : tr("插话", "Steer")}
                  </button>
                )}
                {!isSelectedRunning && (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    onClick={async () => {
                      onBumpScrollBottom?.();
                      await onSendPrompt(selectedItem.work_id, {
                        prompt: q.text || "",
                        images: (q.images || []).map((im) => ({
                          mime_type: im.mime_type || "image/png",
                          url: im.url || "",
                          data: "",
                          name: im.name || "",
                        })),
                        files: (q.files || []).map((f) => ({
                          id: f.id || "",
                          kind: "file",
                          name: f.name || "",
                          url: f.url || "",
                          mime_type: f.mime_type || "",
                          size: Number(f.size || 0),
                        })),
                        model: selectedItem.model || null,
                        mode: selectedItem.mode || "auto",
                        reasoning_effort:
                          selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? null,
                        idea_id: q.id,
                        auto_approve: Boolean(selectedItem.memory?.auto_approve ?? true),
                      });
                    }}
                  >
                    ▶ 立刻发
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => onRecallQueued(selectedItem.work_id, q.id)}
                >
                  撤回
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => onDeleteIdea(selectedItem.work_id, q.id)}
                  title="删除"
                >
                  ×
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {draftIdeas.length > 0 && (
        <div className="composer-ideas-bar">
          {draftIdeas.map((idea) => (
            <div key={idea.id} className="draft-chip">
              <button
                type="button"
                className="draft-chip-main"
                title="点一下取出到输入框（同时从此处移除）"
                onClick={() => handlePopDraftClick(idea)}
              >
                <Icon name="bulb" size={14} /> {(idea.images || []).length > 0 ? <><Icon name="image" size={12} />×{idea.images.length} </> : null}
                {(idea.files || []).length > 0 ? <><Icon name="paperclip" size={12} />×{idea.files.length} </> : null}
                {idea.text
                  ? idea.text.slice(0, 34)
                  : (idea.files || []).length > 0
                  ? idea.files[0]?.name || "文件草稿"
                  : "图片草稿"}
              </button>
              {isSelectedRunning && (
                <button
                  type="button"
                  className="draft-chip-act"
                  title="排入队列，本轮跑完自动发"
                  onClick={() => onPushDraftToQueue(selectedItem.work_id, idea.id)}
                >
                  <Icon name="hourglass" size={15} />
                </button>
              )}
              <button
                type="button"
                className="draft-chip-act del"
                title="删除草稿"
                onClick={() => onDeleteIdea(selectedItem.work_id, idea.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      {pendingImages.length > 0 && (
        <div className="composer-images-bar">
          {pendingImages.map((img) => (
            <div key={img.id} className="img-thumb-wrap">
              <img src={img.dataUrl} alt={img.name} />
              <button
                type="button"
                className="img-thumb-rm"
                onClick={() => updatePendingImages((prev) => prev.filter((x) => x.id !== img.id))}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      {(pendingFiles.length > 0 || uploadingFiles) && (
        <div className="composer-files-bar">
          {pendingFiles.map((f) => (
            <div key={f.id || f.url} className="file-chip" title={f.name}>
              <span className="file-chip-ico"><Icon name={fileTypeIconName(f.name, f.mime_type)} size={14} /></span>
              <span className="file-chip-name">{f.name}</span>
              {f.size ? <span className="file-chip-size">{formatFileSize(f.size)}</span> : null}
              <button
                type="button"
                className="file-chip-rm"
                onClick={() => updatePendingFiles((prev) => prev.filter((x) => (x.id || x.url) !== (f.id || f.url)))}
                aria-label={tr("移除文件", "Remove file")}
              >
                ×
              </button>
            </div>
          ))}
          {uploadingFiles && !uploadProgress && (
            <span className="file-chip is-uploading"><Icon name="hourglass" size={13} /> {tr("正在上传文件…", "Uploading…")}</span>
          )}
        </div>
      )}

      {uploadProgress && (
        <div className="upload-progress-bar-wrap">
          <div className="upload-progress-row">
            <span className="upload-progress-name" title={uploadProgress.name}>
              <Icon name="hourglass" size={12} /> {uploadProgress.name}
            </span>
            <span className="upload-progress-meta">
              {formatFileSize(uploadProgress.loaded)} / {formatFileSize(uploadProgress.total)} ({uploadProgress.percent}%)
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
            <div className="upload-progress-fill" style={{ width: `${Math.max(0, Math.min(100, Number(uploadProgress.percent) || 0))}%` }} />
          </div>
        </div>
      )}

      <textarea
        ref={promptInputRef}
        onSelect={rememberCaret}
        onInput={rememberCaret}
        rows={3}
        value={promptText}
        onChange={(e) => updatePromptText(e.target.value)}
        onPaste={handlePaste}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
            e.preventDefault();
            handleSend();
          }
        }}
        placeholder={
          isSelectedRunning
            ? tr("运行中，回车自动排队发…", "Running… Enter to queue")
            : tr("输入消息或拖入文件… (Enter 发送)", "Type a message or drop files… (Enter)")
        }
      />

      <div className="composer-foot">
        <div className="composer-opts">
          <select
            value={selectedItem.model || ""}
            onChange={(e) => onPatchMemory(selectedItem.work_id, { model: e.target.value })}
          >
            <option value="">{tr(`默认（跟随 ${engineDisplayName(eng, snapshot)} 设置）`, `Default (${engineDisplayName(eng, snapshot)})`)}</option>
            {selectedItem.model && !drawerModels.some((m) => m.id === selectedItem.model) && (
              <option value={selectedItem.model}>{selectedItem.model}</option>
            )}
            {drawerModels.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </select>
          <select
            value={selectedItem.mode || "auto"}
            onChange={(e) => onPatchMemory(selectedItem.work_id, { mode: e.target.value })}
          >
            {drawerModes.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
              </option>
            ))}
          </select>
          {(() => {
            const efforts = getEngineEfforts(snapshot, eng, selectedItem.model || "", selectedItem.worker);
            const curEff = selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? "";
            if (!efforts.length && !curEff) return null;
            if (selectedItem.worker?.connected && !efforts.length && (selectedItem.worker?.available_models?.length || 0) > 0) return null;
            return (
              <select
                value={curEff}
                onChange={(e) => onPatchMemory(selectedItem.work_id, { reasoning_effort: e.target.value })}
                title={tr("思考强度 (Thought Level / Effort)", "Thinking Level / Reasoning Effort")}
              >
                <option value="">{tr("思考：默认", "Effort: Default")}</option>
                {curEff && !efforts.some((ef) => ef.id === curEff) && (
                  <option value={curEff}>{tr(`思考：${curEff}`, `Effort: ${curEff}`)}</option>
                )}
                {efforts.map((ef) => (
                  <option key={ef.id} value={ef.id}>
                    {tr(`思考：${ef.name}`, `Effort: ${ef.name}`)}
                  </option>
                ))}
              </select>
            );
          })()}
          {eng === 'codex' && (
            <CodexOptions
              models={drawerModels}
              model={selectedItem.model}
              settings={selectedItem.memory}
              patch={(change) => onPatchMemory(selectedItem.work_id, change)}
            />
          )}
          <label className="inline-check">
            <input
              type="checkbox"
              checked={Boolean(selectedItem.memory?.auto_approve ?? true)}
              onChange={(e) => onPatchMemory(selectedItem.work_id, { auto_approve: e.target.checked })}
            />
            <span>{tr("自动放行权限", "Auto-approve")}</span>
          </label>
        </div>
        <div className="composer-btns">
          <input
            ref={fileInputRef}
            type="file"
            multiple
            className="hidden"
            onChange={(e) => {
              handleAttachFiles(e.target.files);
              e.target.value = "";
            }}
          />
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            disabled={uploadingFiles}
            onClick={() => fileInputRef.current?.click()}
            title={tr("上传图片或通用文件（表格 / PDF / Word / 代码 / 压缩包）", "Attach images or files (Excel / PDF / Word / code / zip)")}
          >
            <Icon name={uploadingFiles ? "hourglass" : "paperclip"} size={14} /> {tr("附件", "Attach")}
          </button>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            disabled={uploadingFiles || (!promptText.trim() && pendingImages.length === 0 && pendingFiles.length === 0)}
            onClick={async () => {
              if (!promptText.trim() && pendingImages.length === 0 && pendingFiles.length === 0) return;
              const ok = await onAddIdea(selectedItem.work_id, promptText.trim(), pendingImages, pendingFiles);
              if (ok !== false) {
                updatePromptText("");
                updatePendingImages([]);
                updatePendingFiles([]);
              }
            }}
          >
            <Icon name="bulb" size={14} /> {tr("存草稿", "Draft")}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={sending || uploadingFiles || (!promptText.trim() && pendingImages.length === 0 && pendingFiles.length === 0)}
            onClick={() => handleSend()}
          >
            {sending ? tr("发送中…", "Sending…") : isSelectedRunning ? <><Icon name="hourglass" size={14} /> {tr("排队发", "Queue")}</> : <><Icon name="send" size={14} /> {tr("发送", "Send")}</>}
          </button>
        </div>
      </div>
    </div>
  );
});

export function DesktopApp({
  snapshot,
  connected,
  remoteMode,
  appVersion,
  syncText,
  soundEnabled,
  theme,
  undercover,
  onToggleUndercover,
  agenticModel,
  onToggleSound,
  onTestSound,
  browserNotifPerm,
  browserNotifEnabled,
  onRequestBrowserNotif,
  onToggleTheme,
  onChangeAgenticModel,
  onReloadUi,
  reloadingUi,
  onLogout,
  onOpenNewModal,
  onNewInSameCwd,
  onOpenManualModal,
  onConvertManualToAgent,
  onOpenSettings,
  updateAvailable = false,
  onOpenStyleMirror,
  onOpenA2A,
  a2aConfigured = false,
  a2aUnreadCount,
  onOpenPersona,
  onOpenAssistantGuest,
  usageData,
  onOpenUsage,
  drainState,
  onArmDrain,
  onCancelDrain,
  watchers,
  onCancelWatcher,
  routinesState,
  onOpenRoutines,
  brandConfig,
  assistantEngineCfg,
  onChangeAssistantEngine,
  opencodeModels = [],
  opencodeModelsLoading = false,
  onRefreshOpenCodeModels,
  pluginToolbarItems = [],
  predictionsState,
  onRefreshPrediction,
  onStyleFeedback,
  selectedWorkId,
  sessionDetail,
  loadingOlderMessages,
  onLoadOlderMessages,
  onSelectWork,
  onPrefetchWork,
  onCloseWork,
  onSendPrompt,
  onWake,
  onCancel,
  onHibernate,
  forkingWorkId,
  onForkManaged,
  handoffJobs,
  onOpenHandoff,
  collabMap,
  joinedCollabRooms = [],
  chatgroupRooms = [],
  activeExternalCollab = null,
  onCloseExternalCollab,
  onOpenCollab,
  onOpenJoinedCollab,
  onOpenChatgroupRoom,
  onRemoveJoinedCollab,
  onRemoveManaged,
  onDeletePermanent,
  onResolvePermission,
  onPatchMemory,
  onAddIdea,
  onPopDraft,
  onQueuePrompt,
  onPushDraftToQueue,
  onRecallQueued,
  onSteerQueuedIdea,
  onDeleteIdea,
  onRequestRollback,
  rollbackPrefill,
  onConsumeRollbackPrefill,
  chatOpen,
  chatMessages,
  chatBusy,
  chatQueue = [],
  chatUsage = { used: 0, size: 0, slimPending: false },
  chatStreaming,
  chatStatusDetail,
  chatPendingQuestion,
  onOpenChat,
  onCloseChat,
  onOpenVoiceCall,
  onSendChat,
  onAnswerChatQuestion,
  onRemoveChatQueue,
  onSteerChatQueue,
  onCancelChat,
  onUploadChatFile,
  onUploadSessionFile,
  onRunBriefing,
  onSlimChat,
  onClearChat,
  onCopyText,
  onLocalLink,
  onPreviewMedia,
  toast,
}) {
  const { lang, toggleLang, tr } = useI18n();
  const [activeTab, setActiveTab] = useState("attention");
  const [search, setSearch] = useState("");
  const [showManual, setShowManual] = useState(() => {
    try {
      return localStorage.getItem("zl_show_manual") === "1";
    } catch {
      return false;
    }
  });
  const [mascotCollapsed, setMascotCollapsed] = useState(() => {
    try {
      return localStorage.getItem("zl_mascot_collapsed") === "1";
    } catch {
      return false;
    }
  });

  // Session Drawer local UI state (typing state isolated inside DesktopSessionComposer)
  const [drawerTab, setDrawerTab] = useState("session");
  const [crtEditingTitle, setCrtEditingTitle] = useState(false);
  const [recapOpen, setRecapOpen] = useState(false);
  const [recapDismissedId, setRecapDismissedId] = useState("");
  const [goalEditorOpen, setGoalEditorOpen] = useState(false);
  const [confirmDel, setConfirmDel] = useState(false);
  const [drawerMenuOpen, setDrawerMenuOpen] = useState(false);
  const drawerMenuRef = useRef(null);
  const [sessionScrollTick, setSessionScrollTick] = useState(0);
  const [composerFocusTick, setComposerFocusTick] = useState(0);
  const sessionDraftRef = useRef({ workId: null, text: "", images: [], files: [], pickedPred: "", lastFocusTick: 0 });
  const handleBumpScrollBottom = useCallback(() => setSessionScrollTick((n) => n + 1), []);
  const drawerBackdrop = useBackdropClose(() => {
    onCloseWork?.();
    onCloseChat?.();
    onCloseExternalCollab?.();
  });

  // Assistant chat scroll & draft persistence (typing state isolated inside AssistantChatComposer)
  const chatDraftRef = useRef({ text: "", atts: [] });
  const chatStickBottomRef = useRef(true);
  const lastChatTailIdRef = useRef("");
  const [moreMenuOpen, setMoreMenuOpen] = useState(false);
  const moreMenuRef = useRef(null);
  const chatScrollRef = useRef(null);

  useEffect(() => {
    if (!moreMenuOpen) return;
    const onDocClick = (e) => {
      if (moreMenuRef.current && !moreMenuRef.current.contains(e.target)) {
        setMoreMenuOpen(false);
      }
    };
    const onEsc = (e) => {
      if (e.key === "Escape") setMoreMenuOpen(false);
    };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onEsc);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onEsc);
    };
  }, [moreMenuOpen]);

  useEffect(() => {
    if (!drawerMenuOpen) return;
    const onDocClick = (e) => {
      if (drawerMenuRef.current && !drawerMenuRef.current.contains(e.target)) {
        setDrawerMenuOpen(false);
        setConfirmDel(false);
      }
    };
    const onEsc = (e) => {
      if (e.key === "Escape") {
        setDrawerMenuOpen(false);
        setConfirmDel(false);
      }
    };
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onEsc);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onEsc);
    };
  }, [drawerMenuOpen]);

  const items = snapshot?.items || [];
  const counts = snapshot?.counts || {};
  const brand = getBrandAssets(undercover, brandConfig);
  const selectedItem = useMemo(() => items.find((i) => i.work_id === selectedWorkId) || null, [items, selectedWorkId]);

  useEffect(() => {
    setDrawerTab("session");
    setCrtEditingTitle(false);
    setRecapOpen(false);
    setGoalEditorOpen(false);
    setConfirmDel(false);
    setDrawerMenuOpen(false);
    sessionDraftRef.current = {
      workId: selectedWorkId,
      text: "",
      images: [],
      files: [],
      pickedPred: "",
      lastFocusTick: sessionDraftRef.current?.lastFocusTick || 0,
    };
    if (selectedWorkId) {
      setComposerFocusTick((n) => n + 1);
    }
  }, [selectedWorkId]);

  const scrollChatToBottom = useCallback((force = false) => {
    if (force) chatStickBottomRef.current = true;
    const snap = () => {
      const el = chatScrollRef.current;
      if (el && (force || chatStickBottomRef.current)) {
        el.scrollTop = el.scrollHeight;
      }
    };
    requestAnimationFrame(() => {
      snap();
      requestAnimationFrame(snap);
    });
    if (force) {
      setTimeout(snap, 180);
    }
  }, []);

  const submitChatMessage = useCallback(
    (txt, atts = []) => {
      scrollChatToBottom(true);
      onSendChat(txt, atts);
    },
    [scrollChatToBottom, onSendChat]
  );

  useEffect(() => {
    if (chatOpen) {
      chatStickBottomRef.current = true;
    }
  }, [chatOpen]);

  const pendingChatAsk = useMemo(() => {
    if (chatBusy) return null;
    if (chatPendingQuestion !== undefined) {
      return chatPendingQuestion?.questions?.length > 0
        ? { messageId: chatPendingQuestion.message_id || "ask", questions: chatPendingQuestion.questions }
        : null;
    }
    return extractPendingAskQuestions(chatMessages, chatBusy);
  }, [chatBusy, chatPendingQuestion, chatMessages]);

  useEffect(() => {
    const list = Array.isArray(chatMessages) ? chatMessages : [];
    const last = list[list.length - 1];
    const lastId = String(last?.id || "");
    const prevId = lastChatTailIdRef.current;
    lastChatTailIdRef.current = lastId;
    const isNewUserMsg = Boolean(lastId && lastId !== prevId && last?.role === "user");
    if (!chatOpen) return;
    if (isNewUserMsg) {
      scrollChatToBottom(true);
      return;
    }
    if (!chatStickBottomRef.current) return;
    scrollChatToBottom(false);
  }, [
    chatMessages,
    chatStreaming?.content,
    chatStreaming?.thinking,
    chatStreaming?.tools?.length,
    chatBusy,
    chatStatusDetail,
    pendingChatAsk?.messageId,
    chatQueue.length,
    chatOpen,
    scrollChatToBottom,
  ]);

  const toggleMascot = (val) => {
    setMascotCollapsed(val);
    try {
      localStorage.setItem("zl_mascot_collapsed", val ? "1" : "0");
    } catch (_) {}
  };

  const toggleShowManual = () => {
    setShowManual((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("zl_show_manual", next ? "1" : "0");
      } catch (_) {}
      return next;
    });
  };

  const manualCount = useMemo(
    () => items.filter((i) => i.source_type === "manual" && !isHibernatedItem(i)).length,
    [items]
  );

  const visiblePool = useMemo(
    () => (showManual ? items : items.filter((i) => i.source_type !== "manual")),
    [items, showManual]
  );

  const activeItemsCount = useMemo(
    () => visiblePool.filter((i) => !isHibernatedItem(i)).length,
    [visiblePool]
  );

  const hibernatedItemsCount = useMemo(
    () => visiblePool.filter((i) => isHibernatedItem(i)).length,
    [visiblePool]
  );

  const attnItems = useMemo(
    () => sortAttentionItems(visiblePool.filter((i) => i.source_type !== "manual" && !isHibernatedItem(i) && i.needs_attention)),
    [visiblePool]
  );

  const collabItemsCount = useMemo(() => {
    const localCollab = visiblePool.filter(
      (i) => !isHibernatedItem(i) && collabMap?.[i.work_id]?.mode === "collab"
    ).length;
    return localCollab + (joinedCollabRooms || []).length + (chatgroupRooms || []).length;
  }, [visiblePool, collabMap, joinedCollabRooms, chatgroupRooms]);

  const visibleExternalCollab = useMemo(() => {
    if (!(activeTab === "all" || activeTab === "active" || activeTab === "collab")) return [];
    const q = search.trim().toLowerCase();
    return (joinedCollabRooms || []).filter((rm) => {
      if (!q) return true;
      return (
        String(rm.title || "").toLowerCase().includes(q) ||
        String(rm.host_node_id || "").toLowerCase().includes(q)
      );
    });
  }, [activeTab, search, joinedCollabRooms]);

  const visibleChatgroupRooms = useMemo(() => {
    if (!(activeTab === "all" || activeTab === "active" || activeTab === "collab")) return [];
    const q = search.trim().toLowerCase();
    return (chatgroupRooms || []).filter((rm) => {
      if (!q) return true;
      return (
        String(rm.title || "").toLowerCase().includes(q) ||
        String(rm.host_node_id || "").toLowerCase().includes(q) ||
        String(rm.token || "").toLowerCase().includes(q)
      );
    });
  }, [activeTab, search, chatgroupRooms]);

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    const list = visiblePool.filter((it) => {
      const hibernated = isHibernatedItem(it);
      if (activeTab === "active" && hibernated) return false;
      if (activeTab === "attention" && (it.source_type === "manual" || hibernated || !it.needs_attention)) return false;
      if (activeTab === "running" && it.state !== "running") return false;
      if (activeTab === "collab" && collabMap?.[it.work_id]?.mode !== "collab") return false;
      if (activeTab === "hibernated" && !hibernated) return false;
      if (activeTab === "ideas" && !(it.memory?.ideas || []).some((x) => x.status === "draft" || x.status === "ready")) return false;
      if (q) {
        const hay = [it.title, it.project, it.cwd, it.memory?.recap_one_line, it.last_agent_preview, it.last_user_preview]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    if (activeTab === "attention") return sortAttentionItems(list);
    if (activeTab === "running") return sortRunningItems(list);
    return sortStableItems(list);
  }, [visiblePool, activeTab, search, collabMap]);

  const handlePopDraftFromMemory = async (idea) => {
    if (!selectedItem) return;
    const cur =
      sessionDraftRef.current && sessionDraftRef.current.workId === selectedItem.work_id
        ? sessionDraftRef.current
        : { workId: selectedItem.work_id, text: "", images: [], files: [], pickedPred: "" };
    const popped = await onPopDraft(selectedItem.work_id, idea, cur.text, cur.images, cur.files);
    if (typeof popped === "string") {
      sessionDraftRef.current = {
        workId: selectedItem.work_id,
        text: popped,
        images: cur.images || [],
        files: cur.files || [],
        pickedPred: "",
        lastFocusTick: sessionDraftRef.current?.lastFocusTick || 0,
      };
    } else if (popped) {
      sessionDraftRef.current = {
        workId: selectedItem.work_id,
        text: popped.text || "",
        images: popped.images || [],
        files: popped.files || [],
        pickedPred: "",
        lastFocusTick: sessionDraftRef.current?.lastFocusTick || 0,
      };
    }
    setDrawerTab("session");
    setComposerFocusTick((n) => n + 1);
  };

  const allIdeas = selectedItem?.memory?.ideas || [];
  const draftIdeas = allIdeas.filter((i) => i.status === "draft");
  const w = selectedItem?.worker;
  const isSelectedRunning = w?.status === "running" || selectedItem?.state === "running";
  const pendingAsk = useMemo(() => {
    if (!selectedItem || selectedItem.source_type === "manual" || w?.pending_permission) return null;
    return extractPendingAskQuestions(sessionDetail?.messages, isSelectedRunning);
  }, [selectedItem?.work_id, selectedItem?.source_type, w?.pending_permission, sessionDetail?.messages, isSelectedRunning]);

  return (
    <div className="app-shell">
      {/* Single-Row Slim Command Header (zero wrap, zero duplicate telemetry pills) */}
      <header className="topbar">
        <div className="brand-group" title={syncText}>
          <a href={brand.avatar} target="_blank" rel="noopener noreferrer" className="brand-avatar-link">
            <img src={brand.avatar} alt={brand.name} className="brand-avatar sm" />
          </a>
          <div className="brand-inline">
            <span className="brand-name">{brand.name}</span>
            {appVersion && (
              <button
                type="button"
                className={`brand-ver-pill ${updateAvailable ? "has-update" : ""}`}
                onClick={onOpenSettings}
                title={
                  updateAvailable
                    ? tr(
                        `当前版本 ${appVersion} · 发现新版本（点击打开设置查看更新）`,
                        `Current ${appVersion} · Update available (click to open Settings)`
                      )
                    : `当前版本 ${appVersion}（点击打开设置 / 检查更新）`
                }
              >
                {appVersion}
                {updateAvailable && <span className="update-red-dot" aria-hidden="true" />}
              </button>
            )}
            <span className={`conn-dot ${connected ? "online" : ""}`} title={connected ? "SSE 实时连接正常" : "连接断开"} />
            <span className="brand-status-inline">{syncText}</span>
          </div>
        </div>

        <div className="header-actions">
          <button type="button" className="btn btn-primary btn-sm topbar-cta" onClick={() => onOpenNewModal("fresh")}>
            {tr("+ 新建", "+ New")}
          </button>

          <button type="button" className="topbar-flat-btn" onClick={onOpenChat} title={`${brand.assistantName} (Ctrl+K)`}>
            <Icon name="chat" size={14} /> {tr("助理", "Assistant")}
          </button>
          {a2aConfigured && (
            <button type="button" className="topbar-flat-btn" onClick={onOpenA2A} title={tr("SAP/1 助理间通信信箱", "SAP/1 Assistant Mail")}>
              <Icon name="mail" size={14} /> {tr("外联", "Mail")}{a2aUnreadCount > 0 ? <span className="a2a-nav-badge">{a2aUnreadCount > 99 ? "99+" : a2aUnreadCount}</span> : null}
            </button>
          )}
          <button type="button" className="topbar-flat-btn" onClick={onOpenStyleMirror} title={tr("思维镜像：个人办事风格与预测", "Style Mirror & Next-Move Predictor")}>
            <Icon name="brain" size={14} /> {tr("镜像", "Mirror")}{predictionsState?.profile_version ? <span className="topbar-ver">v{predictionsState.profile_version}</span> : null}
          </button>
          <button
            type="button"
            className={`usage-pill-btn ${usageData?.summary?.low_alert ? "is-low" : ""}`}
            onClick={onOpenUsage}
            title={formatUsagePillTitle(usageData)}
          >
            {formatUsagePillText(usageData, false)}
          </button>
          <PluginToolbarSlot items={pluginToolbarItems} compact={false} />

          <span className="topbar-sep" aria-hidden="true" />

          <button
            type="button"
            className="topbar-icon-btn"
            onClick={toggleLang}
            title={tr("切换为英文界面 (Switch to English)", "Switch to Chinese (切换为中文)")}
            style={{ fontSize: 11.5, fontWeight: 700, minWidth: 32 }}
          >
            {lang === "en" ? "中" : "EN"}
          </button>
          <button
            type="button"
            className="topbar-icon-btn"
            disabled={reloadingUi}
            onClick={onReloadUi}
            title={
              remoteMode
                ? tr("刷新当前页面（远程模式仅刷新浏览器，不重启家里主机 3721）", "Refresh page (remote mode only reloads browser)")
                : tr("安全重新加载 Web UI（不打断底层 3722 任务）", "Safely reload Web UI (does not interrupt 3722 workers)")
            }
          >
            <Icon name="refresh" size={15} spin={reloadingUi} />
          </button>
          <button type="button" className="topbar-icon-btn" onClick={onToggleTheme} title={tr("切换深色 / 宣纸浅色主题", "Toggle Dark / Light theme")}>
            <Icon name={theme === "light" ? "moon" : "sun"} size={15} />
          </button>
          <button
            type="button"
            className={`topbar-icon-btn ${undercover ? "is-undercover" : ""}`}
            onClick={onToggleUndercover}
            title={undercover ? tr("卧底模式已开启（点击恢复正常模式）", "Undercover mode ON (click to restore)") : tr("开启卧底模式（严肃职场形象并隐藏名称）", "Enable Undercover mode (office-safe skin)")}
            aria-label={tr("卧底模式", "Undercover mode")}
          >
            <Icon name={undercover ? "glasses" : "eye-off"} size={15} />
          </button>

          <div className="topbar-more-wrap" ref={moreMenuRef}>
            <button
              type="button"
              className={`topbar-icon-btn ${moreMenuOpen ? "active" : ""}`}
              onClick={() => setMoreMenuOpen((v) => !v)}
              title={
                updateAvailable
                  ? tr("更多操作与设置（有新版本可用）", "More actions & settings (update available)")
                  : tr("更多操作与设置", "More actions & settings")
              }
              aria-label={tr("更多操作", "More actions")}
              style={{ position: "relative" }}
            >
              ⋯
              {updateAvailable && <span className="topbar-update-dot" aria-hidden="true" />}
            </button>
            {moreMenuOpen && (
              <div className="topbar-menu">
                <button
                  type="button"
                  className="topbar-menu-item"
                  onClick={() => {
                    setMoreMenuOpen(false);
                    onOpenManualModal();
                  }}
                >
                  <span><Icon name="file-text" size={14} /> {tr("新建手动任务卡", "New Manual Card")}</span>
                </button>
                <button
                  type="button"
                  className="topbar-menu-item"
                  onClick={() => {
                    setMoreMenuOpen(false);
                    onRunBriefing();
                  }}
                >
                  <span><Icon name="sparkle" size={14} /> {tr("生成巡检简报", "Run Status Briefing")}</span>
                </button>
                <button
                  type="button"
                  className="topbar-menu-item"
                  onClick={() => {
                    setMoreMenuOpen(false);
                    onOpenRoutines?.();
                  }}
                >
                  <span>
                    <Icon name="clock" size={14} />{" "}
                    {tr("盯盘与定时", "Watchers & Routines")}
                    {((watchers?.length || 0) + (routinesState?.active_count || 0)) > 0
                      ? ` (${(watchers?.length || 0) + (routinesState?.active_count || 0)})`
                      : ""}
                  </span>
                </button>
                <div className="topbar-menu-row">
                  <button
                    type="button"
                    className="topbar-menu-item"
                    style={{ flex: 1 }}
                    onClick={() => onToggleSound()}
                  >
                    <span><Icon name={soundEnabled ? "bell" : "bell-off"} size={14} /> {soundEnabled ? tr("提醒音：已开启", "Sound: On") : tr("提醒音：已静音", "Sound: Muted")}</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    onClick={() => onTestSound()}
                    title={tr("试听提示音", "Test sound")}
                  >
                    {tr("试听", "Test")}
                  </button>
                </div>
                {browserNotifPerm !== "unsupported" && (
                  <button
                    type="button"
                    className="topbar-menu-item"
                    onClick={() => {
                      setMoreMenuOpen(false);
                      onRequestBrowserNotif?.();
                    }}
                  >
                    <span>
                      {browserNotifPerm === "granted"
                        ? browserNotifEnabled
                          ? <><Icon name="monitor" size={14} /> {tr("浏览器通知：已开启（点此关闭）", "Desktop Alerts: On (click to mute)")}</>
                          : <><Icon name="bell-off" size={14} /> {tr("浏览器通知：已关闭（点此开启）", "Desktop Alerts: Off (click to enable)")}</>
                        : browserNotifPerm === "denied"
                        ? <><Icon name="ban" size={14} /> {tr("浏览器通知：已被拦截", "Desktop Alerts: Blocked")}</>
                        : <><Icon name="monitor" size={14} /> {tr("浏览器通知：点击开启", "Desktop Alerts: Enable")}</>}
                    </span>
                  </button>
                )}
                <button
                  type="button"
                  className="topbar-menu-item"
                  onClick={() => {
                    setMoreMenuOpen(false);
                    onOpenPersona?.();
                  }}
                >
                  <span><Icon name="mic" size={14} /> {undercover ? tr("回复语气设置", "Assistant Tone") : tr(`${brand.name}说话风格`, `${brand.name} Persona`)}</span>
                </button>
                <button
                  type="button"
                  className={`topbar-menu-item ${drainState?.armed ? "is-armed" : ""}`}
                  onClick={() => {
                    setMoreMenuOpen(false);
                    if (drainState?.armed) onCancelDrain?.();
                    else onArmDrain?.();
                  }}
                >
                  <span>
                    {drainState?.phase === "restarting"
                      ? <><Icon name="refresh" size={14} spin /> {tr("正在重启 3722…", "Restarting 3722…")}</>
                      : drainState?.armed
                      ? <><Icon name="stop" size={14} /> {tr("取消预约空闲重启", "Cancel Idle Restart")}</>
                      : <><Icon name="clock" size={14} /> {tr("跑完自动重启 3722", "Restart 3722 When Idle")}</>}
                  </span>
                </button>
                <div className="topbar-menu-div" />
                <button
                  type="button"
                  className="topbar-menu-item"
                  onClick={() => {
                    setMoreMenuOpen(false);
                    onOpenSettings();
                  }}
                >
                  <span>
                    <Icon name="settings" size={14} /> {tr("系统设置", "Settings")}
                  </span>
                  {updateAvailable && (
                    <span className="menu-update-pill">
                      <span className="update-red-dot" aria-hidden="true" />
                      {tr("有更新", "Update")}
                    </span>
                  )}
                </button>
                {remoteMode && (
                  <button
                    type="button"
                    className="topbar-menu-item danger"
                    onClick={() => {
                      setMoreMenuOpen(false);
                      onLogout();
                    }}
                  >
                    <span><Icon name="logout" size={14} /> {tr("退出远程登录", "Sign Out")}</span>
                  </button>
                )}
              </div>
            )}
          </div>
        </div>
      </header>

      {/* Main 2-Column Dashboard Shell: Left Standing Portrait (hidden in portrait-free kits) + Right Workspace */}
      <div className={`dashboard-shell ${mascotCollapsed || !brand.portrait ? "mascot-collapsed" : ""}`}>
        {brand.portrait && (
          <aside className="mascot-rail" aria-label={undercover ? "控制台立绘" : `${brand.name}立绘`}>
            <div className="mascot-stage" onClick={onOpenChat} title={`点击和${brand.name}聊聊（Ctrl+K）`}>
              <img src={brand.portrait} alt={brand.name} className="mascot-img" />
            </div>
            <div className="mascot-vn-overlay">
              <div className="mascot-speech" onClick={onOpenChat}>
                {mascotSpeechFromCounts(counts, attnItems.length, undercover)}
              </div>
              <div className="mascot-foot">
                <span className="mascot-name-tag"><IconText text={brand.railTag} icon={undercover ? "briefcase" : "swarm"} size={13} /></span>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => toggleMascot(true)} title="收起立绘栏">
                  ◀
                </button>
              </div>
            </div>
          </aside>
        )}

        {mascotCollapsed && brand.portrait && (
          <button type="button" className="mascot-expand-fab" onClick={() => toggleMascot(false)} title="展开侧边栏">
            ▶ {brand.name}
          </button>
        )}

        <main className="main-content">
          {(drainState?.armed || drainState?.phase === "restarting") && (
            <div className={`drain-banner ${drainState.phase === "countdown" ? "is-countdown" : ""}`}>
              <div className="drain-banner-text">
                {drainState.phase === "restarting" ? (
                  <span><Icon name="refresh" size={14} /> 正在无感重启底层 3722 Daemon（Web 与远程隧道保持在线）…</span>
                ) : drainState.phase === "countdown" ? (
                  <span>
                    <Icon name="clock" size={14} /> 全部任务已空闲，<strong>{Math.max(1, (drainState.quiet_window_sec || 12) - (drainState.idle_elapsed_sec || 0))} 秒</strong>后自动重启 3722 Daemon…
                  </span>
                ) : (
                  <span>
                    <Icon name="clock" size={14} /> 已预约空闲自动重启 · 等待{" "}
                    <strong>
                      {drainState.busy_count || 0} 个运行中
                      {drainState.queued_count > 0 ? ` + ${drainState.queued_count} 条排队` : ""}
                    </strong>
                    {drainState.busy_titles?.length ? `（${drainState.busy_titles.slice(0, 3).join("、")}${drainState.busy_titles.length > 3 ? " 等" : ""}）` : ""}
                  </span>
                )}
              </div>
              {drainState.phase !== "restarting" && (
                <button type="button" className="btn btn-xs btn-ghost" onClick={onCancelDrain}>
                  取消预约
                </button>
              )}
            </div>
          )}

          {/* Non-blocking Active Watchers Strip (only visible when watching) */}
          <WatchersStrip
            watchers={watchers}
            routinesCount={routinesState?.active_count || 0}
            routinesPausedAll={Boolean(routinesState?.paused_all)}
            onCancelWatcher={onCancelWatcher}
            onOpenRoutines={onOpenRoutines}
          />

          {items.length === 0 && joinedCollabRooms.length === 0 && chatgroupRooms.length === 0 ? (
            <section className="empty-hero">
              <img src={brand.avatar} alt={brand.name} className="empty-avatar" />
              <h1>{tr(`${brand.name}已就位`, `${brand.name} Ready`)}</h1>
              <p>
                {tr(
                  "这里汇总了你的全部 AI 对话与后台任务，不打扰电脑上的其他窗口。",
                  "All your local AI sessions and background tasks in one distraction-free cockpit."
                )}
                <br />
                {tr(
                  "现在还是空的，直接开始一个新对话，或者接着之前的历史对话聊吧。",
                  "Start a fresh session or adopt an existing one to get going."
                )}
              </p>
              <div className="empty-hero-actions">
                <button type="button" className="btn btn-primary btn-lg" onClick={() => onOpenNewModal("fresh")}>
                  <Icon name="sparkle" size={14} /> {tr("新建对话", "New Session")}
                </button>
                <button type="button" className="btn btn-accent btn-lg" onClick={() => onOpenNewModal("adopt")}>
                  <Icon name="folder-open" size={14} /> {tr("继续历史对话", "Adopt Existing")}
                </button>
              </div>
            </section>
          ) : (
            <div className="workspace-sections">
              {/* Single Unified Filter Toolbar + Cards Grid (zero duplicate cards, fixed stable order!) */}
              <section className="toolbar">
                <div className="tab-group">
                  {[
                    ["active", "", tr(`全部活跃 (${activeItemsCount})`, `Active (${activeItemsCount})`), ""],
                    ["attention", "bell", tr(`等你输入 (${attnItems.length})`, `Needs You (${attnItems.length})`), attnItems.length > 0 ? "tab-warn" : ""],
                    ["running", "bolt", tr(`运行中 (${counts.running ?? 0})`, `Running (${counts.running ?? 0})`), ""],
                    ["collab", "users", tr(`多人 (${collabItemsCount})`, `Collab (${collabItemsCount})`), ""],
                    ["ideas", "bulb", tr("有草稿", "Drafts"), ""],
                    ["hibernated", "sleep", tr(`已休眠 (${hibernatedItemsCount})`, `Hibernated (${hibernatedItemsCount})`), ""],
                  ].map(([k, ic, lbl, extraCls]) => (
                    <button
                      key={k}
                      type="button"
                      className={`tab ${extraCls || ""} ${activeTab === k ? "active" : ""}`}
                      onClick={() => setActiveTab(k)}
                    >
                      {ic ? <Icon name={ic} size={13} /> : null} {lbl}
                    </button>
                  ))}
                  <button
                    type="button"
                    className={`tab tab-toggle ${showManual ? "is-on" : ""}`}
                    onClick={toggleShowManual}
                    title={showManual ? tr("点击隐藏手动任务卡", "Hide manual cards") : tr("点击显示手动任务卡", "Show manual cards")}
                  >
                    {showManual ? <Icon name="check" size={12} /> : <Icon name="file-text" size={13} />} {tr("显示手动", "Manual")}{manualCount > 0 ? ` (${manualCount})` : ""}
                  </button>
                </div>
                <div className="search-wrap">
                  <input
                    id="desktop-search-input"
                    type="search"
                    value={search}
                    onChange={(e) => setSearch(e.target.value)}
                    placeholder={tr("搜索标题、项目、目录或记忆… (/)", "Search title, project, path or memo… (/)")}
                  />
                </div>
              </section>

              {/* Stable-Ordered Work Cards Grid */}
              <section className="work-grid">
                {visibleChatgroupRooms.map((rm) => (
                  <article
                    key={`chatgroup-${rm.token}`}
                    className="work-card is-external-collab"
                    onClick={() => onOpenChatgroupRoom?.(rm)}
                  >
                    <div className="work-card-head">
                      <div className="card-title-row">
                        <span className="state-dot running" />
                        <h3 className="card-title">{rm.title || rm.token}</h3>
                      </div>
                    </div>
                    <div className="card-meta-tags">
                      <span className="tag-chip collab-chip"><Icon name="users" size={13} /> {tr("多人群聊", "Group Room")}</span>
                      <span className="tag-chip">{tr(`房主：${rm.host_node_id}`, `Host: ${rm.host_node_id}`)}</span>
                    </div>
                    <div className="card-snippet">
                      {tr("多 Agent × 多人群聊室 · 点击直接进入房间", "Multi-Agent group room · Click to enter")}
                    </div>
                  </article>
                ))}
                {visibleExternalCollab.map((rm) => (
                      <article
                        key={`ext-collab-${rm.token}`}
                        className={`work-card is-external-collab ${rm.active ? "" : "is-closed"}`}
                        onClick={() => onOpenJoinedCollab?.(rm)}
                      >
                        <div className="work-card-head">
                          <div className="card-title-row">
                            <span className={`state-dot ${rm.active && rm.host_online ? "running" : "hibernated"}`} />
                            <h3 className="card-title">{rm.title || rm.token}</h3>
                          </div>
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            title={tr("从工作区移出此协作卡片", "Remove collab card from workspace")}
                            onClick={(e) => {
                              e.stopPropagation();
                              onRemoveJoinedCollab?.(rm.token);
                            }}
                          >
                            <Icon name="close" size={15} />
                          </button>
                        </div>
                        <div className="card-meta-tags">
                          <span className="tag-chip collab-chip"><Icon name="users" size={13} /> {tr("外部协作", "External Collab")}</span>
                          <span className="tag-chip">{tr(`房主：${rm.host_node_id}`, `Host: ${rm.host_node_id}`)}</span>
                          {!rm.active ? (
                            <span className="tag-chip offline">{tr("已结束", "Closed")}</span>
                          ) : rm.host_online ? (
                            <span className="tag-chip swarm">{tr("房主在线", "Host Online")}</span>
                          ) : (
                            <span className="tag-chip offline">{tr("房主离线", "Host Offline")}</span>
                          )}
                        </div>
                        <div className="card-snippet">
                          {rm.active
                            ? tr(`你参与过的 ${rm.host_node_id} 协作 Session · 点击直接进入继续对话`, `Joined collab session from ${rm.host_node_id} · Click to resume`)
                            : tr("房主已切回普通 Session（协作已结束，可点右上角关闭按钮移出）", "Host switched back to Solo mode (click close to remove)")}
                        </div>
                      </article>
                    ))}
                {filteredItems.length === 0 && visibleExternalCollab.length === 0 && visibleChatgroupRooms.length === 0 ? (
                  <div className="empty-state">{tr("当前筛选下没有会话。", "No sessions match this filter.")}</div>
                ) : (
                  filteredItems.map((it) => (
                    <WorkCard
                      key={it.work_id}
                      it={it}
                      fallbackEngine={
                        it.source_type !== "manual" && (it.state === "error" || it.worker?.status === "error")
                          ? pickAlternativeEngine(it.source_type, snapshot)
                          : ""
                      }
                      isCollab={collabMap?.[it.work_id]?.mode === "collab"}
                      onOpen={onSelectWork}
                      onPrefetch={onPrefetchWork}
                      onWake={onWake}
                      onConvertManualToAgent={onConvertManualToAgent}
                      onOpenHandoff={onOpenHandoff}
                      handoffJob={handoffJobs?.[it.work_id]}
                    />
                  ))
                )}
              </section>
            </div>
          )}
        </main>
      </div>

      {/* Backdrop for Slide-Over Drawers */}
      {(selectedItem || chatOpen || activeExternalCollab) && (
        <div className="drawer-backdrop" {...drawerBackdrop} />
      )}

      {/* Retro CRT Monitor-Head Agent Mascot Overlaid on the Left Backdrop (all session meta lives right on the CRT screen!) */}
      {selectedItem && !brand.hideTvhead && brand.tvhead && (() => {
        const isHib = isHibernatedItem(selectedItem);
        const isLive = Boolean(selectedItem.connected && !isHib);
        const engShort =
          selectedItem.source_type === "manual"
            ? tr("手动", "NOTE")
            : selectedItem.source_type === "opencode"
            ? "OC"
            : engineDisplayName(selectedItem.source_type, snapshot);
        const stateText = isHib
          ? tr("已休眠", "SLEEP")
          : selectedItem.state === "running"
          ? tr("运行中", "RUN")
          : selectedItem.state === "waiting_input"
          ? tr("等你输入", "WAIT")
          : selectedItem.state === "error"
          ? tr("出错", "ERR")
          : STATE_LABELS[selectedItem.state] || selectedItem.state;
        const shortCwd = (() => {
          const raw = String(selectedItem.cwd || "").trim();
          if (!raw) return "";
          const norm = raw.replace(/\\/g, "/").replace(/\/+$/, "");
          const sshPrefix = selectedItem.ssh_host ? `${selectedItem.ssh_label || selectedItem.ssh_host}:` : "";
          if ((sshPrefix + norm).length <= 20) return sshPrefix + norm;
          const parts = norm.split("/").filter(Boolean);
          const tail = parts.length >= 2 ? parts.slice(-2).join("/") : norm;
          return `${sshPrefix}…/${tail}`;
        })();
        const hasMemo = Boolean(sessionDetail?.recap_source === "memory" && sessionDetail?.recap_one_line);
        const memoTooltip = hasMemo
          ? [sessionDetail.recap_one_line, sessionDetail.recap_paragraph].filter(Boolean).join("\n\n") +
            `\n\n（${tr("点击前往「记忆 & 草稿箱」查看或编辑", "Click to view/edit in Memory & Drafts")}）`
          : tr("点击添加或查看会话备忘", "Click to add or view session memo");
        const statusTooltip = [
          engShort,
          stateText,
          isLive ? tr("在线", "Live") : isHib ? tr("已休眠", "Hibernated") : tr("离线", "Offline"),
          selectedItem.ssh_host ? `SSH: ${selectedItem.ssh_label || selectedItem.ssh_host}` : "",
          selectedItem.memory?.priority === "high" ? tr("高优先级", "High Priority") : "",
        ]
          .filter(Boolean)
          .join(" · ");
        return (
        <div className="drawer-tvhead-stage">
          <div className={`tvhead-figure st-${isHib ? "hibernated" : selectedItem.state}`}>
            <img
              src={brand.tvhead}
              alt=""
              className="tvhead-img"
            />
            <div className="tvhead-crt-screen" onClick={(e) => e.stopPropagation()}>
              <div className="tvhead-crt-scanlines" />

              {/* Row 1: Engine · Online · State */}
              <div className="tvhead-crt-top" title={statusTooltip}>
                <span className="tvhead-crt-eng">
                  {engShort}
                  {isLive && <span className="tvhead-crt-live">·{tr("在线", "ON")}</span>}
                  {selectedItem.memory?.priority === "high" && <span className="tvhead-crt-hi">★</span>}
                </span>
                <span className="tvhead-crt-state">
                  <span className={`tvhead-crt-dot ${isLive ? "is-live" : ""}`} />
                  {stateText}
                </span>
              </div>

              {/* Row 2: Title (click to inline-rename) */}
              {crtEditingTitle ? (
                <input
                  key={`crt-edit-${selectedItem.work_id}`}
                  className="tvhead-crt-title-input"
                  defaultValue={selectedItem.title}
                  autoFocus
                  onClick={(e) => e.stopPropagation()}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.currentTarget.blur();
                    } else if (e.key === "Escape") {
                      setCrtEditingTitle(false);
                    }
                  }}
                  onBlur={(e) => {
                    const v = e.target.value.trim();
                    setCrtEditingTitle(false);
                    if (v && v !== selectedItem.title) {
                      onPatchMemory(selectedItem.work_id, { title: v });
                    }
                  }}
                />
              ) : (
                <div
                  className="tvhead-crt-title"
                  title={`${selectedItem.title}\n（${tr("点击重命名", "Click to rename")}）`}
                  onClick={() => setCrtEditingTitle(true)}
                >
                  {selectedItem.title}
                </div>
              )}

              {/* Row 3: Working Directory Path (click to browse files) */}
              {shortCwd && (
                <div
                  className="tvhead-crt-cwd"
                  title={`${selectedItem.ssh_host ? `[SSH ${selectedItem.ssh_label || selectedItem.ssh_host}] ` : ""}${selectedItem.cwd}\n（${tr("点击浏览目录文件", "Click to browse files")}）`}
                  onClick={() => {
                    const browseTarget =
                      selectedItem.ssh_host && String(selectedItem.cwd).startsWith("/")
                        ? `ssh://${selectedItem.ssh_host}${selectedItem.cwd}`
                        : selectedItem.cwd;
                    onPreviewMedia?.(browseTarget);
                  }}
                >
                  {shortCwd}
                </div>
              )}

              {/* Row 4: Memo / Project (click to open Memory & Drafts tab) */}
              <div
                className={`tvhead-crt-memo ${hasMemo ? "has-memo" : "is-empty"}`}
                title={memoTooltip}
                onClick={() => setDrawerTab("memory")}
              >
                {hasMemo ? (
                  sessionDetail.recap_one_line
                ) : selectedItem.project ? (
                  `#${selectedItem.project}`
                ) : (
                  tr("+ 备忘", "+ Memo")
                )}
              </div>
            </div>
          </div>
        </div>
        );
      })()}

      {/* Wide Slide-Over External Collab Session Drawer */}
      {activeExternalCollab && !selectedItem && (
        <React.Suspense fallback={null}>
          <CollabRoomView
            token={activeExternalCollab.token}
            initialRoom={activeExternalCollab}
            inDrawer={true}
            onBack={onCloseExternalCollab}
            onCopyText={onCopyText}
          />
        </React.Suspense>
      )}

      {/* Wide Slide-Over Session Drawer */}
      {selectedItem && (() => {
        const hasTvheadSide = Boolean(!brand.hideTvhead && brand.tvhead);
        const drawerActions = (
          <>
            {drawerTab === "memory" && (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => setDrawerTab("session")}
              >
                ← {tr("返回对话", "Back to Chat")}
              </button>
            )}
            {w?.status === "running" && (
              <button type="button" className="btn btn-sm btn-danger" onClick={() => onCancel(selectedItem.work_id)}>
                <Icon name="stop" size={14} /> {tr("停止", "Stop")}
              </button>
            )}
            {selectedItem.source_type === "manual" && (
              <button type="button" className="btn btn-sm btn-primary" onClick={() => onConvertManualToAgent(selectedItem)}>
                <Icon name="rocket" size={14} /> {tr("转为 AI 会话", "Convert to AI")}
              </button>
            )}
            {isHibernatedItem(selectedItem) && (
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={() => onWake(selectedItem.work_id)}
                title={tr("恢复到活跃列表", "Restore to active workspace")}
              >
                <Icon name="bolt" size={13} /> {selectedItem.source_type === "manual" ? tr("恢复", "Restore") : tr("唤醒", "Wake")}
              </button>
            )}
            {selectedItem.source_type === "codex" && w?.goal && (
              <button
                type="button"
                className="btn btn-sm btn-ghost drawer-goal-pill"
                onClick={() => {
                  setDrawerTab("session");
                  setGoalEditorOpen((v) => !v);
                }}
                title={tr("Codex Goal 目标长跑模式", "Codex Goal Mode")}
              >
                <span className={`goal-dot ${w.goal.status === "active" ? "is-active" : "is-paused"}`} />
                {tr("Goal", "Goal")}
              </button>
            )}
            {selectedItem.source_type !== "manual" && collabMap?.[selectedItem.work_id]?.mode === "collab" && (
              <button
                type="button"
                className="btn btn-sm btn-handoff-suggest"
                onClick={() => onOpenCollab?.(selectedItem)}
                title={tr("当前正在多人协作，点击查看链接或修改设置", "Collab active — click to view link or settings")}
              >
                <Icon name="users" size={13} /> {tr("协作中", "Collab")}
              </button>
            )}
            {selectedItem.source_type !== "manual" &&
              (handoffJobs?.[selectedItem.work_id]?.status === "running" ||
                selectedItem.state === "error" ||
                w?.status === "error" ||
                getHandoffSuggestion(selectedItem)) && (
                <button
                  type="button"
                  className="btn btn-sm btn-handoff-suggest"
                  disabled={handoffJobs?.[selectedItem.work_id]?.status === "running"}
                  onClick={() => onOpenHandoff?.(selectedItem)}
                  title={tr("总结当前上下文并交接到新会话（支持换引擎）", "Summarize context and hand off to a fresh session")}
                >
                  {handoffJobs?.[selectedItem.work_id]?.status === "running"
                    ? <><Icon name="hourglass" size={13} /> {tr("交接中…", "Handoff…")}</>
                    : <><Icon name="repeat" size={13} /> {tr("建议交接", "Handoff")}</>}
                </button>
              )}

            <div className="topbar-more-wrap" ref={drawerMenuRef}>
              <button
                type="button"
                className={`btn btn-sm btn-icon ${drawerMenuOpen ? "active" : ""}`}
                onClick={() => {
                  setDrawerMenuOpen((v) => !v);
                  setConfirmDel(false);
                }}
                title={tr("更多操作", "More actions")}
                aria-label={tr("更多操作", "More actions")}
              >
                ⋯
              </button>
              {drawerMenuOpen && (
                <div className="topbar-menu" style={{ minWidth: 188 }}>
                  {selectedItem.cwd && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        onNewInSameCwd?.(selectedItem);
                      }}
                    >
                      <Icon name="plus" size={14} />
                      <span>{tr("在此目录新建", "New in Same Folder")}</span>
                    </button>
                  )}
                  {selectedItem.source_type !== "manual" && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      disabled={Boolean(forkingWorkId)}
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        onForkManaged?.(selectedItem);
                      }}
                    >
                      <Icon name="branch" size={14} />
                      <span>
                        {forkingWorkId === selectedItem.work_id
                          ? tr("分叉中…", "Forking…")
                          : tr("分叉会话", "Fork Session")}
                      </span>
                    </button>
                  )}
                  {selectedItem.source_type !== "manual" && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      disabled={handoffJobs?.[selectedItem.work_id]?.status === "running"}
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        onOpenHandoff?.(selectedItem);
                      }}
                    >
                      <Icon name="repeat" size={14} />
                      <span>
                        {handoffJobs?.[selectedItem.work_id]?.status === "running"
                          ? tr("交接中…", "Handoff…")
                          : tr("交接新会话", "Hand Off to New")}
                      </span>
                    </button>
                  )}
                  {selectedItem.source_type === "codex" && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        setDrawerTab("session");
                        setGoalEditorOpen((v) => !v);
                      }}
                    >
                      <span className={`goal-dot ${w?.goal?.status === "active" ? "is-active" : w?.goal ? "is-paused" : ""}`} />
                      <span>{w?.goal ? tr("Goal 目标设置", "Goal Settings") : tr("开启 Goal 长跑", "Start Goal Mode")}</span>
                    </button>
                  )}
                  {(selectedItem.source_type !== "manual" || selectedItem.cwd) && (
                    <div className="topbar-menu-div" />
                  )}
                  {selectedItem.source_type !== "manual" && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        onOpenCollab?.(selectedItem);
                      }}
                    >
                      <Icon name="users" size={14} />
                      <span>
                        {collabMap?.[selectedItem.work_id]?.mode === "collab"
                          ? tr("协作设置", "Collab Settings")
                          : tr("多人协作", "Collaborate")}
                      </span>
                    </button>
                  )}
                  {selectedItem.cwd && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        const browseTarget =
                          selectedItem.ssh_host && String(selectedItem.cwd).startsWith("/")
                            ? `ssh://${selectedItem.ssh_host}${selectedItem.cwd}`
                            : selectedItem.cwd;
                        onPreviewMedia?.(browseTarget);
                      }}
                    >
                      <Icon name="image" size={14} />
                      <span>{tr("查看目录文件", "Browse Files")}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="topbar-menu-item"
                    onClick={() => {
                      setDrawerMenuOpen(false);
                      setDrawerTab((t) => (t === "memory" ? "session" : "memory"));
                    }}
                  >
                    <Icon name="pin" size={14} />
                    <span>{drawerTab === "memory" ? tr("返回对话", "Back to Chat") : tr("会话详情与备忘", "Details & Memo")}</span>
                  </button>
                  <div className="topbar-menu-div" />
                  {!isHibernatedItem(selectedItem) && (
                    <button
                      type="button"
                      className="topbar-menu-item"
                      onClick={() => {
                        setDrawerMenuOpen(false);
                        onHibernate(selectedItem.work_id);
                      }}
                    >
                      <Icon name="sleep" size={14} />
                      <span>{tr("休眠", "Hibernate")}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="topbar-menu-item"
                    onClick={() => {
                      setDrawerMenuOpen(false);
                      onRemoveManaged(selectedItem.work_id);
                    }}
                  >
                    <Icon name="close" size={14} />
                    <span>{tr("移出列表", "Remove from List")}</span>
                  </button>
                  <button
                    type="button"
                    className="topbar-menu-item danger"
                    onClick={() => {
                      if (!confirmDel) {
                        setConfirmDel(true);
                        setTimeout(() => setConfirmDel(false), 3500);
                        return;
                      }
                      setDrawerMenuOpen(false);
                      setConfirmDel(false);
                      onDeletePermanent(selectedItem);
                    }}
                  >
                    <Icon name="trash" size={14} />
                    <span>{confirmDel ? tr("再点一次确认删除", "Click again to delete") : tr("彻底删除", "Delete Permanently")}</span>
                  </button>
                </div>
              )}
            </div>

            <button type="button" className="btn btn-sm btn-icon" onClick={onCloseWork} title={tr("关闭 (Esc)", "Close (Esc)")}>
              <Icon name="close" size={15} />
            </button>
          </>
        );

        return (
        <aside className={`drawer ${hasTvheadSide ? "has-tvhead-side is-chromeless" : ""}`} aria-label="会话详情">
          {hasTvheadSide ? (
            <div className="drawer-float-corner">
              {drawerActions}
            </div>
          ) : (
            <>
              <div className="drawer-header is-compact">
                <div className="drawer-title-col">
                  <div className="drawer-title-line">
                    <input
                      key={`title-${selectedItem.work_id}`}
                      className="drawer-title-input"
                      defaultValue={selectedItem.title}
                      onBlur={(e) => {
                        const v = e.target.value.trim();
                        if (v && v !== selectedItem.title) onPatchMemory(selectedItem.work_id, { title: v });
                      }}
                    />
                  </div>
                </div>
                <div className="drawer-header-actions">{drawerActions}</div>
              </div>
              <div className="drawer-subbar">
                <div className="drawer-badges-inline">
                  {isAgentSource(selectedItem) ? (
                    <span className={`tag-chip engine-${selectedItem.source_type}`}>
                      <Icon name={selectedItem.source_type === "agy" ? "swarm" : engineIconName(selectedItem.source_type, snapshot)} size={11} /> {engineDisplayName(selectedItem.source_type, snapshot)}
                    </span>
                  ) : (
                    <span className="tag-chip"><Icon name="file-text" size={11} /> 手动</span>
                  )}
                  {selectedItem.ssh_host ? (
                    <span className="tag-chip tag-ssh" title={`SSH · ${selectedItem.ssh_label || selectedItem.ssh_host}`}>
                      <Icon name="remote-host" size={11} /> {selectedItem.ssh_label || selectedItem.ssh_host}
                    </span>
                  ) : null}
                  <span className={`state-badge state-${isHibernatedItem(selectedItem) ? "hibernated" : selectedItem.state}`}>
                    {STATE_LABELS[isHibernatedItem(selectedItem) ? "hibernated" : selectedItem.state] || selectedItem.state}
                  </span>
                  {selectedItem.connected && !isHibernatedItem(selectedItem) ? (
                    <span className="tag-chip swarm">在线</span>
                  ) : isHibernatedItem(selectedItem) ? (
                    <span className="tag-chip offline" title={selectedItem.source_type === "manual" ? "已休眠（点恢复回活跃区）" : "已休眠（发消息或唤醒自动回活跃区）"}>
                      <Icon name="sleep" size={11} /> 已休眠
                    </span>
                  ) : null}
                  {selectedItem.memory?.priority === "high" && (
                    <span className="tag-chip" style={{ color: "var(--coral)", borderColor: "var(--coral-border)" }}>高优</span>
                  )}
                  {selectedItem.cwd ? (
                    <span className="tag-chip mono drawer-cwd-chip" title={selectedItem.cwd}>
                      {selectedItem.cwd}
                    </span>
                  ) : null}
                </div>
              </div>
            </>
          )}

          {drawerTab === "session" ? (
            <div className="drawer-session-layout">
              {/* Ultra-slim collapsible Memo Strip (only shown when tvhead side HUD is absent) */}
              {!hasTvheadSide &&
                sessionDetail &&
                sessionDetail.recap_source === "memory" &&
                sessionDetail.recap_one_line &&
                recapDismissedId !== selectedItem.work_id && (
                <div className="recap-wrap is-slim">
                  <div className="recap-box">
                    <div className="recap-summary-row" onClick={() => setRecapOpen((v) => !v)}>
                      <span className="recap-tag">备忘</span>
                      <span className="recap-one-line">{sessionDetail.recap_one_line}</span>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost recap-mini-btn"
                        onClick={(e) => {
                          e.stopPropagation();
                          setDrawerTab("memory");
                        }}
                      >
                        编辑
                      </button>
                      <span className="recap-chevron">{recapOpen ? "收起 ▴" : "展开 ▾"}</span>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost recap-mini-btn"
                        title={tr("暂时隐藏备忘条（可在「记忆 & 草稿箱」查看）", "Hide memo strip")}
                        onClick={(e) => {
                          e.stopPropagation();
                          setRecapDismissedId(selectedItem.work_id);
                        }}
                      >
                        <Icon name="close" size={12} />
                      </button>
                    </div>
                    {recapOpen && sessionDetail.recap_paragraph && (
                      <div className="recap-expanded">
                        <p className="recap-paragraph">{sessionDetail.recap_paragraph}</p>
                        <div className="recap-foot">
                          <span className="muted-sm">
                            {undercover ? "来源：手动备忘 / AI 整理" : `来源：${brand.name}备忘 / 手动编辑`}
                          </span>
                        </div>
                      </div>
                    )}
                  </div>
                </div>
              )}

              {/* Codex Goal Mode Bar */}
              {selectedItem.source_type === "codex" && (
                <CodexGoalBar
                  workId={selectedItem.work_id}
                  goal={w?.goal || null}
                  editorOpen={goalEditorOpen}
                  onCloseEditor={() => setGoalEditorOpen(false)}
                />
              )}

              {/* Permission Approval Prompt or Codex User-Input Choice Card */}
              {w?.pending_permission && (
                w.pending_permission.kind === "user_input" ? (
                  <div className="askq-wrap">
                    <AskQuestionCard
                      keyId={`${selectedItem.work_id}:${w.pending_permission.perm_id}`}
                      questions={w.pending_permission.questions}
                      onSubmit={({ answers }) =>
                        onResolvePermission(selectedItem.work_id, w.pending_permission.perm_id, "", answers)
                      }
                    />
                  </div>
                ) : (
                  <div style={{ padding: "8px 20px 0" }}>
                    <div className="m-perm-bar" style={{ borderRadius: 10 }}>
                      <div className="pq-item-q"><Icon name="key" size={14} /> 等待你批准工具权限：{w.pending_permission.tool_title}</div>
                      <div className="pq-opts">
                        {(w.pending_permission.options || []).map((o) => (
                          <button
                            key={o.option_id}
                            type="button"
                            className="pq-opt-btn"
                            onClick={() => onResolvePermission(selectedItem.work_id, w.pending_permission.perm_id, o.option_id)}
                          >
                            {o.name || o.kind}
                          </button>
                        ))}
                      </div>
                    </div>
                  </div>
                )
              )}

              {selectedItem.source_type === "manual" ? (
                <div className="manual-convert-wrap">
                  <div className="manual-convert-card">
                    <h3><Icon name="file-text" size={14} /> 这是一张手动任务卡</h3>
                    <p className="muted-sm">
                      当前还没有绑定 agy 或 Codex 进程。准备好开干时，点下面按钮就能<strong>就地转为活跃 Agent 会话</strong>（自动继承标题、现状备注、前情提要与所有草稿，并清理原手动卡）。
                    </p>
                    {selectedItem.memory?.current_status_note && (
                      <div className="manual-note-preview">
                        <strong>现状备注：</strong>
                        {selectedItem.memory.current_status_note}
                      </div>
                    )}
                    {draftIdeas.length > 0 && (
                      <div className="manual-note-preview">
                        <strong>待办草稿（{draftIdeas.length} 条）：</strong>
                        {draftIdeas.map((d) => d.text).join(" / ")}
                      </div>
                    )}
                    <div className="card-quick-actions" style={{ marginTop: 6 }}>
                      <button type="button" className="btn btn-primary" onClick={() => onConvertManualToAgent(selectedItem)}>
                        <Icon name="rocket" size={14} /> 就地转为 agy / Codex 会话
                      </button>
                      <button type="button" className="btn btn-ghost" onClick={() => setDrawerTab("memory")}>
                        <Icon name="edit" size={14} /> 编辑备注与草稿
                      </button>
                    </div>
                  </div>
                </div>
              ) : (
                <MessageList
                  workId={selectedItem.work_id}
                  sessionCwd={selectedItem.cwd || ""}
                  sshHost={selectedItem.ssh_host || ""}
                  messages={sessionDetail?.messages || EMPTY_MESSAGES}
                  hasMoreOlder={Boolean(sessionDetail?.has_more)}
                  totalMessages={Number(sessionDetail?.total_messages || 0)}
                  loadingOlder={loadingOlderMessages}
                  onLoadOlder={onLoadOlderMessages}
                  onCopyText={onCopyText}
                  onLocalLink={onLocalLink}
                  onPreviewMedia={onPreviewMedia}
                  onRollbackMessage={onRequestRollback}
                  canRollback={
                    selectedItem.source_type !== "manual" &&
                    selectedItem.state !== "running" &&
                    selectedItem.state !== "waiting_approval"
                  }
                  scrollSignal={selectedItem.work_id}
                  scrollBottomTick={sessionScrollTick}
                />
              )}

              {/* Interactive ask_question Choice Card (agy / ACP) */}
              {pendingAsk && (
                <div className="askq-wrap">
                  <AskQuestionCard
                    keyId={`${selectedItem.work_id}:${pendingAsk.messageId}`}
                    questions={pendingAsk.questions}
                    onSubmit={({ text }) => {
                      if (!text) return;
                      handleBumpScrollBottom();
                      return onSendPrompt(selectedItem.work_id, {
                        prompt: text,
                        images: [],
                        files: [],
                        model: selectedItem.model || null,
                        mode: selectedItem.mode || "auto",
                        reasoning_effort:
                          selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? null,
                        idea_id: null,
                        auto_approve: Boolean(selectedItem.memory?.auto_approve ?? true),
                      });
                    }}
                  />
                </div>
              )}

              {/* Sticky Desktop Composer */}
              {selectedItem.source_type !== "manual" && (
                <DesktopSessionComposer
                  key={selectedItem.work_id}
                  selectedItem={selectedItem}
                  snapshot={snapshot}
                  opencodeModels={opencodeModels}
                  predictionsState={predictionsState}
                  handoffJobs={handoffJobs}
                  draftRef={sessionDraftRef}
                  focusTick={composerFocusTick}
                  onSendPrompt={onSendPrompt}
                  onQueuePrompt={onQueuePrompt}
                  onAddIdea={onAddIdea}
                  onPopDraft={onPopDraft}
                  onPushDraftToQueue={onPushDraftToQueue}
                  onRecallQueued={onRecallQueued}
                  onSteerQueuedIdea={onSteerQueuedIdea}
                  onDeleteIdea={onDeleteIdea}
                  onPatchMemory={onPatchMemory}
                  onHibernate={onHibernate}
                  onOpenHandoff={onOpenHandoff}
                  onRefreshPrediction={onRefreshPrediction}
                  onStyleFeedback={onStyleFeedback}
                  onUploadSessionFile={onUploadSessionFile}
                  onBumpScrollBottom={handleBumpScrollBottom}
                  rollbackPrefill={rollbackPrefill}
                  onConsumeRollbackPrefill={onConsumeRollbackPrefill}
                  toast={toast}
                />
              )}
            </div>
          ) : (
            <div className="drawer-body">
              <SessionMemoryPanel
                item={selectedItem}
                onSaveMemory={onPatchMemory}
                onAddIdea={onAddIdea}
                onPopDraft={handlePopDraftFromMemory}
                onPushDraftToQueue={onPushDraftToQueue}
                onRecallQueued={onRecallQueued}
                onDeleteIdea={onDeleteIdea}
              />
            </div>
          )}
        </aside>
        );
      })()}

      {/* Slide-Over Zhongling Assistant Drawer */}
      {chatOpen && (
        <aside className="drawer chat-drawer" aria-label={brand.assistantName}>
          <div className="drawer-header">
            <div className="chat-title-row">
              <img src={brand.avatar} alt={brand.name} className="brand-avatar sm" />
              <div>
                <div className="chat-title-head-line">
                  <h3>{brand.assistantName}</h3>
                  {chatBusy && (
                    <span className="chat-live-subtle" title={chatStatusDetail || tr("正在处理中", "Processing")}>
                      <span className="chat-live-dot" aria-hidden="true" />
                      {chatStreaming?.content
                        ? tr("输出中", "Streaming")
                        : (chatStreaming?.tools || []).some((t) => t.status === "in_progress")
                        ? tr("执行中", "Running")
                        : tr("思考中", "Thinking")}
                    </span>
                  )}
                </div>
                <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                  <select
                    className="mini-model-select"
                    value={assistantEngineCfg?.engine || "auto"}
                    onChange={(e) => onChangeAssistantEngine?.({ engine: e.target.value })}
                    title="助理底层引擎（自动优先级：agy → Codex → OpenCode）"
                  >
                    <option value="auto">
                      自动 (
                      {assistantEngineCfg?.effective_engine === "codex"
                        ? "Codex"
                        : assistantEngineCfg?.effective_engine === "opencode"
                        ? "OpenCode"
                        : "agy"}
                      )
                    </option>
                    <option value="agy">agy</option>
                    <option value="codex">Codex</option>
                    <option value="opencode">OpenCode</option>
                  </select>
                  {assistantEngineCfg?.effective_engine === "codex" ? (
                    <>
                      <select
                        className="mini-model-select"
                        value={assistantEngineCfg?.codex_model || ""}
                        onChange={(e) => onChangeAssistantEngine?.({ codex_model: e.target.value })}
                        title={tr("Codex 助理所用模型", "Codex Assistant Model")}
                      >
                        <option value="">{tr("默认（跟随 Codex）", "Default (Codex)")}</option>
                        {(snapshot?.codex_models || []).map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.name}
                          </option>
                        ))}
                      </select>
                      <select
                        className="mini-model-select"
                        value={assistantEngineCfg?.codex_effort || ""}
                        onChange={(e) => onChangeAssistantEngine?.({ codex_effort: e.target.value })}
                        title={tr("Codex 助理推理强度", "Codex Assistant Effort")}
                      >
                        <option value="">{tr("思考：默认", "Effort: Default")}</option>
                        {getCodexEfforts(snapshot, assistantEngineCfg?.codex_model || "").map((ef) => (
                          <option key={ef.id} value={ef.id}>
                            {tr(`思考：${ef.name}`, `Effort: ${ef.name}`)}
                          </option>
                        ))}
                      </select>
                    </>
                  ) : assistantEngineCfg?.effective_engine === "opencode" ? (
                    <>
                      <select
                        className="mini-model-select"
                        value={assistantEngineCfg?.opencode_model || ""}
                        onChange={(e) => onChangeAssistantEngine?.({ opencode_model: e.target.value })}
                        title="OpenCode 助理所用模型"
                      >
                        <option value="">
                          {opencodeModelsLoading && opencodeModels.length === 0
                            ? "正在探测 OpenCode 模型…"
                            : "默认（跟随 OpenCode）"}
                        </option>
                        {assistantEngineCfg?.opencode_model &&
                          !opencodeModels.some((m) => m.id === assistantEngineCfg.opencode_model) && (
                            <option value={assistantEngineCfg.opencode_model}>
                              {assistantEngineCfg.opencode_model}
                            </option>
                          )}
                        {opencodeModels.map((m) => (
                          <option key={m.id} value={m.id}>
                            {m.name}
                          </option>
                        ))}
                      </select>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={opencodeModelsLoading}
                        onClick={() => onRefreshOpenCodeModels?.(true)}
                        title="刷新 OpenCode 模型列表"
                        style={{ padding: "2px 6px", fontSize: 11 }}
                      >
                        {opencodeModelsLoading ? "…" : "↻"}
                      </button>
                    </>
                  ) : (
                    <select
                      className="mini-model-select"
                      value={agenticModel}
                      onChange={(e) => onChangeAgenticModel(e.target.value)}
                      title={`${brand.assistantName}所用模型`}
                    >
                      <option value="">默认（跟随 agy）</option>
                      {(snapshot?.available_models || []).map((m) => (
                        <option key={m.id} value={m.id}>
                          {m.name}
                        </option>
                      ))}
                    </select>
                  )}
                </div>
              </div>
            </div>
            <div className="drawer-header-actions">
              {(assistantEngineCfg?.effective_engine || "agy") === "agy" && (
                <button type="button" className="btn btn-sm btn-primary" onClick={() => onOpenVoiceCall?.()} title={tr("免提/车载语音聊天", "Hands-free voice call")}>
                  <Icon name="phone" size={14} /> {tr("语音聊", "Voice")}
                </button>
              )}
              <button type="button" className="btn btn-sm btn-ghost" onClick={() => onOpenPersona?.()} title={tr("定义助理回复风格", "Customize assistant persona")}>
                <Icon name="mic" size={14} /> {tr("风格", "Tone")}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => onOpenAssistantGuest?.()}
                title={tr("分叉只读助理镜像进协作房间，让朋友直接和它聊聊天", "Fork a read-only assistant mirror into a guest collab room")}
              >
                <Icon name="users" size={14} /> {tr("会客", "Lounge")}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-accent"
                onClick={() => {
                  scrollChatToBottom(true);
                  onRunBriefing?.();
                }}
              >
                <Icon name="sparkle" size={14} /> {tr("巡检简报", "Briefing")}
              </button>
              <button
                type="button"
                className={`btn btn-sm ${(chatUsage?.used || 0) >= 300000 ? "btn-accent" : "btn-ghost"}`}
                disabled={chatBusy}
                onClick={onSlimChat}
                title={tr(
                  "无损瘦身：保留全部纯文本聊天记录与共同记忆，剔除历史视频帧与冗余工具日志并刷新人设语气",
                  "Lossless slim: keep all text dialogue memory, strip video frames & tool bloat, refresh persona"
                )}
              >
                <Icon name="feather" size={14} /> {tr("瘦身", "Slim")}
                {(chatUsage?.used || 0) >= 10000 ? ` ${Math.round(chatUsage.used / 1000)}k` : chatUsage?.slimPending ? <> <Icon name="check" size={12} /></> : ""}
              </button>
              <button type="button" className="btn btn-sm btn-ghost" onClick={onClearChat}>
                {tr("清空", "Clear")}
              </button>
              <button type="button" className="btn btn-sm btn-icon" onClick={onCloseChat}>
                <Icon name="close" size={15} />
              </button>
            </div>
          </div>

          <WatchersStrip
            watchers={watchers}
            routinesCount={routinesState?.active_count || 0}
            routinesPausedAll={Boolean(routinesState?.paused_all)}
            onCancelWatcher={onCancelWatcher}
            onOpenRoutines={onOpenRoutines}
            compact={true}
          />

          <div
            className="chat-messages"
            data-chat-scope="assistant"
            ref={chatScrollRef}
            onScroll={(e) => {
              const el = e.currentTarget;
              chatStickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 96;
            }}
            onClick={(e) => {
              const localLink = e.target.closest("a.md-local-link, a[href^='file:']");
              if (localLink) {
                e.preventDefault();
                onLocalLink?.(localLink.dataset.localUrl || localLink.getAttribute("href"), Boolean(e.shiftKey));
              }
            }}
          >
            <AssistantChatTimeline
              messages={chatMessages}
              streamingMessage={chatStreaming}
              running={chatBusy}
              statusDetail={chatStatusDetail}
              undercover={undercover}
            />
          </div>

          {pendingChatAsk && (
            <div className="askq-wrap chat-askq-wrap">
              <AskQuestionCard
                keyId={`assistant:${pendingChatAsk.messageId}`}
                questions={pendingChatAsk.questions}
                disabled={chatBusy}
                onSubmit={({ text, answers }) => {
                  if (!text && (!answers || Object.keys(answers).length === 0)) return;
                  scrollChatToBottom(true);
                  return onAnswerChatQuestion?.({
                    messageId: pendingChatAsk.messageId,
                    text,
                    answers,
                    cancel: false,
                  });
                }}
                onDismiss={() =>
                  onAnswerChatQuestion?.({
                    messageId: pendingChatAsk.messageId,
                    cancel: true,
                  })
                }
              />
            </div>
          )}

          <AssistantChatComposer
            chatBusy={chatBusy}
            chatQueue={chatQueue}
            undercover={undercover}
            brandName={brand.name}
            draftRef={chatDraftRef}
            onSendChat={submitChatMessage}
            onCancelChat={onCancelChat}
            onRemoveChatQueue={onRemoveChatQueue}
            onSteerChatQueue={onSteerChatQueue}
            onUploadChatFile={onUploadChatFile}
            toast={toast}
          />
        </aside>
      )}
    </div>
  );
}
