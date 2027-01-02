import CodexOptions from './CodexOptions';
import React, { useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import { Icon, fileTypeIconName } from "./Icons";
import { useComposerPluginHooks } from "../chatPluginHooks";
import {
  STATE_LABELS,
  appUrl,
  engineDisplayName,
  fileKindIcon,
  fmtRelative,
  formatFileSize,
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
import { renderInlineMd, renderMarkdown } from "../markdown";
import { useI18n } from "../i18n";
import { PluginToolbarSlot } from "../plugins";
import { useBackdropClose } from "../hooks/useBackdropClose";
import { AskQuestionCard, extractPendingAskQuestions } from "./AskQuestionCard";
import { AssistantChatComposer, AssistantChatTimeline, WatchersStrip } from "./AssistantChatBody";
import { MessageList } from "./MessageList";
import { ActivityText } from "./ActivityText";
import { PredictionBar } from "./PredictionBar";
import { CodexGoalBar } from "./CodexGoalBar";
import { SessionMemoryPanel } from "./SessionMemoryPanel";
import { formatUsagePillText, formatUsagePillTitle } from "./UsageModal";

const EMPTY_MESSAGES = [];

const MobileSessionComposer = React.memo(function MobileSessionComposer({
  selectedItem,
  sessionMessages,
  snapshot,
  opencodeModels,
  predictionsState,
  composerVisible,
  composerApiRef,
  onComposerEl,
  onForceVisibleChange,
  onBumpScrollBottom,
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
  onRefreshPrediction,
  onStyleFeedback,
  onUploadSessionFile,
  rollbackPrefill,
  onConsumeRollbackPrefill,
  toast,
}) {
  const { tr } = useI18n();
  const [promptText, setPromptText] = useState("");
  const [pendingImages, setPendingImages] = useState([]);
  const [pendingFiles, setPendingFiles] = useState([]);
  const [uploadingFiles, setUploadingFiles] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(null);
  const [steeringIdeaId, setSteeringIdeaId] = useState("");
  const uploadAbortRef = useRef(null);
  const [sending, setSending] = useState(false);
  const [showOptSheet, setShowOptSheet] = useState(false);
  const [composerFocused, setComposerFocused] = useState(false);
  const pickedPredRef = useRef("");
  const fileInputRef = useRef(null);
  const promptInputRef = useRef(null);
  const lastPrefillTickRef = useRef(0);
  const { rememberCaret, dispatchComposerSubmit } = useComposerPluginHooks(
    `work:${selectedItem.work_id}`,
    promptInputRef,
    promptText,
    setPromptText,
    { onReveal: () => setComposerFocused(true) }
  );

  useEffect(() => {
    if (!rollbackPrefill || rollbackPrefill.workId !== selectedItem.work_id) return;
    if (!rollbackPrefill.tick || rollbackPrefill.tick === lastPrefillTickRef.current) return;
    lastPrefillTickRef.current = rollbackPrefill.tick;
    if (rollbackPrefill.text) {
      setPromptText(rollbackPrefill.text);
    }
    onConsumeRollbackPrefill?.();
  }, [rollbackPrefill, selectedItem.work_id, onConsumeRollbackPrefill]);

  const forceVisible =
    composerFocused ||
    Boolean(promptText.trim()) ||
    pendingImages.length > 0 ||
    pendingFiles.length > 0 ||
    uploadingFiles ||
    showOptSheet;

  useEffect(() => {
    onForceVisibleChange?.(forceVisible);
  }, [forceVisible, onForceVisibleChange]);

  const handleAttachFiles = async (fileList) => {
    const arr = Array.from(fileList || []);
    if (!arr.length) return;
    let imgCount = pendingImages.length;
    let fileCount = pendingFiles.length;
    const nonImages = [];

    for (const f of arr) {
      if (isImageFile(f)) {
        if (imgCount >= 4) {
          toast("最多附带 4 张图片", "warn");
          continue;
        }
        const res = await readImageFileToPending(f);
        if (res?.error) toast(res.error, "warn");
        else if (res) {
          imgCount += 1;
          setPendingImages((prev) => [...prev.slice(0, 3), res]);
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
            toast("最多附带 6 个文件", "warn");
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
            setPendingFiles((prev) => (prev.length >= 6 ? prev : [...prev, saved]));
          }
        }
      } finally {
        setUploadProgress(null);
        uploadAbortRef.current = null;
        setUploadingFiles(false);
      }
    }
  };

  const handleSendSession = async (overrideText = null, forcedOutcome = null) => {
    if (!selectedItem || sending || uploadingFiles) return;
    const finalPrompt = (overrideText !== null ? overrideText : promptText).trim();
    if (dispatchComposerSubmit(finalPrompt, { clear: () => setPromptText(""), isOverride: overrideText !== null })) {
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
          setPromptText("");
          setPendingImages([]);
          setPendingFiles([]);
        }
      } else {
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
          setPromptText("");
          setPendingImages([]);
          setPendingFiles([]);
        }
        onBumpScrollBottom?.();
        try {
          await onSendPrompt(selectedItem.work_id, sendPayload);
        } catch (err) {
          if (overrideText === null) {
            setPromptText((cur) => (cur ? cur : prevPrompt));
            setPendingImages((cur) => (cur.length ? cur : prevImages));
            setPendingFiles((cur) => (cur.length ? cur : prevFiles));
          }
        }
      }
    } finally {
      setSending(false);
    }
  };

  const handlePopDraftMobile = async (idea) => {
    const popped = await onPopDraft(selectedItem.work_id, idea, promptText, pendingImages, pendingFiles);
    if (typeof popped === "string") {
      setPromptText(popped);
    } else if (popped) {
      setPromptText(popped.text || "");
      setPendingImages(popped.images || []);
      setPendingFiles(popped.files || []);
    }
  };

  useImperativeHandle(composerApiRef, () => ({
    popDraft: handlePopDraftMobile,
    closeOptSheet: () => setShowOptSheet(false),
  }));

  const w = selectedItem.worker;
  const eng = selectedItem.source_type || "agy";
  const models = getEngineModels(snapshot, eng, w, opencodeModels);
  const modes = getEngineModes(snapshot, eng);
  const efforts = getEngineEfforts(snapshot, eng, selectedItem.model || "", w);
  const curEff = selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? "";
  const showEfforts = (efforts.length > 0 || Boolean(curEff)) && !(w?.connected && !efforts.length && (w?.available_models?.length || 0) > 0);
  const allIdeas = selectedItem.memory?.ideas || [];
  const queuedIdeas = allIdeas.filter((i) => i.status === "ready");
  const draftIdeas = allIdeas.filter((i) => i.status === "draft");
  const isRun = w?.status === "running" || selectedItem.state === "running";
  const pendingAsk = useMemo(
    () => (!w?.pending_permission ? extractPendingAskQuestions(sessionMessages, isRun) : null),
    [w?.pending_permission, sessionMessages, isRun]
  );

  return (
    <div ref={onComposerEl} className={`m-composer m-composer-float ${composerVisible ? "is-open" : "is-hidden"}`}>
      {pendingAsk && (
        <AskQuestionCard
          keyId={`${selectedItem.work_id}:${pendingAsk.messageId}`}
          questions={pendingAsk.questions}
          compact={true}
          onSubmit={({ text }) => {
            if (!text) return;
            return handleSendSession(text, "none");
          }}
        />
      )}
      {!isRun && !pendingAsk && (
        <PredictionBar
          key={selectedItem.work_id}
          compact={true}
          prediction={predictionsState?.predictions?.[selectedItem.work_id]}
          predicting={(predictionsState?.predicting_ids || []).includes(selectedItem.work_id)}
          onFill={(txt) => {
            pickedPredRef.current = txt;
            setPromptText(txt);
          }}
          onSendDirect={(txt) => handleSendSession(txt, "accepted_direct")}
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
      {pendingImages.length > 0 && (
        <div className="composer-images-bar">
          {pendingImages.map((img) => (
            <div key={img.id} className="img-thumb-wrap">
              <img src={img.dataUrl} alt={img.name} />
              <button
                type="button"
                className="img-thumb-rm"
                onClick={() => setPendingImages((prev) => prev.filter((x) => x.id !== img.id))}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      {(pendingFiles.length > 0 || uploadingFiles) && (
        <div className="composer-files-bar compact">
          {pendingFiles.map((f) => (
            <div key={f.id || f.url} className="file-chip" title={f.name}>
              <span className="file-chip-ico"><Icon name={fileTypeIconName(f.name, f.mime_type)} size={14} /></span>
              <span className="file-chip-name">{f.name}</span>
              {f.size ? <span className="file-chip-size">{formatFileSize(f.size)}</span> : null}
              <button
                type="button"
                className="file-chip-rm"
                onClick={() => setPendingFiles((prev) => prev.filter((x) => (x.id || x.url) !== (f.id || f.url)))}
                aria-label={tr("移除文件", "Remove file")}
              >
                ×
              </button>
            </div>
          ))}
          {uploadingFiles && !uploadProgress && (
            <span className="file-chip is-uploading"><Icon name="hourglass" size={13} /> {tr("上传中…", "Uploading…")}</span>
          )}
        </div>
      )}

      {uploadProgress && (
        <div className="upload-progress-bar-wrap compact">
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

      {queuedIdeas.length > 0 && (
        <div className="queue-strip compact">
          {queuedIdeas.map((q) => (
            <div key={q.id} className="queue-strip-row">
              <span className="queue-idx"><Icon name="hourglass" size={12} /> {isRun ? "跑完发" : "待发"}</span>
              {(q.images || []).length > 0 && (
                <span className="queue-imgs">
                  {q.images.slice(0, 2).map((im, ii) => (
                    <img key={ii} src={appUrl(im.url)} alt={im.name || "图"} className="queue-thumb" />
                  ))}
                  {q.images.length > 2 && <span className="queue-img-more">+{q.images.length - 2}</span>}
                </span>
              )}
              {(q.files || []).length > 0 && (
                <span className="queue-files-badge"><Icon name="paperclip" size={12} />×{q.files.length}</span>
              )}
              <span className="queue-text">
                {q.text ||
                  ((q.files || []).length > 0
                    ? `[文件×${q.files.length}] ${q.files[0]?.name || ""}`
                    : `[图片×${(q.images || []).length}]`)}
              </span>
              <div className="queue-row-btns">
                {isRun && selectedItem.worker?.status !== "waiting_permission" && onSteerQueuedIdea && (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary"
                    disabled={steeringIdeaId === q.id}
                    title={tr("立即把这条排队消息插进当前轮次", "Interject into active turn")}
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
                    <Icon name="bolt" size={12} /> {steeringIdeaId === q.id ? "…" : tr("插话", "Steer")}
                  </button>
                )}
                {!isRun && (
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
                    发
                  </button>
                )}
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => onRecallQueued(selectedItem.work_id, q.id)}>
                  撤回
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {(draftIdeas.length > 0 || promptText.trim() || pendingImages.length > 0 || pendingFiles.length > 0) && (
        <div className="m-idea-strip">
          {(promptText.trim() || pendingImages.length > 0 || pendingFiles.length > 0) && (
            <button
              type="button"
              className="m-save-draft-pill"
              disabled={uploadingFiles}
              onClick={async () => {
                const ok = await onAddIdea(selectedItem.work_id, promptText.trim(), pendingImages, pendingFiles);
                if (ok !== false) {
                  setPromptText("");
                  setPendingImages([]);
                  setPendingFiles([]);
                }
              }}
            >
              + 存草稿
            </button>
          )}
          {draftIdeas.map((idea) => (
            <div key={idea.id} className="draft-chip">
              <button
                type="button"
                className="draft-chip-main"
                onClick={() => handlePopDraftMobile(idea)}
              >
                <Icon name="bulb" size={14} /> {(idea.images || []).length > 0 ? <><Icon name="image" size={12} />×{idea.images.length} </> : null}
                {(idea.files || []).length > 0 ? <><Icon name="paperclip" size={12} />×{idea.files.length} </> : null}
                {idea.text
                  ? idea.text.slice(0, 22)
                  : (idea.files || []).length > 0
                  ? idea.files[0]?.name || "文件草稿"
                  : "图片草稿"}
              </button>
              {isRun && (
                <button
                  type="button"
                  className="draft-chip-act"
                  onClick={() => onPushDraftToQueue(selectedItem.work_id, idea.id)}
                  title="排队发"
                >
                  <Icon name="hourglass" size={15} />
                </button>
              )}
              <button
                type="button"
                className="draft-chip-act del"
                onClick={() => onDeleteIdea(selectedItem.work_id, idea.id)}
                title="删除"
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

      {showOptSheet && (
        <div className="m-opt-popover">
          <div className="m-opt-row">
            <span>{tr("模型", "Model")}</span>
            <select
              value={selectedItem.model || ""}
              onFocus={() => setComposerFocused(true)}
              onBlur={() => setComposerFocused(false)}
              onChange={(e) => onPatchMemory(selectedItem.work_id, { model: e.target.value })}
            >
              <option value="">{tr(`默认（跟随 ${engineDisplayName(eng)}）`, `Default (${engineDisplayName(eng)})`)}</option>
              {selectedItem.model && !models.some((m) => m.id === selectedItem.model) && (
                <option value={selectedItem.model}>{selectedItem.model}</option>
              )}
              {models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          </div>
          <div className="m-opt-row">
            <span>{tr("模式", "Mode")}</span>
            <select
              value={selectedItem.mode || "auto"}
              onFocus={() => setComposerFocused(true)}
              onBlur={() => setComposerFocused(false)}
              onChange={(e) => onPatchMemory(selectedItem.work_id, { mode: e.target.value })}
            >
              {modes.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                </option>
              ))}
            </select>
          </div>
          {showEfforts && (
            <div className="m-opt-row">
              <span>{tr("思考强度", "Effort")}</span>
              <select
                value={curEff}
                onFocus={() => setComposerFocused(true)}
                onBlur={() => setComposerFocused(false)}
                onChange={(e) => onPatchMemory(selectedItem.work_id, { reasoning_effort: e.target.value })}
              >
                <option value="">{tr("默认", "Default")}</option>
                {curEff && !efforts.some((ef) => ef.id === curEff) && (
                  <option value={curEff}>{curEff}</option>
                )}
                {efforts.map((ef) => (
                  <option key={ef.id} value={ef.id}>
                    {ef.name}
                  </option>
                ))}
              </select>
            </div>
          )}
          {eng === 'codex' && (
            <CodexOptions
              mobile
              models={models}
              model={selectedItem.model}
              settings={selectedItem.memory}
              patch={(change) => onPatchMemory(selectedItem.work_id, change)}
            />
          )}
          <div className="m-opt-checks">
            <label className="inline-check">
              <input
                type="checkbox"
                checked={Boolean(selectedItem.memory?.auto_approve ?? true)}
                onChange={(e) => onPatchMemory(selectedItem.work_id, { auto_approve: e.target.checked })}
              />
              <span>{tr("自动放行权限", "Auto-approve")}</span>
            </label>
          </div>
        </div>
      )}

      <div className="m-composer-row">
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
          className="m-icon-btn"
          disabled={uploadingFiles}
          onClick={() => fileInputRef.current?.click()}
          title="上传图片或文件"
          aria-label="上传图片或文件"
        >
          <Icon name={uploadingFiles ? "hourglass" : "paperclip"} size={15} />
        </button>
        <textarea
          ref={promptInputRef}
          onSelect={rememberCaret}
          onInput={rememberCaret}
          className="m-input"
          rows={1}
          value={promptText}
          onFocus={() => setComposerFocused(true)}
          onBlur={() => setComposerFocused(false)}
          onChange={(e) => setPromptText(e.target.value)}
          placeholder={isRun ? tr("运行中，发送排队…", "Running, will queue…") : tr("发消息或文件…", "Message or files…")}
        />
        <button
          type="button"
          className={`m-icon-btn ${showOptSheet ? "active" : ""}`}
          onClick={() => setShowOptSheet((v) => !v)}
          title="模型与选项"
        >
          <Icon name="settings" size={15} />
        </button>
        <button
          type="button"
          className="btn btn-primary m-send-btn"
          disabled={sending || uploadingFiles || (!promptText.trim() && pendingImages.length === 0 && pendingFiles.length === 0)}
          onClick={() => handleSendSession()}
        >
          {sending ? "…" : isRun ? <><Icon name="hourglass" size={13} /> 排队</> : "发送"}
        </button>
      </div>
    </div>
  );
});

export function MobileApp({
  snapshot,
  connected,
  remoteMode,
  appVersion,
  syncText,
  theme,
  undercover,
  onToggleUndercover,
  onToggleTheme,
  onReloadUi,
  onLogout,
  onOpenNewModal,
  onNewInSameCwd,
  onConvertManualToAgent,
  onOpenSettings,
  updateAvailable = false,
  onOpenStyleMirror,
  onOpenA2A,
  a2aConfigured = false,
  a2aUnreadCount,
  jumpAssistantSeq,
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
  agenticModel = "",
  onChangeAgenticModel,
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
  chatMessages,
  chatBusy,
  chatQueue = [],
  chatUsage = { used: 0, size: 0, slimPending: false },
  chatStreaming,
  chatStatusDetail,
  chatPendingQuestion,
  onOpenChatTab,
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
  const [navTab, setNavTab] = useState("inbox"); // "inbox" | "assistant"
  useEffect(() => {
    if (jumpAssistantSeq > 0) {
      onCloseWork?.();
      setNavTab("assistant");
      onOpenChatTab?.();
    }
  }, [jumpAssistantSeq]);
  const [filterTab, setFilterTab] = useState("attention"); // "attention" | "all" | "running" | "hibernated" | "ideas"
  const [search, setSearch] = useState("");
  const [showManual, setShowManual] = useState(() => {
    try {
      return localStorage.getItem("zl_show_manual") === "1";
    } catch {
      return false;
    }
  });
  const [recapOpen, setRecapOpen] = useState(false);
  const moreSheetBackdrop = useBackdropClose(() => setShowMoreSheet(false));
  const [showAsstSheet, setShowAsstSheet] = useState(false);
  const asstSheetBackdrop = useBackdropClose(() => setShowAsstSheet(false));

  // Session view sheet & scroll state (typing state isolated inside MobileSessionComposer)
  const [showMoreSheet, setShowMoreSheet] = useState(false);
  const [moreTab, setMoreTab] = useState("actions"); // "actions" | "memory"
  const [confirmDel, setConfirmDel] = useState(false);
  const [atBottom, setAtBottom] = useState(true);
  const [composerForceVisible, setComposerForceVisible] = useState(false);
  const [scrollBottomTick, setScrollBottomTick] = useState(0);
  const [composerEl, setComposerEl] = useState(null);
  const [composerHeight, setComposerHeight] = useState(56);
  const composerApiRef = useRef(null);
  const handleNearBottomChange = useCallback((near) => setAtBottom(near), []);
  const handleBumpScrollBottom = useCallback(() => setScrollBottomTick((n) => n + 1), []);

  useEffect(() => {
    if (!composerEl) return;
    const syncHeight = () => {
      const h = Math.ceil(composerEl.offsetHeight || composerEl.getBoundingClientRect().height || 0);
      if (h > 0) setComposerHeight((prev) => (Math.abs(prev - h) >= 1 ? h : prev));
    };
    syncHeight();
    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver(syncHeight);
      ro.observe(composerEl);
      return () => ro.disconnect();
    }
    window.addEventListener("resize", syncHeight);
    return () => window.removeEventListener("resize", syncHeight);
  }, [composerEl]);

  // Assistant chat scroll & draft persistence (typing state isolated inside AssistantChatComposer)
  const chatDraftRef = useRef({ text: "", atts: [] });
  const chatScrollRef = useRef(null);
  const chatStickBottomRef = useRef(true);
  const lastChatTailIdRef = useRef("");
  const prevNavTabRef = useRef("inbox");

  useEffect(() => {
    setComposerForceVisible(false);
    setShowMoreSheet(false);
    setConfirmDel(false);
    setRecapOpen(false);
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
    const justEntered = navTab === "assistant" && prevNavTabRef.current !== "assistant";
    prevNavTabRef.current = navTab;
    const list = Array.isArray(chatMessages) ? chatMessages : [];
    const last = list[list.length - 1];
    const lastId = String(last?.id || "");
    const prevId = lastChatTailIdRef.current;
    lastChatTailIdRef.current = lastId;
    const isNewUserMsg = Boolean(lastId && lastId !== prevId && last?.role === "user");
    if (navTab !== "assistant") return;
    if (justEntered || isNewUserMsg) {
      chatStickBottomRef.current = true;
      scrollChatToBottom(true);
      return;
    }
    if (chatStickBottomRef.current) {
      scrollChatToBottom(false);
    }
  }, [
    navTab,
    chatMessages,
    chatStreaming?.content,
    chatStreaming?.thinking,
    chatStreaming?.tools?.length,
    chatBusy,
    chatStatusDetail,
    pendingChatAsk?.messageId,
    chatQueue.length,
    scrollChatToBottom,
  ]);

  const toggleShowManual = () => {
    setShowManual((prev) => {
      const next = !prev;
      try {
        localStorage.setItem("zl_show_manual", next ? "1" : "0");
      } catch (_) {}
      return next;
    });
  };

  const items = snapshot?.items || [];
  const counts = snapshot?.counts || {};
  const brand = getBrandAssets(undercover, brandConfig);
  const selectedItem = useMemo(() => items.find((i) => i.work_id === selectedWorkId) || null, [items, selectedWorkId]);

  const manualCount = useMemo(
    () => items.filter((i) => i.source_type === "manual" && !isHibernatedItem(i)).length,
    [items]
  );

  const visiblePool = useMemo(
    () => (showManual ? items : items.filter((i) => i.source_type !== "manual")),
    [items, showManual]
  );

  const activeCount = useMemo(
    () => visiblePool.filter((i) => !isHibernatedItem(i)).length,
    [visiblePool]
  );

  const visibleAttnCount = useMemo(
    () => visiblePool.filter((i) => i.source_type !== "manual" && !isHibernatedItem(i) && i.needs_attention).length,
    [visiblePool]
  );

  const hibernatedCount = useMemo(
    () => visiblePool.filter((i) => isHibernatedItem(i)).length,
    [visiblePool]
  );

  const collabCount = useMemo(() => {
    const localCollab = visiblePool.filter(
      (i) => !isHibernatedItem(i) && collabMap?.[i.work_id]?.mode === "collab"
    ).length;
    return localCollab + (joinedCollabRooms || []).length + (chatgroupRooms || []).length;
  }, [visiblePool, collabMap, joinedCollabRooms, chatgroupRooms]);

  const visibleExternalCollab = useMemo(() => {
    if (filterTab !== "all" && filterTab !== "collab") return [];
    const q = (search || "").trim().toLowerCase();
    return (joinedCollabRooms || []).filter((rm) => {
      if (!q) return true;
      return (
        String(rm.title || "").toLowerCase().includes(q) ||
        String(rm.host_node_id || "").toLowerCase().includes(q)
      );
    });
  }, [filterTab, search, joinedCollabRooms]);

  const visibleChatgroupRooms = useMemo(() => {
    if (filterTab !== "all" && filterTab !== "collab") return [];
    const q = (search || "").trim().toLowerCase();
    return (chatgroupRooms || []).filter((rm) => {
      if (!q) return true;
      return (
        String(rm.title || "").toLowerCase().includes(q) ||
        String(rm.host_node_id || "").toLowerCase().includes(q) ||
        String(rm.token || "").toLowerCase().includes(q)
      );
    });
  }, [filterTab, search, chatgroupRooms]);

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    const list = visiblePool.filter((it) => {
      const hibernated = isHibernatedItem(it);
      if (filterTab === "attention" && (it.source_type === "manual" || hibernated || !it.needs_attention)) return false;
      if (filterTab === "all" && hibernated) return false;
      if (filterTab === "running" && it.state !== "running") return false;
      if (filterTab === "collab" && collabMap?.[it.work_id]?.mode !== "collab") return false;
      if (filterTab === "hibernated" && !hibernated) return false;
      if (filterTab === "ideas" && !(it.memory?.ideas || []).some((x) => x.status === "draft" || x.status === "ready")) {
        return false;
      }
      if (q) {
        const hay = [it.title, it.project, it.cwd, it.memory?.recap_one_line, it.last_agent_preview]
          .filter(Boolean)
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    if (filterTab === "attention") return sortAttentionItems(list);
    if (filterTab === "running") return sortRunningItems(list);
    return sortStableItems(list);
  }, [visiblePool, filterTab, search, collabMap]);

  const handlePopDraftFromSheet = async (idea) => {
    await composerApiRef.current?.popDraft?.(idea);
    setShowMoreSheet(false);
  };

  // --- Full-Screen Mobile Session Chat View ---
  if (selectedItem) {
    const w = selectedItem.worker;
    const eng = selectedItem.source_type || "agy";
    const models = getEngineModels(snapshot, eng, w, opencodeModels);
    const modes = getEngineModes(snapshot, eng);
    const efforts = getEngineEfforts(snapshot, eng, selectedItem.model || "", w);
    const curEff = selectedItem.reasoning_effort ?? selectedItem.memory?.reasoning_effort ?? "";
    const showEfforts = (efforts.length > 0 || Boolean(curEff)) && !(w?.connected && !efforts.length && (w?.available_models?.length || 0) > 0);
    const allIdeas = selectedItem.memory?.ideas || [];
    const draftIdeas = allIdeas.filter((i) => i.status === "draft");
    const composerVisible = atBottom || composerForceVisible;
    const isSelectedHibernated = isHibernatedItem(selectedItem);
    const displaySelectedState = isSelectedHibernated ? "hibernated" : selectedItem.state;
    const statusText =
      w?.status === "running"
        ? w.status_detail || tr("运行中…", "Running…")
        : STATE_LABELS[displaySelectedState] || displaySelectedState;

    return (
      <div className="m-screen">
        {/* Ultra-slim 48px single-row header */}
        <header className="m-chat-header">
          <button
            type="button"
            className="m-icon-btn"
            onClick={() => {
              setRecapOpen(false);
              setShowMoreSheet(false);
              composerApiRef.current?.closeOptSheet?.();
              onCloseWork();
            }}
            aria-label="返回"
          >
            ←
          </button>
          <div className="m-chat-title-wrap" onClick={() => { setMoreTab("actions"); setShowMoreSheet(true); }}>
            <div className="m-chat-title">
              <span className={`m-dot st-${displaySelectedState}`} />
              <span>{selectedItem.title}</span>
            </div>
            <div className="m-chat-sub">
              {isAgentSource(selectedItem) ? engineDisplayName(selectedItem.source_type, snapshot) : tr("手动", "Manual")}
              {selectedItem.ssh_host ? (
                <>
                  {" · "}
                  <span className="m-ssh-inline">
                    <Icon name="remote-host" size={11} /> {selectedItem.ssh_label || selectedItem.ssh_host}
                  </span>
                </>
              ) : null}{" · "}
              {statusText}
            </div>
          </div>
          <div className="m-chat-actions">
            {selectedItem.cwd && (
              <button
                type="button"
                className="m-icon-btn"
                onClick={() => {
                  const browseTarget =
                    selectedItem.ssh_host && String(selectedItem.cwd).startsWith("/")
                      ? `ssh://${selectedItem.ssh_host}${selectedItem.cwd}`
                      : selectedItem.cwd;
                  onPreviewMedia?.(browseTarget);
                }}
                title={tr("浏览目录结果画廊（图片/EXR/HTML）", "Browse media gallery")}
                aria-label={tr("结果画廊", "Gallery")}
              >
                <Icon name="image" size={15} />
              </button>
            )}
            {selectedItem.source_type === "manual" ? (
              <button type="button" className="btn btn-xs btn-primary" onClick={() => onConvertManualToAgent(selectedItem)}>
                <Icon name="rocket" size={14} /> {tr("转 Agent", "To Agent")}
              </button>
            ) : isAgentSource(selectedItem) && isHibernatedItem(selectedItem) ? (
              <button type="button" className="btn btn-xs btn-primary" onClick={() => onWake(selectedItem.work_id)}>
                <Icon name="bolt" size={14} /> {tr("唤醒", "Wake")}
              </button>
            ) : w?.status === "running" ? (
              <button type="button" className="btn btn-xs btn-danger" onClick={() => onCancel(selectedItem.work_id)}>
                <Icon name="stop" size={15} />
              </button>
            ) : null}
            <button
              type="button"
              className="m-icon-btn"
              onClick={() => {
                setMoreTab("actions");
                setConfirmDel(false);
                setShowMoreSheet(true);
              }}
              aria-label={tr("更多", "More")}
            >
              ⋯
            </button>
          </div>
        </header>

        {/* Error state quick cross-engine handoff bar */}
        {selectedItem.source_type !== "manual" && (selectedItem.state === "error" || w?.status === "error") && (
          <div className="m-error-handoff-bar">
            <span className="m-error-handoff-text">
              <Icon name="close" size={14} /> {w?.last_error || w?.status_detail || tr("当前会话异常或额度受限", "Session error or quota limit")}
            </span>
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
              <Icon name="branch" size={14} /> {tr("换其他引擎接力", "Switch Engine")}
            </button>
          </div>
        )}

        {/* Expandable live tool status strip on mobile */}
        {selectedItem.source_type !== "manual" && w?.status === "running" && (() => {
          const status = w.status_detail || "";
          const toolStatus = status.match(/^(调用工具|执行工具)[:：]\s*([\s\S]+)/);
          if (!toolStatus) return null;
          const [, label, preview] = toolStatus;
          const legacy = eng === "codex" && !("status_tool_id" in w);
          const tools = legacy ? w.streaming_message?.tools || [] : [];
          const match = [...tools].reverse().find((t) => t.title?.startsWith(preview));
          return (
            <ActivityText
              key={w.status_tool_id || status}
              className="m-live-tool-strip"
              label={label}
              text={match?.title || preview}
              workId={selectedItem.work_id}
              toolId={w.status_tool_id}
              partial={legacy && preview.length >= 60}
            />
          );
        })()}

        {/* Slim 1-line collapsible memo strip (only shown when a memo is saved) */}
        {sessionDetail && sessionDetail.recap_source === "memory" && sessionDetail.recap_one_line && (
          <div className={`m-recap-strip ${recapOpen ? "open" : ""}`} onClick={() => setRecapOpen((v) => !v)}>
            <div className="m-recap-line">
              <span className="recap-pill-sm">{tr("备忘", "Memo")}</span>
              <span className="m-recap-text">{sessionDetail.recap_one_line}</span>
              <span className="m-recap-chev">{recapOpen ? "▴" : "▾"}</span>
            </div>
            {recapOpen && sessionDetail.recap_paragraph && <div className="m-recap-body">{sessionDetail.recap_paragraph}</div>}
          </div>
        )}

        {/* Codex Goal Mode Strip (Mobile) */}
        {selectedItem.source_type === "codex" && (
          <CodexGoalBar
            workId={selectedItem.work_id}
            goal={w?.goal || null}
            compact={true}
          />
        )}

        {/* Interactive Permission Prompt or Codex User-Input Choice Card */}
        {w?.pending_permission && (
          w.pending_permission.kind === "user_input" ? (
            <AskQuestionCard
              keyId={`${selectedItem.work_id}:${w.pending_permission.perm_id}`}
              questions={w.pending_permission.questions}
              compact={true}
              onSubmit={({ answers }) =>
                onResolvePermission(selectedItem.work_id, w.pending_permission.perm_id, "", answers)
              }
            />
          ) : (
            <div className="m-perm-bar">
              <div className="pq-item-q"><Icon name="key" size={14} /> {tr("等待批准：", "Approval needed: ")}{w.pending_permission.tool_title}</div>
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
          )
        )}

        {/* Main Chat Timeline or Manual Card Convert Panel */}
        {selectedItem.source_type === "manual" ? (
          <div className="manual-convert-wrap" style={{ padding: 14 }}>
            <div className="manual-convert-card">
              <h3><Icon name="file-text" size={14} /> 手动任务卡</h3>
              <p className="muted-sm">
                准备好交给 AI 时，点下方即可<strong>就地转为 agy / Codex 会话</strong>，自动继承现状备注与所有草稿。
              </p>
              {selectedItem.memory?.current_status_note && (
                <div className="manual-note-preview">
                  <strong>现状：</strong>
                  {selectedItem.memory.current_status_note}
                </div>
              )}
              {draftIdeas.length > 0 && (
                <div className="manual-note-preview">
                  <strong>草稿（{draftIdeas.length}）：</strong>
                  {draftIdeas.map((d) => d.text).join(" / ")}
                </div>
              )}
              <div className="card-quick-actions" style={{ marginTop: 6 }}>
                <button type="button" className="btn btn-primary" onClick={() => onConvertManualToAgent(selectedItem)}>
                  <Icon name="rocket" size={14} /> 转为 agy / Codex 会话
                </button>
                <button
                  type="button"
                  className="btn btn-ghost"
                  onClick={() => {
                    setMoreTab("memory");
                    setShowMoreSheet(true);
                  }}
                >
                  <Icon name="edit" size={14} /> 编辑草稿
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
            onNearBottomChange={handleNearBottomChange}
            scrollBottomTick={scrollBottomTick}
            bottomPadPx={composerHeight + 10}
            extraClass="m-chat-scroll"
          />
        )}

        {/* Floating Jump-to-Bottom / Reply pill when composer slides away while reading */}
        {selectedItem.source_type !== "manual" && !composerVisible && (
          <button
            type="button"
            className="m-jump-reply-fab"
            onClick={handleBumpScrollBottom}
            aria-label="回到底部并回复"
          >
            ↓ 回复
          </button>
        )}

        {/* Auto-hiding Mobile Bottom Composer (visible at bottom, slides out smoothly when reading upward) */}
        {selectedItem.source_type !== "manual" && (
          <MobileSessionComposer
            key={selectedItem.work_id}
            selectedItem={selectedItem}
            sessionMessages={sessionDetail?.messages || EMPTY_MESSAGES}
            snapshot={snapshot}
            opencodeModels={opencodeModels}
            predictionsState={predictionsState}
            composerVisible={composerVisible}
            composerApiRef={composerApiRef}
            onComposerEl={setComposerEl}
            onForceVisibleChange={setComposerForceVisible}
            onBumpScrollBottom={handleBumpScrollBottom}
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
            onRefreshPrediction={onRefreshPrediction}
            onStyleFeedback={onStyleFeedback}
            onUploadSessionFile={onUploadSessionFile}
            rollbackPrefill={rollbackPrefill}
            onConsumeRollbackPrefill={onConsumeRollbackPrefill}
            toast={toast}
          />
        )}

        {/* `⋯` Bottom Sheet for Metadata, Actions & Memory/Ideas */}
        {showMoreSheet && (
          <div className="modal-backdrop" {...moreSheetBackdrop}>
            <div className="modal m-sheet">
              <div className="modal-head">
                <h3>{tr("会话管理", "Session Options")}</h3>
                <button type="button" className="btn btn-sm btn-icon" onClick={() => setShowMoreSheet(false)}>
                  <Icon name="close" size={15} />
                </button>
              </div>
              <div className="modal-tabs">
                <button type="button" className={`mtab ${moreTab === "actions" ? "active" : ""}`} onClick={() => setMoreTab("actions")}>
                  <Icon name="settings" size={14} /> {tr("操作与信息", "Actions")}
                </button>
                <button type="button" className={`mtab ${moreTab === "memory" ? "active" : ""}`} onClick={() => setMoreTab("memory")}>
                  <Icon name="brain" size={14} /> {tr("记忆 & 草稿箱", "Memory & Drafts")}
                </button>
              </div>
              <div className="modal-body" style={{ maxHeight: "68dvh", overflowY: "auto" }}>
                {moreTab === "actions" ? (
                  <>
                    <label className="field-label">{tr("标题", "Title")}</label>
                    <input
                      type="text"
                      defaultValue={selectedItem.title}
                      onBlur={(e) => {
                        const v = e.target.value.trim();
                        if (v && v !== selectedItem.title) onPatchMemory(selectedItem.work_id, { title: v });
                      }}
                    />
                    <div className="two-col">
                      <div>
                        <label className="field-label">{tr("项目", "Project")}</label>
                        <input
                          type="text"
                          defaultValue={selectedItem.project}
                          onBlur={(e) => {
                            const v = e.target.value.trim();
                            if (v !== selectedItem.project) onPatchMemory(selectedItem.work_id, { project: v });
                          }}
                        />
                      </div>
                      <div>
                        <label className="field-label">{tr("优先级", "Priority")}</label>
                        <select
                          value={selectedItem.memory?.priority || "normal"}
                          onChange={(e) => onPatchMemory(selectedItem.work_id, { priority: e.target.value })}
                        >
                          <option value="high">{tr("高", "High")}</option>
                          <option value="normal">{tr("普通", "Normal")}</option>
                          <option value="low">{tr("低", "Low")}</option>
                        </select>
                      </div>
                    </div>
                    {selectedItem.source_type !== "manual" && (
                      <>
                        <label className="field-label">{tr("模型", "Model")}</label>
                        <select
                          value={selectedItem.model || ""}
                          onChange={(e) => onPatchMemory(selectedItem.work_id, { model: e.target.value })}
                        >
                          <option value="">{tr(`默认（跟随 ${engineDisplayName(eng)}）`, `Default (${engineDisplayName(eng)})`)}</option>
                          {selectedItem.model && !models.some((m) => m.id === selectedItem.model) && (
                            <option value={selectedItem.model}>{selectedItem.model}</option>
                          )}
                          {models.map((m) => (
                            <option key={m.id} value={m.id}>
                              {m.name}
                            </option>
                          ))}
                        </select>
                        <div className="two-col">
                          <div>
                            <label className="field-label">{tr("模式", "Mode")}</label>
                            <select
                              value={selectedItem.mode || "auto"}
                              onChange={(e) => onPatchMemory(selectedItem.work_id, { mode: e.target.value })}
                            >
                              {modes.map((m) => (
                                <option key={m.id} value={m.id}>
                                  {m.name}
                                </option>
                              ))}
                            </select>
                          </div>
                          {showEfforts && (
                            <div>
                              <label className="field-label">{tr("思考强度", "Effort")}</label>
                              <select
                                value={curEff}
                                onChange={(e) => onPatchMemory(selectedItem.work_id, { reasoning_effort: e.target.value })}
                              >
                                <option value="">{tr("默认", "Default")}</option>
                                {curEff && !efforts.some((ef) => ef.id === curEff) && (
                                  <option value={curEff}>{curEff}</option>
                                )}
                                {efforts.map((ef) => (
                                  <option key={ef.id} value={ef.id}>
                                    {ef.name}
                                  </option>
                                ))}
                              </select>
                            </div>
                          )}
                          {eng === 'codex' && (
                            <CodexOptions
                              mobile
                              models={models}
                              model={selectedItem.model}
                              settings={selectedItem.memory}
                              patch={(change) => onPatchMemory(selectedItem.work_id, change)}
                            />
                          )}
                        </div>
                      </>
                    )}
                    <div className="m-sheet-btn-grid">
                      {selectedItem.cwd && (
                        <button
                          type="button"
                          className="btn btn-ghost"
                          onClick={() => {
                            setShowMoreSheet(false);
                            onNewInSameCwd?.(selectedItem);
                          }}
                        >
                          <Icon name="plus" size={14} /> {tr("在此目录新建", "New in Same Folder")}
                        </button>
                      )}
                      {selectedItem.cwd && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => {
                            setShowMoreSheet(false);
                            const browseTarget =
                              selectedItem.ssh_host && String(selectedItem.cwd).startsWith("/")
                                ? `ssh://${selectedItem.ssh_host}${selectedItem.cwd}`
                                : selectedItem.cwd;
                            onPreviewMedia?.(browseTarget);
                          }}
                        >
                          <Icon name="image" size={14} /> {tr("查看目录文件", "Browse Files")}
                        </button>
                      )}
                      {selectedItem.source_type !== "manual" && (
                        <button
                          type="button"
                          className="btn btn-ghost"
                          disabled={Boolean(forkingWorkId)}
                          onClick={() => {
                            setShowMoreSheet(false);
                            onForkManaged?.(selectedItem);
                          }}
                        >
                          <Icon name="branch" size={14} /> {forkingWorkId === selectedItem.work_id ? tr("分叉中…", "Forking…") : tr("分叉会话", "Fork Session")}
                        </button>
                      )}
                      {selectedItem.source_type !== "manual" && (
                        <button
                          type="button"
                          className={`btn ${
                            collabMap?.[selectedItem.work_id]?.mode === "collab" ? "btn-handoff-suggest" : "btn-ghost"
                          }`}
                          onClick={() => {
                            setShowMoreSheet(false);
                            onOpenCollab?.(selectedItem);
                          }}
                        >
                          {collabMap?.[selectedItem.work_id]?.mode === "collab"
                            ? <><Icon name="users" size={14} /> {tr("协作设置（协作中）", "Collab Settings (Active)")}</>
                            : <><Icon name="users" size={14} /> {tr("多人协作", "Collaborate")}</>}
                        </button>
                      )}
                      {selectedItem.source_type !== "manual" && (
                        <button
                          type="button"
                          className={`btn ${
                            selectedItem.state === "error" ||
                            w?.status === "error" ||
                            getHandoffSuggestion(selectedItem)
                              ? "btn-handoff-suggest"
                              : "btn-ghost"
                          }`}
                          disabled={handoffJobs?.[selectedItem.work_id]?.status === "running"}
                          onClick={() => {
                            setShowMoreSheet(false);
                            onOpenHandoff?.(selectedItem);
                          }}
                        >
                          {handoffJobs?.[selectedItem.work_id]?.status === "running"
                            ? <><Icon name="hourglass" size={14} /> {tr("交接中…", "Handoff running…")}</>
                            : <><Icon name="repeat" size={14} /> {tr("交接新会话", "Hand Off to New")}</>}
                        </button>
                      )}
                      {selectedItem.source_type === "manual" && (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => {
                            setShowMoreSheet(false);
                            onConvertManualToAgent(selectedItem);
                          }}
                        >
                          <Icon name="rocket" size={14} /> {tr("转为 AI 会话", "Convert to AI")}
                        </button>
                      )}
                      {isHibernatedItem(selectedItem) ? (
                        <button
                          type="button"
                          className="btn btn-primary"
                          onClick={() => {
                            setShowMoreSheet(false);
                            onWake(selectedItem.work_id);
                          }}
                        >
                          <Icon name="bolt" size={14} /> {selectedItem.source_type === "manual" ? tr("恢复", "Restore") : tr("唤醒", "Wake")}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className="btn btn-ghost"
                          onClick={() => {
                            setShowMoreSheet(false);
                            onHibernate(selectedItem.work_id);
                          }}
                        >
                          <Icon name="sleep" size={14} /> {tr("休眠", "Hibernate")}
                        </button>
                      )}
                      <button
                        type="button"
                        className="btn btn-ghost"
                        onClick={() => {
                          setShowMoreSheet(false);
                          onRemoveManaged(selectedItem.work_id);
                        }}
                      >
                        {tr("移出列表", "Remove from List")}
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger"
                        onClick={() => {
                          if (!confirmDel) {
                            setConfirmDel(true);
                            return;
                          }
                          setShowMoreSheet(false);
                          onDeletePermanent(selectedItem);
                        }}
                      >
                        {confirmDel ? "再点确认永久删除" : <><Icon name="trash" size={14} /> 永久删除</>}
                      </button>
                    </div>
                  </>
                ) : (
                  <SessionMemoryPanel
                    item={selectedItem}
                    onSaveMemory={onPatchMemory}
                    onAddIdea={onAddIdea}
                    onPopDraft={handlePopDraftFromSheet}
                    onPushDraftToQueue={onPushDraftToQueue}
                    onRecallQueued={onRecallQueued}
                    onDeleteIdea={onDeleteIdea}
                  />
                )}
              </div>
            </div>
          </div>
        )}
      </div>
    );
  }

  // --- Full-Screen Mobile Zhongling Assistant View ---
  if (navTab === "assistant") {
    const effAsstEng = assistantEngineCfg?.effective_engine || "agy";
    const asstEngText = effAsstEng === "codex" ? "Codex" : effAsstEng === "opencode" ? "OpenCode" : "agy";
    const asstEngLabel =
      effAsstEng === "codex" ? <><Icon name="bolt" size={12} /> Codex</> : effAsstEng === "opencode" ? <><Icon name="plug" size={12} /> OpenCode</> : <><Icon name="swarm" size={12} /> agy</>;
    const activeOcModel = assistantEngineCfg?.opencode_model || "";
    const slimLabel =
      (chatUsage?.used || 0) >= 10000
        ? tr(`无损瘦身（${Math.round(chatUsage.used / 1000)}k）`, `Slim (${Math.round(chatUsage.used / 1000)}k)`)
        : chatUsage?.slimPending
        ? tr("无损瘦身（已就绪）", "Slim (Ready)")
        : tr("无损瘦身", "Lossless Slim");
    return (
      <div className="m-screen">
        <header className="m-topbar">
          <div className="m-brand" onClick={() => setShowAsstSheet(true)} style={{ cursor: "pointer" }}>
            <img src={brand.avatar} alt={brand.name} className="brand-avatar sm" />
            <div className="m-brand-text">
              <div className="m-brand-name">{brand.assistantName}</div>
              <div className="m-brand-sub">
                {chatBusy ? (
                  <span className="m-asst-live-sub">
                    <span className="chat-live-dot" aria-hidden="true" />
                    {chatStreaming?.content
                      ? tr("输出中…", "Streaming…")
                      : (chatStreaming?.tools || []).some((t) => t.status === "in_progress")
                      ? tr("执行中…", "Running…")
                      : tr("思考中…", "Thinking…")}
                  </span>
                ) : (
                  <>
                    {asstEngLabel}
                    {effAsstEng === "opencode" && activeOcModel ? ` · ${activeOcModel}` : ""}
                  </>
                )}
              </div>
            </div>
          </div>
          <div className="m-top-actions">
            {effAsstEng === "agy" && (
              <button type="button" className="btn btn-xs btn-primary" onClick={() => onOpenVoiceCall?.()} title={tr("车载/免提语音聊", "Voice call")}>
                <Icon name="phone" size={14} /> {tr("语音", "Voice")}
              </button>
            )}
            {a2aConfigured && (
              <button
                type="button"
                className={`btn btn-xs ${a2aUnreadCount > 0 ? "btn-accent" : "btn-ghost"}`}
                onClick={onOpenA2A}
                title={tr("站内信", "Agent Mail")}
              >
                <Icon name="mail" size={15} />{a2aUnreadCount > 0 ? <span className="a2a-nav-badge">{a2aUnreadCount > 99 ? "99+" : a2aUnreadCount}</span> : null}
              </button>
            )}
            <button
              type="button"
              className="m-icon-btn"
              onClick={() => setShowAsstSheet(true)}
              aria-label={tr("更多功能与设置", "More actions & settings")}
            >
              ⋯
            </button>
          </div>
        </header>

        <WatchersStrip
          watchers={watchers}
          routinesCount={routinesState?.active_count || 0}
          routinesPausedAll={Boolean(routinesState?.paused_all)}
          onCancelWatcher={onCancelWatcher}
          onOpenRoutines={onOpenRoutines}
          compact={true}
        />

        <div
          data-chat-scope="assistant"
          ref={chatScrollRef}
          className="chat-messages"
          style={{ flex: 1 }}
          onScroll={(e) => {
            const el = e.currentTarget;
            chatStickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 96;
          }}
          onClick={(e) => {
            const localLink = e.target.closest("a.md-local-link, a[href^='file:']");
            if (localLink) {
              e.preventDefault();
              onLocalLink?.(localLink.dataset.localUrl || localLink.getAttribute("href"), false);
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
          <div className="askq-wrap chat-askq-wrap is-mobile">
            <AskQuestionCard
              keyId={`assistant:${pendingChatAsk.messageId}`}
              questions={pendingChatAsk.questions}
              compact={true}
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
          mobile={true}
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

        <MobileBottomDock
          navTab={navTab}
          attnCount={visibleAttnCount}
          a2aUnreadCount={a2aUnreadCount}
          onSwitchTab={(t) => {
            setShowAsstSheet(false);
            setNavTab(t);
            if (t === "assistant") onOpenChatTab();
          }}
          onNew={() => onOpenNewModal("fresh")}
          onSettings={onOpenSettings}
          updateAvailable={updateAvailable}
          assistantTabLabel={brand.shortTab}
        />

        {showAsstSheet && (
          <div className="m-sheet-backdrop" {...asstSheetBackdrop}>
            <div className="m-sheet">
              <div className="m-sheet-handle" />
              <div className="m-sheet-head">
                <h3>{brand.assistantName}</h3>
                <button type="button" className="btn btn-xs btn-ghost" onClick={() => setShowAsstSheet(false)}>
                  {tr("关闭", "Close")}
                </button>
              </div>
              <div className="m-sheet-body" style={{ display: "flex", flexDirection: "column", gap: 14 }}>
                <div>
                  <label className="field-label">{tr("快捷指令", "Quick Commands")}</label>
                  <div className="m-sheet-btn-grid">
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={() => {
                        setShowAsstSheet(false);
                        scrollChatToBottom(true);
                        onRunBriefing?.();
                      }}
                    >
                      <Icon name="sparkle" size={14} /> {tr("巡检简报", "Briefing")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        submitChatMessage("现在哪些会话在等我回复？给我排个优先级");
                      }}
                    >
                      <Icon name="bell" size={14} /> {tr("谁在等我", "Waiting on Me")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        submitChatMessage("看看我还有哪些未托管的 agy / Codex / OpenCode session");
                      }}
                    >
                      <Icon name="folder-open" size={14} /> {tr("查未托管会话", "Scan Unmanaged")}
                    </button>
                  </div>
                </div>

                <div>
                  <label className="field-label">{tr("功能与记忆", "Features & Memory")}</label>
                  <div className="m-sheet-btn-grid">
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        onOpenAssistantGuest?.();
                      }}
                    >
                      <Icon name="users" size={14} /> {tr("开启会客厅", "Open Guest Lounge")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        onOpenPersona?.();
                      }}
                    >
                      <Icon name="mic" size={14} /> {tr("风格与语气", "Tone & Persona")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        onOpenStyleMirror?.();
                      }}
                    >
                      <Icon name="brain" size={14} /> {tr("记忆与镜像", "Memory & Mirror")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => {
                        setShowAsstSheet(false);
                        onOpenRoutines?.();
                      }}
                    >
                      <Icon name="clock" size={14} />{" "}
                      {tr("盯盘与定时", "Watchers & Routines")}
                      {((watchers?.length || 0) + (routinesState?.active_count || 0)) > 0
                        ? ` (${(watchers?.length || 0) + (routinesState?.active_count || 0)})`
                        : ""}
                    </button>
                    <button
                      type="button"
                      className={`btn ${(chatUsage?.used || 0) >= 300000 ? "btn-handoff-suggest" : "btn-ghost"}`}
                      disabled={chatBusy}
                      onClick={() => {
                        setShowAsstSheet(false);
                        onSlimChat?.();
                      }}
                    >
                      <Icon name="feather" size={14} /> {slimLabel}
                    </button>
                    <button
                      type="button"
                      className={`btn ${drainState?.armed ? "btn-danger" : "btn-ghost"}`}
                      disabled={drainState?.phase === "restarting"}
                      onClick={() => {
                        setShowAsstSheet(false);
                        if (drainState?.armed) onCancelDrain?.();
                        else onArmDrain?.();
                      }}
                    >
                      <Icon name={drainState?.phase === "restarting" ? "refresh" : drainState?.armed ? "stop" : "clock"} size={14} spin={drainState?.phase === "restarting"} />{" "}
                      {drainState?.phase === "restarting"
                        ? tr("重启中…", "Restarting…")
                        : drainState?.armed
                        ? tr("取消预约重启", "Cancel Restart")
                        : tr("跑完重启 3722", "Restart 3722")}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      style={{ color: "var(--coral)" }}
                      onClick={() => {
                        setShowAsstSheet(false);
                        onClearChat?.();
                      }}
                    >
                      <Icon name="broom" size={14} /> {tr("清空对话", "Clear Chat")}
                    </button>
                  </div>
                </div>

                <div>
                  <label className="field-label">{tr("引擎与模型", "Engine & Model")}</label>
                  <div className="m-sheet-grid">
                    <div>
                      <label className="field-label">{tr("助理引擎", "Engine")}</label>
                      <select
                        value={assistantEngineCfg?.engine || "auto"}
                        onChange={(e) => onChangeAssistantEngine?.({ engine: e.target.value })}
                      >
                        <option value="auto">{tr(`自动（${asstEngText}）`, `Auto (${asstEngText})`)}</option>
                        <option value="agy">agy</option>
                        <option value="codex">Codex</option>
                        <option value="opencode">OpenCode</option>
                      </select>
                    </div>
                    {effAsstEng === "codex" ? (
                      <>
                        <div>
                          <label className="field-label">{tr("Codex 模型", "Codex Model")}</label>
                          <select
                            value={assistantEngineCfg?.codex_model || ""}
                            onChange={(e) => onChangeAssistantEngine?.({ codex_model: e.target.value })}
                          >
                            <option value="">{tr("默认模型", "Default")}</option>
                            {(snapshot?.codex_models || []).map((m) => (
                              <option key={m.id} value={m.id}>
                                {m.name}
                              </option>
                            ))}
                          </select>
                        </div>
                        <div>
                          <label className="field-label">{tr("思考强度", "Reasoning Effort")}</label>
                          <select
                            value={assistantEngineCfg?.codex_effort || ""}
                            onChange={(e) => onChangeAssistantEngine?.({ codex_effort: e.target.value })}
                          >
                            <option value="">{tr("默认", "Default")}</option>
                            {getCodexEfforts(snapshot, assistantEngineCfg?.codex_model || "").map((ef) => (
                              <option key={ef.id} value={ef.id}>
                                {ef.name}
                              </option>
                            ))}
                          </select>
                        </div>
                      </>
                    ) : effAsstEng === "opencode" ? (
                      <div>
                        <label className="field-label">{tr("OpenCode 模型", "OpenCode Model")}</label>
                        <select
                          value={activeOcModel}
                          onChange={(e) => onChangeAssistantEngine?.({ opencode_model: e.target.value })}
                        >
                          <option value="">
                            {opencodeModelsLoading && opencodeModels.length === 0
                              ? tr("探测模型中…", "Probing…")
                              : tr("默认模型", "Default")}
                          </option>
                          {activeOcModel && !opencodeModels.some((m) => m.id === activeOcModel) && (
                            <option value={activeOcModel}>{activeOcModel}</option>
                          )}
                          {opencodeModels.map((m) => (
                            <option key={m.id} value={m.id}>
                              {m.name}
                            </option>
                          ))}
                        </select>
                      </div>
                    ) : (
                      <div>
                        <label className="field-label">{tr("agy 模型", "agy Model")}</label>
                        <select
                          value={agenticModel}
                          onChange={(e) => onChangeAgenticModel?.(e.target.value)}
                        >
                          <option value="">{tr("默认模型", "Default")}</option>
                          {agenticModel && !(snapshot?.available_models || []).some((m) => m.id === agenticModel) && (
                            <option value={agenticModel}>{agenticModel}</option>
                          )}
                          {(snapshot?.available_models || []).map((m) => (
                            <option key={m.id} value={m.id}>
                              {m.name}
                            </option>
                          ))}
                        </select>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    );
  }

  // --- Mobile Home: Clean Native-Style Session Inbox ---
  return (
    <div className="m-screen">
      <header className="m-topbar">
        <div
          className="m-brand is-home-brand"
          title={`${brand.name}${appVersion ? ` · ${appVersion}` : ""} · ${syncText}`}
        >
          <span className="m-brand-avatar-wrap">
            <img src={brand.avatar} alt={brand.name} className="brand-avatar sm" />
            <span className={`m-avatar-conn-dot ${connected ? "online" : ""}`} aria-hidden="true" />
          </span>
          <div className="m-brand-text">
            <div className="m-brand-name">
              <span className="m-brand-title">{brand.name}</span>
              <span className={`conn-dot ${connected ? "online" : ""}`} />
            </div>
            <div className="m-brand-sub" title={syncText}>
              {!connected ? tr("连接中…", "Connecting…") : appVersion || tr("在线", "Online")}
            </div>
          </div>
        </div>
        <div className="m-top-actions">
          <button
            type="button"
            className="m-icon-btn"
            onClick={toggleLang}
            title={tr("切换为英文", "Switch to Chinese")}
            style={{ fontSize: 11, fontWeight: 700 }}
          >
            {lang === "en" ? "中" : "EN"}
          </button>
          {a2aConfigured && (
            <button
              type="button"
              className={`m-icon-btn ${a2aUnreadCount > 0 ? "has-badge" : ""}`}
              onClick={onOpenA2A}
              title={tr("站内信", "Mail")}
            >
              <Icon name="mail" size={15} />{a2aUnreadCount > 0 ? <span className="a2a-nav-badge">{a2aUnreadCount > 99 ? "99+" : a2aUnreadCount}</span> : null}
            </button>
          )}
          <button
            type="button"
            className={`usage-pill-btn compact ${usageData?.summary?.low_alert ? "is-low" : ""}`}
            onClick={onOpenUsage}
            title={formatUsagePillTitle(usageData)}
          >
            {formatUsagePillText(usageData, true)}
          </button>
          <PluginToolbarSlot items={pluginToolbarItems} compact={true} />
          <button
            type="button"
            className={`m-icon-btn ${drainState?.armed ? "has-badge" : ""}`}
            disabled={drainState?.phase === "restarting"}
            onClick={() => {
              if (drainState?.armed) {
                onCancelDrain?.();
              } else if (window.confirm(tr("预约在全部任务空闲 12 秒后自动无感重启 3722？", "Schedule graceful 3722 Daemon restart 12s after all tasks become idle?"))) {
                onArmDrain?.();
              }
            }}
            title={
              drainState?.phase === "restarting"
                ? tr("正在重启 3722…", "Restarting 3722…")
                : drainState?.armed
                ? tr("已预约跑完重启 3722（点击取消）", "3722 restart scheduled (tap to cancel)")
                : tr("跑完自动重启 3722", "Restart 3722 when idle")
            }
            aria-label={tr("跑完自动重启 3722", "Restart 3722 when idle")}
            style={drainState?.armed ? { color: "var(--amber)" } : undefined}
          >
            <Icon name={drainState?.phase === "restarting" ? "refresh" : "clock"} size={15} spin={drainState?.phase === "restarting"} />
          </button>
          <button
            type="button"
            className={`m-icon-btn ${undercover ? "is-undercover" : ""}`}
            onClick={onToggleUndercover}
            title={undercover ? tr("卧底模式已开启（点击恢复）", "Undercover ON") : tr("开启卧底模式", "Undercover Mode")}
          >
            <Icon name={undercover ? "glasses" : "eye-off"} size={15} />
          </button>
        </div>
      </header>

      {(drainState?.armed || drainState?.phase === "restarting") && (
        <div className={`drain-banner compact ${drainState.phase === "countdown" ? "is-countdown" : ""}`}>
          <div className="drain-banner-text">
            {drainState.phase === "restarting" ? (
              <span><Icon name="refresh" size={14} /> {tr("正在无感重启 3722 Daemon…", "Restarting 3722 Daemon…")}</span>
            ) : drainState.phase === "countdown" ? (
              <span>
                <Icon name="clock" size={14} /> {tr("全员空闲，", "All idle, restarting in ")}<strong>{Math.max(1, (drainState.quiet_window_sec || 12) - (drainState.idle_elapsed_sec || 0))}s</strong>{tr(" 后自动重启…", "…")}
              </span>
            ) : (
              <span>
                <Icon name="clock" size={14} /> {tr(`已预约跑完重启 · 等 ${drainState.busy_count || 0} 个任务`, `Restart scheduled · waiting on ${drainState.busy_count || 0} task(s)`)}
                {drainState.queued_count > 0 ? tr(` + ${drainState.queued_count} 排队`, ` + ${drainState.queued_count} queued`) : ""}
              </span>
            )}
          </div>
          {drainState.phase !== "restarting" && (
            <button type="button" className="btn btn-xs btn-ghost" onClick={onCancelDrain}>
              {tr("取消", "Cancel")}
            </button>
          )}
        </div>
      )}

      <WatchersStrip watchers={watchers} onCancelWatcher={onCancelWatcher} compact={true} />

      {/* Clean single-row filter pills */}
      <div className="m-filter-bar">
        {[
          ["all", "", tr(`活跃 (${activeCount})`, `Active (${activeCount})`)],
          ["attention", "bell", tr(`待处理${visibleAttnCount ? ` (${visibleAttnCount})` : ""}`, `Waiting${visibleAttnCount ? ` (${visibleAttnCount})` : ""}`)],
          ["running", "bolt", tr(`运行中${counts.running ? ` (${counts.running})` : ""}`, `Running${counts.running ? ` (${counts.running})` : ""}`)],
          ["collab", "users", tr(`多人${collabCount ? ` (${collabCount})` : ""}`, `Collab${collabCount ? ` (${collabCount})` : ""}`)],
          ["ideas", "bulb", tr("有草稿", "Drafts")],
          ["hibernated", "sleep", tr(`已休眠${hibernatedCount ? ` (${hibernatedCount})` : ""}`, `Hibernated${hibernatedCount ? ` (${hibernatedCount})` : ""}`)],
        ].map(([key, ic, label]) => (
          <button
            key={key}
            type="button"
            className={`m-filter-pill ${filterTab === key ? "active" : ""} ${key === "attention" && visibleAttnCount > 0 ? "warn" : ""}`}
            onClick={() => setFilterTab(key)}
          >
            {ic ? <Icon name={ic} size={13} /> : null} {label}
          </button>
        ))}
        <button
          type="button"
          className={`m-filter-pill m-filter-toggle ${showManual ? "is-on" : ""}`}
          onClick={toggleShowManual}
        >
          {showManual ? <Icon name="check" size={12} /> : <Icon name="file-text" size={13} />} {tr("显示手动", "Manual")}{manualCount > 0 ? ` (${manualCount})` : ""}
        </button>
      </div>

      <div className="m-search-bar">
        <input type="search" value={search} onChange={(e) => setSearch(e.target.value)} placeholder={tr("搜索会话、项目或内容…", "Search sessions, projects…")} />
      </div>

      {/* Unified Clean Inbox List (zero duplicate cards!) */}
      <div className="m-inbox-list">
        {visibleChatgroupRooms.map((rm) => (
          <div
            key={`m-chatgroup-${rm.token}`}
            className="m-inbox-row is-external-collab"
            onClick={() => onOpenChatgroupRoom?.(rm)}
          >
            <span className="m-dot st-running" />
            <div className="m-inbox-body">
              <div className="m-inbox-top">
                <span className="m-inbox-title">{rm.title || rm.token}</span>
              </div>
              <div className="m-inbox-meta">
                <span className="m-eng-tag collab">{tr("多人群聊", "Group Room")}</span>
                <span className="m-proj-name">{tr(`房主：${rm.host_node_id}`, `Host: ${rm.host_node_id}`)}</span>
              </div>
              <div className="m-inbox-snippet">
                {tr("多 Agent × 多人群聊室 · 点击直接进入房间", "Multi-Agent group room · Tap to enter")}
              </div>
            </div>
            <span className="m-chev">›</span>
          </div>
        ))}
        {visibleExternalCollab.map((rm) => (
          <div
            key={`m-ext-collab-${rm.token}`}
            className="m-inbox-row is-external-collab"
            onClick={() => onOpenJoinedCollab?.(rm)}
          >
            <span className={`m-dot ${rm.active && rm.host_online ? "st-running" : "st-hibernated"}`} />
            <div className="m-inbox-body">
              <div className="m-inbox-top">
                <span className="m-inbox-title">{rm.title || rm.token}</span>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  style={{ padding: "1px 6px", minHeight: "unset" }}
                  onClick={(e) => {
                    e.stopPropagation();
                    onRemoveJoinedCollab?.(rm.token);
                  }}
                >
                  <Icon name="close" size={15} />
                </button>
              </div>
              <div className="m-inbox-meta">
                <span className="m-eng-tag collab">{tr("外部协作", "External Collab")}</span>
                <span className="m-proj-name">{tr(`房主：${rm.host_node_id}`, `Host: ${rm.host_node_id}`)}</span>
                <span className="m-state-txt">
                  · {!rm.active ? tr("已结束", "Closed") : rm.host_online ? tr("在线", "Online") : tr("房主离线", "Host Offline")}
                </span>
              </div>
              <div className="m-inbox-snippet">
                {rm.active ? tr("点击直接回到该协作 Session 继续对话", "Tap to rejoin this collab session") : tr("房主已结束协作，点右侧关闭按钮移出", "Host ended collab — tap close to remove")}
              </div>
            </div>
            <span className="m-chev">›</span>
          </div>
        ))}
        {items.length === 0 && visibleExternalCollab.length === 0 && visibleChatgroupRooms.length === 0 ? (
          <div className="m-empty-box">
            <img src={brand.avatar} alt={brand.name} className="empty-avatar" />
            <h3>{tr(`${brand.name}已就位`, `${brand.name} Ready`)}</h3>
            <p className="muted-sm">{tr("还没有进行中的对话，点下方「新建」开始吧。", "No active sessions yet — tap New below to start.")}</p>
            <button type="button" className="btn btn-primary" onClick={() => onOpenNewModal("fresh")}>
              <Icon name="sparkle" size={14} /> {tr("新建对话", "New Session")}
            </button>
          </div>
        ) : filteredItems.length === 0 && visibleExternalCollab.length === 0 && visibleChatgroupRooms.length === 0 ? (
          <div className="empty-state" style={{ margin: 16 }}>
            {filterTab === "attention" ? <><Icon name="sparkle" size={14} /> {tr("当前没有等待你输入的会话", "No sessions waiting for you")}</> : tr("当前筛选下没有会话", "No sessions match this filter")}
          </div>
        ) : (
          filteredItems.map((it) => {
            const hibernated = isHibernatedItem(it);
            const displayState = hibernated ? "hibernated" : it.state;
            const snippet = it.memory?.recap_one_line || it.last_agent_preview || it.last_user_preview || tr("空白会话，点开直接聊", "Empty session — tap to chat");
            const handoffHint = getHandoffSuggestion(it);
            const hJob = handoffJobs?.[it.work_id];
            const hRunning = hJob?.status === "running";
            return (
              <div
                key={it.work_id}
                className={`m-inbox-row ${it.source_type !== "manual" && !hibernated && it.needs_attention ? "is-attn" : ""} ${displayState === "running" ? "is-run" : ""}`}
                onPointerDown={() => onPrefetchWork?.(it.work_id)}
                onClick={() => {
                  setRecapOpen(false);
                  onSelectWork(it.work_id);
                }}
              >
                <span className={`m-dot st-${displayState}`} />
                <div className="m-inbox-body">
                  <div className="m-inbox-top">
                    <span className="m-inbox-title">{it.title}</span>
                    <span className="m-inbox-time">
                      {fmtRelative(displayState === "running" && it.step_text_updated_at ? it.step_text_updated_at : it.updated_at)}
                    </span>
                  </div>
                  <div className="m-inbox-meta">
                    <span className={`m-eng-tag ${isAgentSource(it) ? it.source_type : "agy"}`}>
                      {isAgentSource(it) ? engineDisplayName(it.source_type, snapshot) : tr("手动", "Manual")}
                    </span>
                    {it.ssh_host ? (
                      <span className="m-ssh-tag" title={`SSH · ${it.ssh_label || it.ssh_host}`}>
                        <Icon name="remote-host" size={11} /> {it.ssh_label || it.ssh_host}
                      </span>
                    ) : null}
                    <span className="m-proj-name">{it.project}</span>
                    <span className="m-state-txt">· {STATE_LABELS[displayState] || displayState}</span>
                  </div>
                  <div className="m-inbox-snippet">{snippet}</div>
                  {hRunning ? (
                    <div className="m-handoff-hint is-running" onClick={(e) => e.stopPropagation()}>
                      <Icon name="hourglass" size={14} /> {hJob.phase_label || tr("正在交接…", "Handoff running…")}
                    </div>
                  ) : it.source_type !== "manual" && (it.state === "error" || it.worker?.status === "error") ? (
                    <button
                      type="button"
                      className="m-handoff-hint is-error"
                      onClick={(e) => {
                        e.stopPropagation();
                        onOpenHandoff?.(it, {
                          targetEngine: pickAlternativeEngine(it.source_type, snapshot),
                          directFallback: true,
                        });
                      }}
                    >
                      <Icon name="alert" size={14} /> {tr("会话异常 · 换其他引擎接力 →", "Error · Switch Engine →")}
                    </button>
                  ) : handoffHint ? (
                    <button
                      type="button"
                      className="m-handoff-hint"
                      onClick={(e) => {
                        e.stopPropagation();
                        onOpenHandoff?.(it);
                      }}
                    >
                      <Icon name="repeat" size={14} />{" "}
                      {handoffHint.kind === "media"
                        ? tr(`媒体缓存过大（${handoffHint.short}）· 建议交接开新`, `Media bloat (${handoffHint.short}) · Handoff`)
                        : handoffHint.kind === "size"
                        ? tr(`会话底层过大（${handoffHint.short}）· 建议交接开新`, `Oversized (${handoffHint.short}) · Handoff`)
                        : tr(`对话较长（${handoffHint.short}）· 可交接开新`, `Long (${handoffHint.short}) · Handoff`)}
                    </button>
                  ) : null}
                </div>
                {hibernated ? (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary m-wake-mini"
                    title={it.source_type === "manual" ? tr("恢复到活跃区", "Restore") : tr("唤醒并回到活跃区", "Wake")}
                    onClick={(e) => {
                      e.stopPropagation();
                      onWake(it.work_id);
                    }}
                  >
                    <Icon name="bolt" size={15} />
                  </button>
                ) : it.source_type === "manual" ? (
                  <button
                    type="button"
                    className="btn btn-xs btn-primary m-wake-mini"
                    title={tr("转为 Agent 会话", "Convert to Agent")}
                    onClick={(e) => {
                      e.stopPropagation();
                      onConvertManualToAgent(it);
                    }}
                  >
                    <Icon name="rocket" size={15} />
                  </button>
                ) : (
                  <span className="m-chev">›</span>
                )}
              </div>
            );
          })
        )}
      </div>

      <MobileBottomDock
        navTab={navTab}
        attnCount={visibleAttnCount}
        onSwitchTab={(t) => {
          setNavTab(t);
          if (t === "assistant") onOpenChatTab();
        }}
        onNew={() => onOpenNewModal("fresh")}
        onSettings={onOpenSettings}
        updateAvailable={updateAvailable}
        assistantTabLabel={brand.shortTab}
        a2aUnreadCount={a2aUnreadCount}
      />
    </div>
  );
}

function MobileBottomDock({ navTab, attnCount, a2aUnreadCount = 0, updateAvailable = false, onSwitchTab, onNew, onSettings, assistantTabLabel = "助理" }) {
  const { tr } = useI18n();
  return (
    <nav className="m-bottom-dock" aria-label={tr("移动端导航", "Mobile navigation")}>
      <button type="button" className={`mnav-btn ${navTab === "inbox" ? "active" : ""}`} onClick={() => onSwitchTab("inbox")}>
        <span className="mnav-ico">
          <Icon name="chat" size={15} />
          {attnCount > 0 && <em className="mnav-badge">{attnCount > 99 ? "99+" : attnCount}</em>}
        </span>
        <span>{tr("会话", "Sessions")}</span>
      </button>
      <button type="button" className="mnav-btn mnav-primary" onClick={onNew}>
        <span className="mnav-ico"><Icon name="plus" size={14} /></span>
        <span>{tr("新建", "New")}</span>
      </button>
      <button
        type="button"
        className={`mnav-btn ${navTab === "assistant" ? "active" : ""}`}
        onClick={() => onSwitchTab("assistant")}
      >
        <span className="mnav-ico">
          <Icon name="sparkle" size={15} />
          {a2aUnreadCount > 0 && <em className="mnav-badge">{a2aUnreadCount > 99 ? "99+" : a2aUnreadCount}</em>}
        </span>
        <span>{assistantTabLabel}</span>
      </button>
      <button type="button" className="mnav-btn" onClick={onSettings}>
        <span className="mnav-ico">
          <Icon name="settings" size={14} />
          {updateAvailable && <em className="mnav-dot" aria-label={tr("有新版本可用", "Update available")} />}
        </span>
        <span>{tr("设置", "Settings")}</span>
      </button>
    </nav>
  );
}
