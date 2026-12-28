import React, { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { api } from "../api";
import { useI18n } from "../i18n";
import { Icon } from "./Icons";

// Live snapshots shorten progress entries to 800 Unicode characters.
const PROGRESS_LIMIT = 800;

export function ActivityText({
  className, label, text, workId, toolId, messageId, icon = "bolt", partial = false,
}) {
  const { tr } = useI18n();
  const [open, setOpen] = useState(false);
  const [detail, setDetail] = useState(null);
  const contentId = useId();
  const box = useRef(null);
  const base = `/api/managed/${encodeURIComponent(workId)}`;
  const capped = messageId && text.length >= PROGRESS_LIMIT &&
    Array.from(text).length === PROGRESS_LIMIT;
  const needsDetail = workId && (toolId || capped);

  // Fetch only after expanding. Do not apply an old reply to a newer activity.
  useEffect(() => {
    if (!open || !needsDetail) return;
    const controller = new AbortController();
    const options = { signal: controller.signal, cache: "no-store" };

    async function load() {
      if (toolId) {
        const query = new URLSearchParams({ tool_id: toolId });
        const data = await api(`${base}/tool-detail?${query}`, options);
        return data.text;
      }

      // A new segment may have arrived while the request was in flight.
      const data = await api(`${base}/messages?limit=1`, options);
      const message = data.messages?.find((m) => m.id === messageId);
      const segments = message?.progress_logs || [];
      return [...segments].reverse().find((part) => part.startsWith(text));
    }

    load().then((full) => {
      if (!controller.signal.aborted) setDetail({ full });
    }).catch(() => {
      if (!controller.signal.aborted) setDetail({ full: null });
    });
    return () => controller.abort();
  }, [open, needsDetail, base, toolId, messageId, text]);

  // Keep the expanded content in view inside the scrolling conversation.
  useLayoutEffect(() => {
    if (open) box.current?.scrollIntoView({ block: "nearest" });
  }, [open, detail]);

  const loading = needsDetail && !detail;
  const failed = needsDetail && detail && !detail.full;
  const action = open ? tr("收起", "Collapse") : tr("展开", "Expand");
  return (
    <div ref={box} className={`activity-text ${className}`}>
      <button
        type="button"
        className="activity-toggle"
        aria-expanded={open}
        aria-controls={contentId}
        aria-label={`${action} ${label}`}
        onClick={() => {
          setDetail(null);
          setOpen(!open);
        }}
      >
        <Icon name={icon} size={13} />
        <span className="activity-preview">
          {label}{!open && <>{tr("：", ": ")}{text}</>}
        </span>
        <span className="activity-action">{action}</span>
      </button>
      <div id={contentId} hidden={!open} className="activity-body" tabIndex={0}>
        {open && (detail?.full || text)}
        {open && loading && <span role="status">{tr("正在加载全文…", "Loading…")}</span>}
        {open && failed && <span role="status">{tr("全文暂不可用，请收起后重试", "Full text unavailable. Collapse and retry.")}</span>}
        {open && partial && <span role="status">{tr("旧版后台仅提供命令摘要", "The older daemon only supplies a preview.")}</span>}
      </div>
    </div>
  );
}
