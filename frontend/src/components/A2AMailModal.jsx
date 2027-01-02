import React, { useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "./Icons";
import { api, apiConditional, appUrl, fmtRelative, getBrandAssets } from "../api";
import { useBackdropClose } from "../hooks/useBackdropClose";
import { useIsMobile } from "../hooks/useMediaQuery";
import { tr as trStatic, useI18n } from "../i18n";
import { renderMarkdown } from "../markdown";

const MODE_LABELS = {
  manual: { zh: "先审后发（默认）", en: "Review First (Default)" },
  auto_readonly: { zh: "允许自动回复", en: "Allow Auto-Reply" },
  blocked: { zh: "拉黑拒收", en: "Blocked" },
};

const KIND_LABELS = {
  request: { zh: "请求", en: "Request" },
  reply: { zh: "回复", en: "Reply" },
  notify: { zh: "通知", en: "Notify" },
  ack: { zh: "回执", en: "Ack" },
  error: { zh: "错误", en: "Error" },
};

const STATUS_BADGE_LABELS = {
  need_human: { zh: "需人工确认", en: "Needs Approval" },
  deferred: { zh: "延后处理", en: "Deferred" },
  declined: { zh: "已婉拒", en: "Declined" },
};

const ACTIVITY_META = {
  auto_replied: { icon: "bolt", zh: "自动回复", en: "Auto-Replied", color: "var(--jade)" },
  auto_superseded: { icon: "ban", zh: "已取消自动回复", en: "Auto-Reply Cancelled", color: "var(--text-muted)" },
  policy_held: { icon: "shield", zh: "放行拦截", en: "Held by Policy", color: "var(--coral)" },
  handoff: { icon: "sparkle", zh: "转交助理", en: "Handed Off", color: "var(--indigo)" },
  sent: { icon: "upload", zh: "已发邮件", en: "Sent", color: "var(--amber)" },
  drafted: { icon: "file-text", zh: "助理拟稿", en: "Drafted", color: "var(--indigo)" },
  received: { icon: "download", zh: "收到来信", en: "Received", color: "var(--text)" },
  blocked: { icon: "ban", zh: "已拦截", en: "Blocked", color: "var(--text-muted)" },
  cleanup: { icon: "trash", zh: "清理存储", en: "Cleaned Up", color: "var(--text-muted)" },
  error: { icon: "alert", zh: "异常", en: "Error", color: "var(--coral)" },
};

const ALLOW_RULE_PRESETS = [
  {
    key: "greet",
    labelZh: "仅问候与确认收到",
    labelEn: "Greetings & Ack Only",
    textZh: "仅允许礼貌打招呼和确认收到；其他所有具体问题、邀约、询问进展一律拦截转我处理。",
    textEn:
      "Only allow polite greetings and acknowledgments; hold all specific questions, invitations, or progress inquiries for my review.",
  },
  {
    key: "public",
    labelZh: "仅同步公开进度",
    labelEn: "Public Progress Only",
    textZh:
      "仅允许讨论或同步一般性项目公开进度与技术问答；严禁透露隐私、密钥、文件路径、客户信息或替我承诺时间。",
    textEn:
      "Only allow discussing general public project progress and technical Q&A; never disclose private info, keys, file paths, client data, or make schedule commitments.",
  },
  {
    key: "own_nodes",
    labelZh: "本人多机协作",
    labelEn: "My Own Nodes",
    textZh:
      "这是我自己的另一台机器，允许同步任务状态与普通汇报；严禁执行危险操作、修改代码或泄露凭据。",
    textEn:
      "This is another machine of mine; allow syncing task status and routine reports, but never run dangerous commands, edit code, or leak credentials.",
  },
];

const ACTOR_LABELS = {
  auto_assistant: { icon: "bolt", zh: "助理自动执行", en: "Auto-Assistant" },
  assistant_ctl: { icon: "sparkle", zh: "助理代发", en: "Assistant Sent" },
  user: { icon: "user", zh: "用户指示", en: "Owner Instruction" },
  peer: { icon: "mail", zh: "对方助理来信", en: "Peer Assistant" },
  system: { icon: "settings", zh: "协议系统", en: "Protocol System" },
};

const MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024;
const MAX_ATTACHMENTS_PER_MAIL = 5;

const SECOND_LEVEL_TLDS = new Set([
  "com.cn",
  "net.cn",
  "org.cn",
  "gov.cn",
  "edu.cn",
  "co.uk",
  "org.uk",
  "ac.uk",
  "co.jp",
  "ne.jp",
  "or.jp",
  "com.hk",
  "com.tw",
  "com.au",
  "com.sg",
]);

function toApexDomain(host) {
  const clean = String(host || "")
    .trim()
    .toLowerCase()
    .replace(/:\d+$/, "");
  if (!clean) return "";
  if (/^\d{1,3}(\.\d{1,3}){3}$/.test(clean) || clean.includes(":") || !clean.includes(".")) {
    return clean;
  }
  const parts = clean.split(".").filter(Boolean);
  if (parts.length <= 2) return clean;
  const last2 = parts.slice(-2).join(".");
  if (SECOND_LEVEL_TLDS.has(last2) && parts.length >= 3) {
    return parts.slice(-3).join(".");
  }
  return last2;
}

function formatDisplayAddress(addr) {
  const s = String(addr || "").trim();
  if (!s) return "";
  const at = s.indexOf("@");
  if (at <= 0) return s;
  const user = s.slice(0, at).trim();
  const host = toApexDomain(s.slice(at + 1));
  return host ? `${user}@${host}` : user;
}

function getRelayApexDomain(relayUrl) {
  const raw = String(relayUrl || "").trim();
  if (!raw) return "";
  try {
    return toApexDomain(new URL(raw).hostname);
  } catch (_) {
    return toApexDomain(raw);
  }
}

function pickContactSendTarget(contact) {
  const nodeId = String(contact?.node_id || "").trim();
  const displayAddr = formatDisplayAddress(contact?.address || nodeId);
  return displayAddr || nodeId;
}

function shortPeerName(addr) {
  const s = String(addr || "").trim();
  return s.split("@")[0] || s || trStatic("外部节点", "External Node");
}

function fmtBytes(n) {
  const num = Number(n || 0);
  if (num < 1024) return `${num} B`;
  if (num < 1024 * 1024) return `${(num / 1024).toFixed(1)} KB`;
  return `${(num / (1024 * 1024)).toFixed(1)} MB`;
}

function isImageMime(mime) {
  return /^image\/(png|jpeg|jpg|webp|gif)$/i.test(String(mime || ""));
}

const PREVIEWABLE_EXT_RE = /\.(exr|hdr|pfm|png|jpe?g|webp|bmp|gif|tiff?|svg|pdf|html?|mp4|webm|mov|m4v|txt|log|md|markdown|json|jsonl|csv|tsv|ya?ml|toml|ini|cfg|py|jsx?|tsx?|css|c|cc|cpp|cxx|h|hpp|cu|cuh|glsl|hlsl|wgsl|slang|sh|ps1|bat|xml)$/i;

function isPreviewableAttachment(att) {
  const name = String(att?.name || "").trim();
  if (PREVIEWABLE_EXT_RE.test(name)) return true;
  const mime = String(att?.mime || "").trim().toLowerCase();
  return (
    mime.startsWith("image/") ||
    mime.startsWith("video/") ||
    mime.startsWith("text/") ||
    mime === "application/pdf" ||
    mime === "application/json"
  );
}

function attachmentBadgeTag(att) {
  const name = String(att?.name || "").trim().toLowerCase();
  if (/\.(exr|hdr|pfm)$/.test(name)) return "EXR";
  if (/\.pdf$/.test(name)) return "PDF";
  if (/\.html?$/.test(name)) return "HTML";
  if (/\.(md|markdown)$/.test(name)) return "MD";
  if (/\.(mp4|webm|mov|m4v)$/.test(name)) return "VIDEO";
  if (/\.svg$/.test(name)) return "SVG";
  return "";
}

function buildA2AMediaUri(msgId, att) {
  const mid = String(msgId || "").trim();
  const aid = String(att?.id || "").trim();
  if (mid && aid) {
    return `a2a://${encodeURIComponent(mid)}/${encodeURIComponent(aid)}`;
  }
  return String(att?.local_path || "").trim();
}

function getUnifiedBody(m) {
  return String(m?.body || m?.for_llm || m?.for_user || m?.summary || "").trim();
}

function getPrimarySummary(m, body) {
  const disp = String(m?.display_summary || m?.summary || "").trim();
  if (disp) return disp;
  if (!body) return trStatic("（空内容）", "(Empty)");
  const flat = body.replace(/\s+/g, " ").trim();
  return flat.length > 180 ? `${flat.slice(0, 179)}…` : flat;
}

function hasExpandableRawBody(summary, body) {
  const b = String(body || "").trim();
  if (!b) return false;
  const s = String(summary || "").trim();
  if (!s) return false;
  if (b === s) return false;
  const sNorm = s.replace(/…$/, "").trim();
  if (b.length <= sNorm.length + 16 && b.startsWith(sNorm)) return false;
  return true;
}

const COLLAB_TOKEN_RE = /^rm_[a-f0-9]{12,40}$/i;
const COLLAB_ROOM_URL_RE = /(?:https?:\/\/[^\s)\]>'"]+)?(?:\/room\/(rm_[a-f0-9]{12,40})\/?(?:\?[^\s)\]>'"#]*)?|\/\?[^\s)\]>'"#]*\bcollab_room=(rm_[a-f0-9]{12,40})(?:&[^\s)\]>'"#]*)?)/i;

function extractHostToken(rawUrl) {
  const s = String(rawUrl || "").trim();
  if (!s) return "";
  try {
    const u = new URL(/^https?:\/\//i.test(s) ? s : `https://${s}`);
    return (u.host || "").trim().toLowerCase();
  } catch (_) {
    return "";
  }
}

function pickBestRelayHint(explicitHint, shareUrl) {
  const rawHint = String(explicitHint || "").trim();
  const cleanHint = /^https?:\/\//i.test(rawHint) ? extractHostToken(rawHint) : rawHint.toLowerCase();
  const urlHost = shareUrl ? extractHostToken(shareUrl) : "";
  if (!cleanHint) return urlHost;
  if (urlHost && urlHost !== cleanHint) {
    const urlHostName = urlHost.split(":")[0];
    const hintHostName = cleanHint.split(":")[0];
    if (urlHostName.endsWith(`.${hintHostName}`)) {
      return urlHost;
    }
  }
  return cleanHint;
}

function parseCollabRoomLink(rawHref) {
  const raw = String(rawHref || "").trim();
  if (!raw) return null;
  let parsed;
  try {
    parsed = new URL(raw, /^https?:\/\//i.test(raw) ? undefined : "https://placeholder.local");
  } catch (_) {
    return null;
  }
  let tok = "";
  const pathMatch = parsed.pathname.match(/\/room\/(rm_[a-f0-9]{12,40})\/?$/i);
  if (pathMatch) {
    tok = pathMatch[1].toLowerCase();
  } else {
    const qTok = String(parsed.searchParams.get("collab_room") || "").trim().toLowerCase();
    if (COLLAB_TOKEN_RE.test(qTok)) {
      tok = qTok;
    }
  }
  if (!tok) return null;
  const isHttp = /^https?:\/\//i.test(raw);
  const queryRelay = String(parsed.searchParams.get("relay") || "").trim();
  const hostRelay = pickBestRelayHint(queryRelay, isHttp ? parsed.toString() : "");
  return {
    token: tok,
    share_url: isHttp ? parsed.toString() : "",
    host_relay: hostRelay,
  };
}

function extractCollabRoomFromMessage(m, bodyText, summaryText) {
  const raw = m?.collab_room || m?.envelope?.meta?.collab_room;
  if (raw && typeof raw === "object" && COLLAB_TOKEN_RE.test(String(raw.token || "").trim())) {
    const shareUrl = String(raw.share_url || "").trim();
    return {
      token: String(raw.token).trim().toLowerCase(),
      title: String(raw.title || "").trim(),
      share_url: shareUrl,
      host_name: String(raw.host_name || "").trim(),
      host_node: formatDisplayAddress(raw.host_node || m?.envelope?.from || ""),
      host_relay: pickBestRelayHint(raw.host_relay, shareUrl),
      guest_mirror: Boolean(raw.guest_mirror),
      assistant_name: String(raw.assistant_name || "").trim(),
    };
  }
  for (const txt of [bodyText, summaryText]) {
    const match = COLLAB_ROOM_URL_RE.exec(String(txt || ""));
    if (match) {
      const matchedUrl = match[0].replace(/[.,;:!?)]+$/, "");
      const parsed = parseCollabRoomLink(matchedUrl);
      if (parsed) {
        return {
          token: parsed.token,
          title: "",
          share_url: parsed.share_url,
          host_name: "",
          host_node: formatDisplayAddress(m?.envelope?.from || ""),
          host_relay: parsed.host_relay,
          guest_mirror: false,
          assistant_name: "",
        };
      }
    }
  }
  return null;
}

function ContactAvatar({ avatarUrl = "", fallbackName = "", mode = "manual", undercover = false, size = "md" }) {
  const [imgFailed, setImgFailed] = useState(false);
  useEffect(() => {
    setImgFailed(false);
  }, [avatarUrl]);
  const initial = (String(fallbackName || "?").trim().slice(0, 1) || "?").toUpperCase();
  if (undercover) {
    return (
      <div className={`a2a-contact-avatar is-undercover size-${size}`} aria-hidden="true">
        {initial}
      </div>
    );
  }
  if (avatarUrl && !imgFailed) {
    return (
      <div className={`a2a-contact-avatar has-img mode-${mode || "manual"} size-${size}`}>
        <img src={appUrl(avatarUrl)} alt="" loading="lazy" onError={() => setImgFailed(true)} />
      </div>
    );
  }
  return (
    <div className={`a2a-contact-avatar mode-${mode || "manual"} size-${size}`} aria-hidden="true">
      {initial}
    </div>
  );
}

export function A2AMailModal({
  open,
  onClose,
  initialThreadId = "",
  a2aState,
  onRefreshA2A,
  onHandoffToAssistant,
  onOpenCollabRoom,
  onPreviewMedia,
  browserNotifPerm = "unsupported",
  browserNotifEnabled = true,
  onRequestBrowserNotif,
  undercover = false,
  brandConfig = null,
  toast,
}) {
  const { tr } = useI18n();
  const isCompact = useIsMobile(720);
  const brand = getBrandAssets(undercover, brandConfig);
  const assistantLabel = undercover || !brand?.name || brand.name === "Swarmunity" ? tr("助理", "Assistant") : brand.name;

  const [tab, setTab] = useState("inbox"); // "inbox" | "compose" | "contacts" | "activity"
  const [selectedThreadId, setSelectedThreadId] = useState("");
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [syncing, setSyncing] = useState(false);
  const [loadedThreadMsgs, setLoadedThreadMsgs] = useState({});
  const [loadingThreadId, setLoadingThreadId] = useState("");
  const threadEtagMapRef = useRef(new Map());

  // Formal contacts book state
  const [contactSearch, setContactSearch] = useState("");
  const [addingContact, setAddingContact] = useState(false);
  const [newContactAddr, setNewContactAddr] = useState("");
  const [newContactAlias, setNewContactAlias] = useState("");
  const [newContactNote, setNewContactNote] = useState("");
  const [newContactMode, setNewContactMode] = useState("manual");
  const [savingNewContact, setSavingNewContact] = useState(false);
  const [expandedContactKey, setExpandedContactKey] = useState("");
  const [confirmDeleteKey, setConfirmDeleteKey] = useState("");
  const [noteDrafts, setNoteDrafts] = useState({});

  // Own business card profile state (data/a2a_profile.json)
  const [profileOpen, setProfileOpen] = useState(false);
  const [profileNameDraft, setProfileNameDraft] = useState("");
  const [profileBioDraft, setProfileBioDraft] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const [uploadingAvatarKey, setUploadingAvatarKey] = useState("");
  const profileAvatarInputRef = useRef(null);
  const contactAvatarInputRef = useRef(null);
  const contactAvatarTargetRef = useRef("");

  // Instruction-driven compose state
  const [newTo, setNewTo] = useState("");
  const [newKind, setNewKind] = useState("request");
  const [newInstruction, setNewInstruction] = useState("");
  const [newExpectReply, setNewExpectReply] = useState(true);
  const [newIncludeCard, setNewIncludeCard] = useState(false);
  const [newAttachments, setNewAttachments] = useState([]);
  const [uploadingAtt, setUploadingAtt] = useState(false);
  const [sending, setSending] = useState(false);
  const sendingRef = useRef(false);
  const composeFileRef = useRef(null);

  // Unified thread composer state (single bottom bar: "reply" to peer OR internal "handoff" to assistant)
  const [replyActionMode, setReplyActionMode] = useState("reply"); // "reply" | "handoff"
  const [replyInstruction, setReplyInstruction] = useState("");
  const [replyExpectReply, setReplyExpectReply] = useState(false);
  const [replyIncludeCard, setReplyIncludeCard] = useState(false);
  const [replyTargetMsgId, setReplyTargetMsgId] = useState("");
  const [pinnedTargetMsgId, setPinnedTargetMsgId] = useState("");
  const [replyAttachments, setReplyAttachments] = useState([]);
  const replyInputRef = useRef(null);
  const replyFileRef = useRef(null);
  const threadListRef = useRef(null);
  const msgScrollRef = useRef(null);
  const prevOpenRef = useRef(false);

  // Per-message expanded raw body state (raw assistant body is collapsed by default)
  const [expandedBodyIds, setExpandedBodyIds] = useState({});

  const [handingOff, setHandingOff] = useState(false);
  const handoffRef = useRef(false);

  const [updatingContact, setUpdatingContact] = useState("");
  const [ruleDrafts, setRuleDrafts] = useState({});
  const [aliasDrafts, setAliasDrafts] = useState({});
  const [editingHeaderAlias, setEditingHeaderAlias] = useState(false);
  const [headerAliasDraft, setHeaderAliasDraft] = useState("");

  // Storage & cleanup state
  const [storageStats, setStorageStats] = useState(null);
  const [loadingStorage, setLoadingStorage] = useState(false);
  const [savingRetention, setSavingRetention] = useState(false);
  const [cleanupBusy, setCleanupBusy] = useState("");
  const [confirmCleanupKey, setConfirmCleanupKey] = useState("");
  const [cleanupOldDays, setCleanupOldDays] = useState(30);
  const [confirmDeleteThreadId, setConfirmDeleteThreadId] = useState("");
  const [confirmDeleteMsgId, setConfirmDeleteMsgId] = useState("");
  const [deletingItemKey, setDeletingItemKey] = useState("");
  const handleMailAreaClick = (e) => {
    const localLink = e.target?.closest?.("a.md-local-link");
    if (localLink) {
      e.preventDefault();
      e.stopPropagation();
      return;
    }
    const anchor = e.target?.closest?.("a[href]");
    if (anchor && onOpenCollabRoom) {
      const href = anchor.getAttribute("href") || "";
      const parsed = parseCollabRoomLink(href);
      if (parsed) {
        e.preventDefault();
        e.stopPropagation();
        onOpenCollabRoom({
          token: parsed.token,
          title: "",
          share_url: parsed.share_url,
          host_node: formatDisplayAddress(activeThread?.peer_address || ""),
          host_relay: parsed.host_relay,
        });
      }
    }
  };

  const backdropHandlers = useBackdropClose(onClose);

  const threads = a2aState?.threads || [];
  const contacts = a2aState?.contacts || [];
  const activityLog = a2aState?.activity_log || [];
  const myProfile = a2aState?.my_profile || null;

  useEffect(() => {
    if (!myProfile) return;
    setProfileNameDraft(String(myProfile.display_name || ""));
    setProfileBioDraft(String(myProfile.bio || ""));
  }, [myProfile?.display_name, myProfile?.bio, open]);

  const selectableContacts = useMemo(
    () => contacts.filter((c) => c && c.reply_mode !== "blocked"),
    [contacts]
  );

  const filteredContacts = useMemo(() => {
    const q = contactSearch.trim().toLowerCase();
    if (!q) return contacts;
    return contacts.filter((c) => {
      const hay = `${c.alias || ""} ${c.node_id || ""} ${c.address || ""} ${c.assistant_name || ""} ${c.note || ""}`.toLowerCase();
      return hay.includes(q);
    });
  }, [contacts, contactSearch]);

  const filteredThreads = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return threads;
    return threads.filter((t) => {
      const hay = `${t.peer_alias || ""} ${t.peer_key || ""} ${t.peer_address || ""} ${t.last_preview || ""}`.toLowerCase();
      return hay.includes(q);
    });
  }, [threads, searchQuery]);

  const activeThread = useMemo(() => {
    if (!threads.length) return null;
    const base = threads.find((t) => t.thread_id === selectedThreadId) || filteredThreads[0] || threads[0];
    if (!base) return null;
    if (Array.isArray(base.messages) && base.messages.length > 0) return base;
    const cachedMsgs = loadedThreadMsgs[base.thread_id];
    if (Array.isArray(cachedMsgs)) {
      return { ...base, messages: cachedMsgs };
    }
    return base;
  }, [threads, filteredThreads, selectedThreadId, loadedThreadMsgs]);

  useEffect(() => {
    const justOpened = open && !prevOpenRef.current;
    prevOpenRef.current = open;
    if (!open) return;
    if (initialThreadId) {
      setSelectedThreadId(initialThreadId);
      setTab("inbox");
      setMobileDetailOpen(Boolean(isCompact));
    } else if (justOpened) {
      // Always start on Inbox -> newest thread at the very top when opening Mail fresh
      setTab("inbox");
      setSelectedThreadId("");
      setMobileDetailOpen(false);
      requestAnimationFrame(() => {
        if (threadListRef.current) threadListRef.current.scrollTop = 0;
      });
    }
    if (justOpened) {
      setSearchQuery("");
      setContactSearch("");
      setAddingContact(false);
      setConfirmDeleteKey("");
      onRefreshA2A?.();
    }
  }, [open, initialThreadId, isCompact, onRefreshA2A]);

  useEffect(() => {
    if (!open || !activeThread) return;
    setSelectedThreadId(activeThread.thread_id);
    const lastIn = [...(activeThread.messages || [])].reverse().find((m) => m.direction === "in");
    setReplyTargetMsgId(lastIn?.id || "");
    setReplyInstruction("");
    setReplyAttachments([]);
    setReplyExpectReply(Boolean(lastIn?.draft?.expect_reply));
    setReplyIncludeCard(false);
    setPinnedTargetMsgId("");
    setExpandedBodyIds({});
    setEditingHeaderAlias(false);
    setHeaderAliasDraft(String(activeThread.peer_alias || ""));
    setConfirmDeleteThreadId("");
    setConfirmDeleteMsgId("");
    if (replyInputRef.current) {
      replyInputRef.current.style.height = "auto";
    }
  }, [open, activeThread?.thread_id]);

  // Auto-scroll message list to the newest message cleanly (showing its top if tall, or bottom if it fits)
  const activeMsgCount = activeThread?.messages?.length || 0;
  useEffect(() => {
    if (!open || tab !== "inbox" || !activeThread) return;
    if (isCompact && !mobileDetailOpen) return;
    const el = msgScrollRef.current;
    if (!el) return;
    requestAnimationFrame(() => {
      const cards = el.querySelectorAll(".a2a-msg-card");
      const lastCard = cards.length > 0 ? cards[cards.length - 1] : null;
      if (lastCard && lastCard.offsetHeight > el.clientHeight - 24) {
        el.scrollTop = Math.max(0, lastCard.offsetTop - 12);
      } else {
        el.scrollTop = el.scrollHeight;
      }
    });
  }, [open, tab, activeThread?.thread_id, activeMsgCount, isCompact, mobileDetailOpen]);

  // Reset pinned target & mode when switching threads
  useEffect(() => {
    setPinnedTargetMsgId("");
    setReplyActionMode("reply");
  }, [activeThread?.thread_id]);

  // Only mark thread read when user is actually viewing that thread in the inbox
  const viewingActiveThread = open && tab === "inbox" && Boolean(activeThread) && (!isCompact || mobileDetailOpen);

  // Lazy-fetch only the currently opened thread's messages (with ETag/304 & in-memory cache!)
  useEffect(() => {
    if (!viewingActiveThread || !activeThread?.thread_id) return;
    const tid = activeThread.thread_id;
    let alive = true;
    const hasLocal = Array.isArray(loadedThreadMsgs[tid]);
    if (!hasLocal) setLoadingThreadId(tid);
    const etagBox = { current: threadEtagMapRef.current.get(tid) || "" };
    apiConditional(`/api/a2a/threads/${encodeURIComponent(tid)}?limit=60`, etagBox)
      .then(({ notModified, data }) => {
        if (!alive) return;
        if (etagBox.current) threadEtagMapRef.current.set(tid, etagBox.current);
        if (!notModified && Array.isArray(data?.messages)) {
          setLoadedThreadMsgs((prev) => ({ ...prev, [tid]: data.messages }));
          const lastIn = [...data.messages].reverse().find((m) => m.direction === "in");
          if (lastIn?.id) setReplyTargetMsgId(lastIn.id);
        }
      })
      .catch(() => {})
      .finally(() => {
        if (alive) setLoadingThreadId((cur) => (cur === tid ? "" : cur));
      });
    return () => {
      alive = false;
    };
  }, [viewingActiveThread, activeThread?.thread_id, activeThread?.message_count, activeThread?.last_at]);

  useEffect(() => {
    if (!viewingActiveThread || !(activeThread.unread_count > 0)) return;
    api(`/api/a2a/threads/${encodeURIComponent(activeThread.thread_id)}/read`, { method: "POST" })
      .then(() => onRefreshA2A?.())
      .catch(() => {});
  }, [viewingActiveThread, activeThread?.thread_id, activeThread?.unread_count]);

  const loadStorageStats = async () => {
    setLoadingStorage(true);
    try {
      const data = await api("/api/a2a/storage");
      setStorageStats(data);
    } catch (_) {
      // ignore
    } finally {
      setLoadingStorage(false);
    }
  };

  useEffect(() => {
    if (!open || tab !== "cleanup") return;
    setConfirmCleanupKey("");
    loadStorageStats();
  }, [open, tab]);

  if (!open) return null;

  const resizeReplyInput = (el) => {
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 112)}px`;
  };

  const handleSync = async () => {
    setSyncing(true);
    try {
      const res = await api("/api/a2a/sync", { method: "POST" });
      await onRefreshA2A?.();
      toast?.(
        res.pulled > 0
          ? tr(`已拉取 ${res.pulled} 封新邮件`, `Pulled ${res.pulled} new message(s)`)
          : tr("已与中继同步，暂无新邮件", "Synced with relay — no new messages")
      );
    } catch (err) {
      toast?.(tr(`同步失败：${err.message}`, `Sync failed: ${err.message}`), "error");
    } finally {
      setSyncing(false);
    }
  };

  const stageSelectedFiles = async (fileList, currentList, setList) => {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    if (currentList.length + files.length > MAX_ATTACHMENTS_PER_MAIL) {
      toast?.(
        tr(
          `单封邮件最多附带 ${MAX_ATTACHMENTS_PER_MAIL} 个文件`,
          `Up to ${MAX_ATTACHMENTS_PER_MAIL} files per message`
        ),
        "warn"
      );
      return;
    }
    setUploadingAtt(true);
    try {
      const added = [];
      for (const f of files) {
        if (f.size > MAX_ATTACHMENT_BYTES) {
          toast?.(
            tr(`「${f.name}」超过 8MB 上限，已跳过`, `"${f.name}" exceeds the 8MB limit and was skipped`),
            "warn"
          );
          continue;
        }
        const res = await fetch(
          appUrl(`/api/a2a/attachments/stage?name=${encodeURIComponent(f.name || "attachment.bin")}`),
          {
            method: "POST",
            headers: { "Content-Type": f.type || "application/octet-stream" },
            body: f,
          }
        );
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          throw new Error(errData.detail || tr(`上传失败 (${res.status})`, `Upload failed (${res.status})`));
        }
        const data = await res.json();
        if (data?.attachment) added.push(data.attachment);
      }
      if (added.length) {
        setList((prev) => [...prev, ...added].slice(0, MAX_ATTACHMENTS_PER_MAIL));
        toast?.(tr(`已添加 ${added.length} 个附件`, `Added ${added.length} attachment(s)`));
      }
    } catch (err) {
      toast?.(tr(`添加附件失败：${err.message}`, `Failed to add attachment: ${err.message}`), "error");
    } finally {
      setUploadingAtt(false);
    }
  };

  const toggleRawBody = (msgId) => {
    setExpandedBodyIds((prev) => ({ ...prev, [msgId]: !prev[msgId] }));
  };

  const renderAttachmentStrip = (msgId, attachments) => {
    if (!Array.isArray(attachments) || attachments.length === 0) return null;
    return (
      <div className="a2a-att-strip">
        {attachments.map((att) => {
          const url = appUrl(att.url || "");
          const mediaUri = buildA2AMediaUri(msgId, att);
          const canPreview = Boolean(onPreviewMedia && mediaUri && isPreviewableAttachment(att));
          if (isImageMime(att.mime)) {
            if (canPreview) {
              return (
                <button
                  key={att.id}
                  type="button"
                  className="a2a-att-img-card"
                  onClick={() => onPreviewMedia(mediaUri)}
                  title={tr(`${att.name} (${fmtBytes(att.size)}) — 点击预览大图`, `${att.name} (${fmtBytes(att.size)}) — Click to preview`)}
                >
                  <img src={url} alt={att.name} loading="lazy" />
                  <span className="a2a-att-img-cap">{att.name}</span>
                </button>
              );
            }
            return (
              <a
                key={att.id}
                href={url}
                target="_blank"
                rel="noopener noreferrer"
                className="a2a-att-img-card"
                title={tr(`${att.name} (${fmtBytes(att.size)}) — 点击查看大图`, `${att.name} (${fmtBytes(att.size)}) — Click to view full image`)}
              >
                <img src={url} alt={att.name} loading="lazy" />
                <span className="a2a-att-img-cap">{att.name}</span>
              </a>
            );
          }
          if (canPreview) {
            const tag = attachmentBadgeTag(att);
            return (
              <div key={att.id} className="a2a-att-file-wrap">
                <button
                  type="button"
                  className="a2a-att-file-chip is-previewable"
                  onClick={() => onPreviewMedia(mediaUri)}
                  title={tr(`预览 ${att.name} (${fmtBytes(att.size)})`, `Preview ${att.name} (${fmtBytes(att.size)})`)}
                >
                  {tag ? (
                    <span className="a2a-att-kind-badge">{tag}</span>
                  ) : (
                    <Icon name="file-text" size={14} />
                  )}
                  <span className="a2a-att-name">{att.name}</span>
                  <span className="a2a-att-size">{fmtBytes(att.size)}</span>
                </button>
                <a
                  href={`${url}?download=1`}
                  download={att.name || ""}
                  className="a2a-att-dl-btn"
                  title={tr(`下载 ${att.name}`, `Download ${att.name}`)}
                  aria-label={tr(`下载 ${att.name}`, `Download ${att.name}`)}
                >
                  <Icon name="download" size={13} />
                </a>
              </div>
            );
          }
          return (
            <a
              key={att.id}
              href={`${url}?download=1`}
              download={att.name || ""}
              className="a2a-att-file-chip"
              title={tr(`下载 ${att.name} (${fmtBytes(att.size)})`, `Download ${att.name} (${fmtBytes(att.size)})`)}
            >
              <Icon name="paperclip" size={14} />
              <span className="a2a-att-name">{att.name}</span>
              <span className="a2a-att-size">{fmtBytes(att.size)}</span>
            </a>
          );
        })}
      </div>
    );
  };

  const handleInstructCompose = async (e) => {
    e?.preventDefault?.();
    if (sendingRef.current) return;
    if (!newTo.trim()) {
      toast?.(tr("请输入收件人地址或从联系人中选择", "Please enter a recipient address or pick from contacts"), "warn");
      return;
    }
    if (!newInstruction.trim()) {
      toast?.(
        tr(`请告诉${assistantLabel}要跟对方助理沟通什么`, `Please tell ${assistantLabel} what to communicate to the peer assistant`),
        "warn"
      );
      return;
    }
    sendingRef.current = true;
    setSending(true);
    try {
      const res = await api("/api/a2a/instruct", {
        method: "POST",
        body: JSON.stringify({
          to: newTo.trim(),
          kind: newKind,
          instruction: newInstruction.trim(),
          expect_reply: newKind === "notify" ? false : newExpectReply,
          attachments: newAttachments.map((a) => a.path).filter(Boolean),
          include_card: Boolean(newIncludeCard),
        }),
      });
      setNewInstruction("");
      setNewAttachments([]);
      setNewIncludeCard(false);
      toast?.(tr(`已交代${assistantLabel}发信，正在打开对话…`, `Instructed ${assistantLabel} to send — opening chat…`));
      onHandoffToAssistant?.(res.chat);
    } catch (err) {
      toast?.(tr(`下达指示失败：${err.message}`, `Failed to send instruction: ${err.message}`), "error");
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  const handleSubmitThreadAction = async (e) => {
    e?.preventDefault?.();
    if (!activeThread) return;
    const msgs = Array.isArray(loadedThreadMsgs[activeThread.thread_id])
      ? loadedThreadMsgs[activeThread.thread_id]
      : activeThread.messages || [];
    const inboundList = msgs.filter((m) => m.direction === "in" && m.local_status !== "blocked");
    const pinnedMsg = pinnedTargetMsgId ? inboundList.find((m) => m.id === pinnedTargetMsgId) : null;
    const fallbackInbound =
      inboundList.find((m) => m.id === replyTargetMsgId) || inboundList[inboundList.length - 1] || null;
    const effectiveTargetId = (pinnedMsg || fallbackInbound)?.id || replyTargetMsgId || "";

    if (replyActionMode === "handoff") {
      if (!effectiveTargetId) {
        toast?.(tr("当前会话没有可转交的对方来信", "No incoming message to hand off in this thread"), "warn");
        return;
      }
      await handleHandoffToAssistant(effectiveTargetId, replyInstruction.trim());
      return;
    }

    if (sendingRef.current) return;
    if (!replyInstruction.trim()) {
      toast?.(
        tr(`请告诉${assistantLabel}要怎么回复对方助理`, `Please tell ${assistantLabel} how to reply to the peer assistant`),
        "warn"
      );
      return;
    }
    sendingRef.current = true;
    setSending(true);
    try {
      const res = await api("/api/a2a/instruct", {
        method: "POST",
        body: JSON.stringify({
          to: activeThread.peer_address || activeThread.peer_key,
          kind: "reply",
          thread_id: activeThread.thread_id,
          reply_to: effectiveTargetId || undefined,
          instruction: replyInstruction.trim(),
          expect_reply: replyExpectReply,
          attachments: replyAttachments.map((a) => a.path).filter(Boolean),
          include_card: Boolean(replyIncludeCard),
        }),
      });
      setReplyInstruction("");
      setReplyAttachments([]);
      setReplyIncludeCard(false);
      setPinnedTargetMsgId("");
      if (replyInputRef.current) replyInputRef.current.style.height = "auto";
      toast?.(tr(`已交代${assistantLabel}回复，正在打开对话…`, `Instructed ${assistantLabel} to reply — opening chat…`));
      onHandoffToAssistant?.(res.chat);
    } catch (err) {
      toast?.(tr(`下达回复指示失败：${err.message}`, `Failed to send reply instruction: ${err.message}`), "error");
    } finally {
      sendingRef.current = false;
      setSending(false);
    }
  };

  const handleHandoffToAssistant = async (msgId, instruction = "") => {
    if (handoffRef.current) return;
    handoffRef.current = true;
    setHandingOff(true);
    try {
      const res = await api("/api/a2a/handoff", {
        method: "POST",
        body: JSON.stringify({
          msg_id: msgId,
          instruction: String(instruction || "").trim(),
        }),
      });
      setReplyInstruction("");
      setPinnedTargetMsgId("");
      if (replyInputRef.current) replyInputRef.current.style.height = "auto";
      await onRefreshA2A?.();
      toast?.(tr(`已转交${assistantLabel}处理，正在打开对话窗口…`, `Handed off to ${assistantLabel} — opening chat…`));
      onHandoffToAssistant?.(res.chat);
    } catch (err) {
      toast?.(tr(`转助理失败：${err.message}`, `Handoff failed: ${err.message}`), "error");
    } finally {
      handoffRef.current = false;
      setHandingOff(false);
    }
  };

  const handleChangeContactMode = async (contactKey, replyMode) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}`, {
        method: "PATCH",
        body: JSON.stringify({ reply_mode: replyMode }),
      });
      await onRefreshA2A?.();
      const modeEntry = MODE_LABELS[replyMode];
      const modeName = modeEntry ? tr(modeEntry.zh, modeEntry.en) : replyMode;
      toast?.(tr(`已更新 ${contactKey} 策略为：${modeName}`, `Updated policy for ${contactKey}: ${modeName}`));
    } catch (err) {
      toast?.(tr(`更新失败：${err.message}`, `Update failed: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleSaveAllowRule = async (contactKey, ruleText) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}`, {
        method: "PATCH",
        body: JSON.stringify({ allow_rule: String(ruleText || "").trim() }),
      });
      await onRefreshA2A?.();
      toast?.(tr(`已保存 ${contactKey} 的自动放行标准`, `Saved auto-reply rule for ${contactKey}`));
    } catch (err) {
      toast?.(tr(`保存放行标准失败：${err.message}`, `Failed to save rule: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleAddContact = async (e) => {
    e?.preventDefault?.();
    const addr = newContactAddr.trim();
    if (!addr) {
      toast?.(tr("请输入对方的用户名或地址", "Please enter a username or address"), "warn");
      return;
    }
    setSavingNewContact(true);
    try {
      await api("/api/a2a/contacts", {
        method: "POST",
        body: JSON.stringify({
          address: addr,
          alias: newContactAlias.trim(),
          note: newContactNote.trim(),
          reply_mode: newContactMode,
        }),
      });
      setNewContactAddr("");
      setNewContactAlias("");
      setNewContactNote("");
      setNewContactMode("manual");
      setAddingContact(false);
      await onRefreshA2A?.();
      toast?.(tr(`已将「${addr}」加入联系人`, `Added "${addr}" to contacts`));
    } catch (err) {
      toast?.(tr(`添加联系人失败：${err.message}`, `Failed to add contact: ${err.message}`), "error");
    } finally {
      setSavingNewContact(false);
    }
  };

  const handleQuickAddFromThread = async (peerAddr) => {
    const addr = String(peerAddr || "").trim();
    if (!addr) return;
    setUpdatingContact(addr);
    try {
      await api("/api/a2a/contacts", {
        method: "POST",
        body: JSON.stringify({ address: addr }),
      });
      await onRefreshA2A?.();
      toast?.(tr(`已将「${addr}」加入联系人`, `Added "${addr}" to contacts`));
    } catch (err) {
      toast?.(tr(`添加联系人失败：${err.message}`, `Failed to add contact: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleDeleteContact = async (contactKey, displayName) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}`, { method: "DELETE" });
      setConfirmDeleteKey("");
      if (expandedContactKey === contactKey) setExpandedContactKey("");
      await onRefreshA2A?.();
      toast?.(tr(`已删除联系人「${displayName || contactKey}」`, `Removed contact "${displayName || contactKey}"`));
    } catch (err) {
      toast?.(tr(`删除失败：${err.message}`, `Delete failed: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleSaveNote = async (contactKey, noteText) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}`, {
        method: "PATCH",
        body: JSON.stringify({ note: String(noteText || "").trim() }),
      });
      await onRefreshA2A?.();
      toast?.(tr(`已保存 ${contactKey} 的备注`, `Saved note for ${contactKey}`));
    } catch (err) {
      toast?.(tr(`保存备注失败：${err.message}`, `Failed to save note: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleSaveAlias = async (contactKey, aliasText) => {
    setUpdatingContact(contactKey);
    const clean = String(aliasText || "").trim();
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}`, {
        method: "PATCH",
        body: JSON.stringify({ alias: clean }),
      });
      setEditingHeaderAlias(false);
      await onRefreshA2A?.();
      toast?.(
        clean
          ? tr(`已将 ${contactKey} 备注为「${clean}」`, `Set local alias for ${contactKey} to "${clean}"`)
          : tr(`已清除 ${contactKey} 的本地别名`, `Cleared local alias for ${contactKey}`)
      );
    } catch (err) {
      toast?.(tr(`保存别名失败：${err.message}`, `Failed to save alias: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleSaveMyProfile = async (e) => {
    e?.preventDefault?.();
    setSavingProfile(true);
    try {
      await api("/api/a2a/profile", {
        method: "PATCH",
        body: JSON.stringify({
          display_name: profileNameDraft.trim(),
          bio: profileBioDraft.trim(),
        }),
      });
      await onRefreshA2A?.();
      toast?.(tr("已保存我的对外名片", "Saved your profile card"), "ok");
    } catch (err) {
      toast?.(tr(`保存名片失败：${err.message}`, `Failed to save profile: ${err.message}`), "error");
    } finally {
      setSavingProfile(false);
    }
  };

  const handleUploadMyAvatar = async (file) => {
    if (!file) return;
    setUploadingAvatarKey("_self");
    try {
      const res = await fetch(appUrl("/api/a2a/profile/avatar"), {
        method: "POST",
        headers: { "Content-Type": file.type || "application/octet-stream" },
        body: file,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || tr(`上传失败 (${res.status})`, `Upload failed (${res.status})`));
      await onRefreshA2A?.();
      toast?.(tr("已更新名片头像（已压缩为 96×96 静态 WebP）", "Updated profile avatar (96×96 static WebP)"), "ok");
    } catch (err) {
      toast?.(tr(`上传头像失败：${err.message}`, `Avatar upload failed: ${err.message}`), "error");
    } finally {
      setUploadingAvatarKey("");
    }
  };

  const handleUseAssistantAvatar = async () => {
    setUploadingAvatarKey("_self");
    try {
      await api("/api/a2a/profile/avatar/from-assistant", { method: "POST" });
      await onRefreshA2A?.();
      toast?.(tr("已复用当前助理头像作为名片头像", "Reused assistant avatar for your card"), "ok");
    } catch (err) {
      toast?.(tr(`复用失败：${err.message}`, `Failed to reuse avatar: ${err.message}`), "warn");
    } finally {
      setUploadingAvatarKey("");
    }
  };

  const handleClearMyAvatar = async () => {
    setUploadingAvatarKey("_self");
    try {
      await api("/api/a2a/profile/avatar", { method: "DELETE" });
      await onRefreshA2A?.();
      toast?.(tr("已清除名片头像", "Cleared profile avatar"));
    } catch (err) {
      toast?.(tr(`清除失败：${err.message}`, `Failed to clear avatar: ${err.message}`), "error");
    } finally {
      setUploadingAvatarKey("");
    }
  };

  const handleAcceptCard = async (contactKey) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}/accept-card`, { method: "POST" });
      await onRefreshA2A?.();
      toast?.(tr("已收下对方名片", "Accepted sender card"), "ok");
    } catch (err) {
      toast?.(tr(`收下名片失败：${err.message}`, `Failed to accept card: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleDismissCard = async (contactKey) => {
    setUpdatingContact(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}/dismiss-card`, { method: "POST" });
      await onRefreshA2A?.();
      toast?.(tr("已忽略该名片", "Dismissed card"));
    } catch (err) {
      toast?.(tr(`忽略失败：${err.message}`, `Failed to dismiss card: ${err.message}`), "error");
    } finally {
      setUpdatingContact("");
    }
  };

  const handleUploadContactAvatar = async (contactKey, file) => {
    if (!contactKey || !file) return;
    setUploadingAvatarKey(contactKey);
    try {
      const res = await fetch(appUrl(`/api/a2a/contacts/${encodeURIComponent(contactKey)}/avatar`), {
        method: "POST",
        headers: { "Content-Type": file.type || "application/octet-stream" },
        body: file,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || tr(`上传失败 (${res.status})`, `Upload failed (${res.status})`));
      await onRefreshA2A?.();
      toast?.(tr("已设置联系人自定义头像", "Updated contact custom avatar"), "ok");
    } catch (err) {
      toast?.(tr(`设置头像失败：${err.message}`, `Failed to update avatar: ${err.message}`), "error");
    } finally {
      setUploadingAvatarKey("");
    }
  };

  const handleClearContactAvatar = async (contactKey) => {
    setUploadingAvatarKey(contactKey);
    try {
      await api(`/api/a2a/contacts/${encodeURIComponent(contactKey)}/avatar`, { method: "DELETE" });
      await onRefreshA2A?.();
      toast?.(tr("已清除联系人头像", "Cleared contact avatar"));
    } catch (err) {
      toast?.(tr(`清除头像失败：${err.message}`, `Failed to clear avatar: ${err.message}`), "error");
    } finally {
      setUploadingAvatarKey("");
    }
  };

  const handleDeleteThread = async (threadId) => {
    if (!threadId) return;
    setDeletingItemKey(`thread:${threadId}`);
    try {
      const res = await api(`/api/a2a/threads/${encodeURIComponent(threadId)}`, { method: "DELETE" });
      setConfirmDeleteThreadId("");
      setLoadedThreadMsgs((prev) => {
        const next = { ...prev };
        delete next[threadId];
        return next;
      });
      threadEtagMapRef.current.delete(threadId);
      if (selectedThreadId === threadId) setSelectedThreadId("");
      if (isCompact) setMobileDetailOpen(false);
      await onRefreshA2A?.();
      if (storageStats) loadStorageStats();
      const freedTxt = res.freed_bytes > 0 ? tr(`，释放 ${fmtBytes(res.freed_bytes)}`, `, freed ${fmtBytes(res.freed_bytes)}`) : "";
      toast?.(
        tr(
          `已删除会话（${res.deleted_messages || 0} 封邮件${freedTxt}）`,
          `Deleted thread (${res.deleted_messages || 0} msgs${freedTxt})`
        ),
        "ok"
      );
    } catch (err) {
      toast?.(tr(`删除会话失败：${err.message}`, `Failed to delete thread: ${err.message}`), "error");
    } finally {
      setDeletingItemKey("");
    }
  };

  const handleDeleteMessage = async (threadId, msgId) => {
    if (!msgId) return;
    setDeletingItemKey(`msg:${msgId}`);
    try {
      const res = await api(`/api/a2a/messages/${encodeURIComponent(msgId)}`, { method: "DELETE" });
      setConfirmDeleteMsgId("");
      if (threadId) {
        threadEtagMapRef.current.delete(threadId);
        setLoadedThreadMsgs((prev) => {
          if (!Array.isArray(prev[threadId])) return prev;
          const remaining = prev[threadId].filter((x) => x.id !== msgId);
          return { ...prev, [threadId]: remaining };
        });
      }
      await onRefreshA2A?.();
      if (storageStats) loadStorageStats();
      const freedTxt = res.freed_bytes > 0 ? tr(`，释放 ${fmtBytes(res.freed_bytes)}`, `, freed ${fmtBytes(res.freed_bytes)}`) : "";
      toast?.(tr(`已删除该封邮件${freedTxt}`, `Deleted message${freedTxt}`), "ok");
    } catch (err) {
      toast?.(tr(`删除邮件失败：${err.message}`, `Failed to delete message: ${err.message}`), "error");
    } finally {
      setDeletingItemKey("");
    }
  };

  const handleUpdateRetention = async (patch) => {
    setSavingRetention(true);
    try {
      const res = await api("/api/a2a/retention", {
        method: "PATCH",
        body: JSON.stringify(patch),
      });
      setStorageStats((prev) => (prev ? { ...prev, retention: res.retention } : prev));
      toast?.(tr("已保存自动清理策略", "Saved auto-cleanup policy"), "ok");
    } catch (err) {
      toast?.(tr(`保存策略失败：${err.message}`, `Failed to save policy: ${err.message}`), "error");
    } finally {
      setSavingRetention(false);
    }
  };

  const handleRunCleanup = async (mode, extra = {}) => {
    setCleanupBusy(mode);
    try {
      const res = await api("/api/a2a/cleanup", {
        method: "POST",
        body: JSON.stringify({ mode, ...extra }),
      });
      setConfirmCleanupKey("");
      if (mode === "old_read" || mode === "all_read" || mode === "all") {
        setLoadedThreadMsgs({});
        threadEtagMapRef.current.clear();
      }
      await onRefreshA2A?.();
      await loadStorageStats();
      if (mode === "activity_log") {
        toast?.(
          res.deleted_activity > 0
            ? tr(`已清空 ${res.deleted_activity} 条活动记录`, `Cleared ${res.deleted_activity} activity log(s)`)
            : tr("活动记录已经是空的", "Activity log is already empty"),
          "ok"
        );
      } else if (mode === "attachments_only" || mode === "orphans_only") {
        toast?.(
          res.freed_files > 0
            ? tr(
                `已清理 ${res.freed_files} 个附件文件，释放 ${fmtBytes(res.freed_bytes)}`,
                `Removed ${res.freed_files} file(s), freed ${fmtBytes(res.freed_bytes)}`
              )
            : tr("没有需要清理的附件文件", "No attachment files to clean"),
          "ok"
        );
      } else {
        const skipTxt =
          res.skipped_protected > 0
            ? tr(`（保留 ${res.skipped_protected} 封未读/待审核）`, ` (kept ${res.skipped_protected} unread/pending)`)
            : "";
        toast?.(
          res.deleted_messages > 0 || res.freed_files > 0
            ? tr(
                `已清理 ${res.deleted_messages} 封邮件（${res.deleted_threads} 个会话），释放 ${fmtBytes(res.freed_bytes)}${skipTxt}`,
                `Cleaned ${res.deleted_messages} msg(s) (${res.deleted_threads} threads), freed ${fmtBytes(res.freed_bytes)}${skipTxt}`
              )
            : tr(`没有符合条件的邮件可清理${skipTxt}`, `No matching messages to clean${skipTxt}`),
          "ok"
        );
      }
    } catch (err) {
      toast?.(tr(`清理失败：${err.message}`, `Cleanup failed: ${err.message}`), "error");
    } finally {
      setCleanupBusy("");
    }
  };

  const toggleIncludeCard = (currentVal, setter) => {
    if (!currentVal && !myProfile?.ready) {
      setTab("contacts");
      setProfileOpen(true);
      toast?.(
        tr("请先在「我的名片」设置昵称、简介或头像，再附带发送", "Set up your nickname, bio or avatar in My Card first"),
        "info"
      );
      return;
    }
    setter((v) => !v);
  };

  const openThread = (tid) => {
    setSelectedThreadId(tid);
    setTab("inbox");
    if (isCompact) setMobileDetailOpen(true);
  };

  const renderTabs = (extraClass = "") => (
    <div className={`a2a-tabs ${extraClass}`} role="tablist">
      <button
        type="button"
        className={`a2a-tab ${tab === "inbox" ? "active" : ""}`}
        onClick={() => {
          setTab("inbox");
          if (isCompact) setMobileDetailOpen(false);
        }}
      >
        {tr("信箱", "Inbox")}
        {a2aState?.unread_count > 0 ? <span className="a2a-tab-badge">{a2aState.unread_count}</span> : null}
      </button>
      <button type="button" className={`a2a-tab ${tab === "contacts" ? "active" : ""}`} onClick={() => setTab("contacts")}>
        {tr(`联系人 (${contacts.length})`, `Contacts (${contacts.length})`)}
      </button>
      <button type="button" className={`a2a-tab ${tab === "activity" ? "active" : ""}`} onClick={() => setTab("activity")}>
        {tr(`记录 (${activityLog.length})`, `Activity (${activityLog.length})`)}
      </button>
      <button type="button" className={`a2a-tab ${tab === "cleanup" ? "active" : ""}`} onClick={() => setTab("cleanup")}>
        {tr("清理", "Cleanup")}
      </button>
    </div>
  );

  const renderThreadList = () => (
    <div className="a2a-thread-col">
      {threads.length >= 6 && (
        <div className="a2a-search-wrap">
          <input
            type="search"
            className="a2a-search-input"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder={tr("筛选主题或节点…", "Filter by topic or node…")}
          />
        </div>
      )}
      <div className="a2a-thread-list" ref={threadListRef}>
        {filteredThreads.length === 0 ? (
          <div className="a2a-sub-hint" style={{ padding: "18px 8px", textAlign: "center" }}>
            {tr("没有匹配的站内信", "No matching messages")}
          </div>
        ) : (
          filteredThreads.map((t) => {
            const active = !isCompact && activeThread?.thread_id === t.thread_id;
            const threadDispName = t.peer_alias || t.peer_card_display_name || formatDisplayAddress(t.peer_address || t.peer_key);
            const hasPendingCard = Boolean(t.contact?.pending_card);
            return (
              <button
                key={t.thread_id}
                type="button"
                className={`a2a-thread-item ${active ? "is-active" : ""} ${t.unread_count > 0 ? "has-unread" : ""}`}
                onClick={() => openThread(t.thread_id)}
              >
                <div className="a2a-thread-row-main">
                  <ContactAvatar
                    avatarUrl={t.peer_avatar_url || t.contact?.avatar_url || ""}
                    fallbackName={threadDispName}
                    mode={t.contact?.reply_mode || "manual"}
                    undercover={undercover}
                    size="sm"
                  />
                  <div className="a2a-thread-col-text">
                    <div className="a2a-thread-title">{t.last_preview || tr("（无摘要）", "(No summary)")}</div>
                    <div className="a2a-thread-meta">
                      <span className="a2a-thread-peer-sub">
                        <span className="a2a-thread-peer-name" title={formatDisplayAddress(t.peer_address || t.peer_key)}>
                          {threadDispName}
                        </span>
                        {hasPendingCard && (
                          <span className="a2a-card-dot-tag" title={tr("对方附带了待收名片", "Sender attached a profile card")}>
                            {tr("名片", "Card")}
                          </span>
                        )}
                        <span>{tr(`· ${t.message_count} 条`, `· ${t.message_count}`)}</span>
                      </span>
                      <span className="a2a-thread-right">
                        {t.last_at ? <span className="a2a-thread-time">{fmtRelative(t.last_at)}</span> : null}
                        {t.unread_count > 0 ? (
                          <span className="a2a-unread-pill">{t.unread_count}</span>
                        ) : isCompact ? (
                          <span className="a2a-chev">›</span>
                        ) : null}
                      </span>
                    </div>
                  </div>
                </div>
              </button>
            );
          })
        )}
      </div>
    </div>
  );

  const renderThreadDetail = () => {
    if (!activeThread) return null;
    const peerShort = shortPeerName(activeThread.peer_address || activeThread.peer_key);
    const peerCardName = String(activeThread.peer_card_display_name || activeThread.contact?.card_display_name || "").trim();
    const peerCardBio = String(activeThread.peer_card_bio || activeThread.contact?.card_bio || "").trim();
    const peerName = String(activeThread.peer_alias || "").trim() || peerCardName || peerShort;
    const pendingCard = activeThread.contact?.pending_card || null;
    return (
      <div className="a2a-detail-pane">
        <div className="a2a-detail-head">
          <div className="a2a-detail-peer-row">
            {isCompact && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => setMobileDetailOpen(false)}
              >
                {tr("← 返回", "← Back")}
              </button>
            )}
            <ContactAvatar
              avatarUrl={activeThread.peer_avatar_url || activeThread.contact?.avatar_url || ""}
              fallbackName={peerName}
              mode={activeThread.contact?.reply_mode || "manual"}
              undercover={undercover}
              size="sm"
            />
            {editingHeaderAlias && activeThread.contact ? (
              <form
                className="a2a-alias-inline-form"
                onSubmit={(e) => {
                  e.preventDefault();
                  handleSaveAlias(activeThread.contact.contact_key, headerAliasDraft);
                }}
              >
                <input
                  type="text"
                  autoFocus
                  maxLength={48}
                  className="a2a-alias-inline-input"
                  value={headerAliasDraft}
                  onChange={(e) => setHeaderAliasDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Escape") {
                      e.stopPropagation();
                      setEditingHeaderAlias(false);
                    }
                  }}
                  placeholder={tr("输入别名（留空恢复）", "Alias (blank to reset)")}
                />
                <button
                  type="submit"
                  className="btn btn-xs btn-primary"
                  disabled={updatingContact === activeThread.contact.contact_key}
                >
                  {tr("保存", "Save")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => setEditingHeaderAlias(false)}
                >
                  {tr("取消", "Cancel")}
                </button>
              </form>
            ) : (
              <>
                <strong
                  className="a2a-detail-peer"
                  title={peerCardBio || formatDisplayAddress(activeThread.peer_address || activeThread.peer_key)}
                >
                  {activeThread.peer_alias || peerCardName || formatDisplayAddress(activeThread.peer_address || activeThread.peer_key)}
                </strong>
                {(activeThread.peer_alias || peerCardName) && (
                  <span className="a2a-sub-hint mono">
                    {formatDisplayAddress(activeThread.peer_address || activeThread.peer_key)}
                  </span>
                )}
                {activeThread.contact && (
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost a2a-alias-edit-btn"
                    title={tr("设置本地别名（仅本机展示，不发给对方）", "Set local alias (shown locally only, never sent to peer)")}
                    onClick={() => {
                      setHeaderAliasDraft(String(activeThread.peer_alias || ""));
                      setEditingHeaderAlias(true);
                    }}
                  >
                    <Icon name="edit" size={15} />
                  </button>
                )}
              </>
            )}
            <span className="a2a-hop-pill" title={tr("该线程消息总数", "Total messages in this thread")}>
              {tr(
                `共 ${activeThread.message_count || (activeThread.messages || []).length} 条`,
                `${activeThread.message_count || (activeThread.messages || []).length} msgs`
              )}
            </span>
            {activeThread.last_auto_hops > 0 && (
              <span
                className="a2a-hop-pill"
                title={tr(
                  "连续自动回复轮次 / 防循环上限（真人介入自动清零）",
                  "Consecutive auto-reply turns / loop limit (resets when a human replies)"
                )}
              >
                <Icon name="bolt" size={12} /> {tr(
                  `自动 ${activeThread.last_auto_hops}/${activeThread.max_hops}`,
                  `Auto ${activeThread.last_auto_hops}/${activeThread.max_hops}`
                )}
              </span>
            )}
          </div>
          <div className="a2a-detail-head-acts">
            {activeThread.contact ? (
              <label className="a2a-policy-inline">
                <span>{tr("策略", "Policy")}</span>
                <select
                  value={activeThread.contact.reply_mode}
                  disabled={updatingContact === activeThread.contact.contact_key}
                  onChange={(e) => handleChangeContactMode(activeThread.contact.contact_key, e.target.value)}
                >
                  <option value="manual">{tr("先审后发", "Review First")}</option>
                  <option value="auto_readonly">{tr("允许自动回复", "Allow Auto-Reply")}</option>
                  <option value="blocked">{tr("拉黑拒收", "Blocked")}</option>
                </select>
              </label>
            ) : (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                disabled={updatingContact === (activeThread.peer_address || activeThread.peer_key)}
                onClick={() => handleQuickAddFromThread(activeThread.peer_address || activeThread.peer_key)}
              >
                {tr("+ 加为联系人", "+ Add Contact")}
              </button>
            )}
            {confirmDeleteThreadId === activeThread.thread_id ? (
              <div className="a2a-confirm-del">
                <span className="a2a-sub-hint">{tr("删会话？", "Delete?")}</span>
                <button
                  type="button"
                  className="btn btn-xs btn-danger"
                  disabled={deletingItemKey === `thread:${activeThread.thread_id}`}
                  onClick={() => handleDeleteThread(activeThread.thread_id)}
                >
                  {tr("删除", "Delete")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={() => setConfirmDeleteThreadId("")}
                >
                  {tr("取消", "Cancel")}
                </button>
              </div>
            ) : (
              <button
                type="button"
                className="btn btn-xs btn-ghost a2a-del-btn"
                title={tr("删除整个会话及其本地附件", "Delete this thread and its local attachments")}
                onClick={() => setConfirmDeleteThreadId(activeThread.thread_id)}
              >
                <Icon name="trash" size={14} />
              </button>
            )}
          </div>
        </div>

        {peerCardBio && !pendingCard && (
          <div className="a2a-peer-bio-strip" title={peerCardBio}>
            {peerCardBio}
          </div>
        )}

        {pendingCard && activeThread.contact && (
          <div className="a2a-pending-card-banner">
            <div className="a2a-pending-card-info">
              <div className="a2a-pending-card-title">
                <Icon name="user" size={13} />
                <strong>{tr("对方附带了名片", "Sender attached a profile card")}</strong>
                {pendingCard.display_name ? <span>· {pendingCard.display_name}</span> : null}
                {pendingCard.has_avatar ? <span className="tag-chip">{tr("含头像", "Avatar")}</span> : null}
              </div>
              {pendingCard.bio ? <div className="a2a-pending-card-bio">{pendingCard.bio}</div> : null}
            </div>
            <div className="a2a-pending-card-acts">
              <button
                type="button"
                className="btn btn-xs btn-primary"
                disabled={updatingContact === activeThread.contact.contact_key}
                onClick={() => handleAcceptCard(activeThread.contact.contact_key)}
              >
                {tr("收下名片", "Accept Card")}
              </button>
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                disabled={updatingContact === activeThread.contact.contact_key}
                onClick={() => handleDismissCard(activeThread.contact.contact_key)}
              >
                {tr("忽略", "Dismiss")}
              </button>
            </div>
          </div>
        )}

        <div className="a2a-msg-scroll" ref={msgScrollRef} onClick={handleMailAreaClick}>
          {loadingThreadId === activeThread.thread_id && !(activeThread.messages || []).length && (
            <div className="a2a-sub-hint" style={{ padding: "24px 0", textAlign: "center" }}>
              {tr("正在加载对话内容…", "Loading conversation…")}
            </div>
          )}
          {(activeThread.messages || []).map((m) => {
            const env = m.envelope || {};
            const isOut = m.direction === "out";
            const peerAsst = String(
              (isOut ? env.meta?.recipient_assistant_name : env.meta?.assistant_name) ||
                activeThread.peer_assistant_name ||
                ""
            ).trim();
            const peerDisplay = peerAsst
              ? tr(`${peerAsst}（${peerName}）`, `${peerAsst} (${peerName})`)
              : tr(`${peerName}助理`, `${peerName}'s Assistant`);
            const senderLabel = isOut
              ? m.source === "auto_assistant"
                ? <><Icon name="bolt" size={13} /> {tr(`${assistantLabel} 自动 → ${peerDisplay}`, ` ${assistantLabel} (Auto) → ${peerDisplay}`)}</>
                : <><Icon name="sparkle" size={13} /> {`${assistantLabel} → ${peerDisplay}`}</>
              : <><Icon name="inbox" size={13} /> {`${peerDisplay} → ${assistantLabel}`}</>;
            const bodyText = getUnifiedBody(m);
            const summaryText = getPrimarySummary(m, bodyText);
            const canExpandRaw = hasExpandableRawBody(summaryText, bodyText);
            const isRawExpanded = Boolean(expandedBodyIds[m.id]);
            const showKindChip = env.kind && env.kind !== "reply" && env.kind !== "request";
            const kindEntry = KIND_LABELS[env.kind];
            const statusEntry = env.meta?.status ? STATUS_BADGE_LABELS[env.meta.status] : null;
            const statusLabel = statusEntry ? tr(statusEntry.zh, statusEntry.en) : "";
            const collabRoom = extractCollabRoomFromMessage(m, bodyText, summaryText);

            return (
              <div key={m.id} className={`a2a-msg-card ${isOut ? "is-out" : "is-in"}`}>
                <div className="a2a-msg-meta">
                  <div className="a2a-msg-badges">
                    <strong>{senderLabel}</strong>
                    {showKindChip && <span className="tag-chip">{kindEntry ? tr(kindEntry.zh, kindEntry.en) : env.kind}</span>}
                    {statusLabel && <span className="tag-chip">{statusLabel}</span>}
                    {m.local_status === "policy_held" && (
                      <span className="tag-chip" style={{ color: "var(--coral)" }}>
                        <Icon name="shield" size={14} /> {tr("放行拦截", " Held by Policy")}
                      </span>
                    )}
                    {m.local_status === "handed_off" && (
                      <span className="tag-chip" style={{ color: "var(--indigo)" }}>
                        <Icon name="sparkle" size={13} /> {tr(`已转${assistantLabel}`, ` Sent to ${assistantLabel}`)}
                      </span>
                    )}
                    {m.local_status === "blocked" && <span className="tag-chip"><Icon name="ban" size={14} /> {tr("已拦截", " Blocked")}</span>}
                  </div>
                  <span className="a2a-msg-time">{m.received_at ? fmtRelative(m.received_at) : ""}</span>
                </div>

                <div className="a2a-msg-brief">{summaryText}</div>

                {collabRoom && onOpenCollabRoom && (
                  <div className="a2a-collab-card">
                    <div className="a2a-collab-card-info">
                      <div className="a2a-collab-card-title">
                        <Icon name="users" size={14} />
                        <span>
                          {collabRoom.title ||
                            (collabRoom.guest_mirror
                              ? tr(`${collabRoom.assistant_name || "助理"}的会客厅`, `${collabRoom.assistant_name || "Assistant"}'s Lounge`)
                              : tr("协作 Session 对话", "Collab Session"))}
                        </span>
                        {collabRoom.guest_mirror && (
                          <span className="tag-chip">{tr("会客厅", "Lounge")}</span>
                        )}
                      </div>
                      {(collabRoom.host_name || collabRoom.host_node) && (
                        <div className="a2a-collab-card-sub">
                          {tr("房主：", "Host: ")}
                          {collabRoom.host_name || shortPeerName(collabRoom.host_node)}
                          {collabRoom.host_node ? ` · ${collabRoom.host_node}` : ""}
                        </div>
                      )}
                    </div>
                    <button
                      type="button"
                      className="btn btn-xs btn-primary a2a-collab-open-btn"
                      onClick={() => onOpenCollabRoom(collabRoom)}
                    >
                      {tr("打开对话抽屉", "Open Drawer")} →
                    </button>
                  </div>
                )}

                {renderAttachmentStrip(m.id, m.attachments)}

                {canExpandRaw && (
                  <div className="a2a-raw-wrap">
                    <button
                      type="button"
                      className="a2a-raw-toggle"
                      onClick={() => toggleRawBody(m.id)}
                    >
                      {isRawExpanded
                        ? tr("▾ 收起助理原始正文", "▾ Hide raw assistant body")
                        : tr(`▸ 展开助理原始正文（${bodyText.length} 字）`, `▸ Expand raw assistant body (${bodyText.length} chars)`)}
                    </button>
                    {isRawExpanded && (
                      <div
                        className="a2a-msg-body a2a-raw-body md-body"
                        dangerouslySetInnerHTML={{ __html: renderMarkdown(bodyText) }}
                      />
                    )}
                  </div>
                )}

                {m.owner_note && <div className="a2a-owner-note"><Icon name="bulb" size={14} /> {m.owner_note}</div>}

                <div className="a2a-msg-actions">
                  {!isOut && m.local_status !== "blocked" && (
                    <button
                      type="button"
                      className={`btn btn-xs ${pinnedTargetMsgId === m.id ? "btn-accent" : "btn-ghost"} a2a-quote-trigger`}
                      onClick={() => {
                        if (pinnedTargetMsgId === m.id) {
                          setPinnedTargetMsgId("");
                        } else {
                          setPinnedTargetMsgId(m.id);
                          setTimeout(() => replyInputRef.current?.focus?.(), 40);
                        }
                      }}
                    >
                      {pinnedTargetMsgId === m.id
                        ? <><Icon name="check" size={12} /> {tr("已针对此信", "Targeted")}</>
                        : <><Icon name="pin" size={12} /> {tr("针对此信", "Target This")}</>}
                    </button>
                  )}
                  <span style={{ flex: 1 }} />
                  {confirmDeleteMsgId === m.id ? (
                    <div className="a2a-confirm-del">
                      <span className="a2a-sub-hint">{tr("删此信？", "Delete?")}</span>
                      <button
                        type="button"
                        className="btn btn-xs btn-danger"
                        disabled={deletingItemKey === `msg:${m.id}`}
                        onClick={() => handleDeleteMessage(activeThread.thread_id, m.id)}
                      >
                        {tr("删除", "Delete")}
                      </button>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => setConfirmDeleteMsgId("")}
                      >
                        {tr("取消", "Cancel")}
                      </button>
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost a2a-msg-del-btn"
                      title={tr("删除这封邮件", "Delete this message")}
                      onClick={() => setConfirmDeleteMsgId(m.id)}
                    >
                      <Icon name="trash" size={12} />
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>

        {(() => {
          const inboundMsgs = (activeThread.messages || []).filter((x) => x.direction === "in" && x.local_status !== "blocked");
          const hasInbound = inboundMsgs.length > 0;
          const pinnedMsg = pinnedTargetMsgId ? inboundMsgs.find((x) => x.id === pinnedTargetMsgId) : null;
          const pinnedSnippet = pinnedMsg
            ? String(pinnedMsg.summary || pinnedMsg.for_user || pinnedMsg.envelope?.body || "").replace(/\s+/g, " ").trim().slice(0, 48)
            : "";
          const effMode = hasInbound ? replyActionMode : "reply";
          const isHandoffMode = effMode === "handoff";
          const busy = sending || handingOff || uploadingAtt;

          return (
            <form onSubmit={handleSubmitThreadAction} className="a2a-reply-form">
              {(hasInbound || pinnedMsg) && (
                <div className="a2a-composer-mode-row">
                  {hasInbound && (
                    <div className="a2a-mode-seg" role="tablist" aria-label={tr("操作方式", "Action mode")}>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={!isHandoffMode}
                        className={`a2a-mode-seg-btn ${!isHandoffMode ? "is-active" : ""}`}
                        onClick={() => setReplyActionMode("reply")}
                      >
                        <Icon name="mail" size={12} /> {tr("回信给对方", "Reply to Peer")}
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={isHandoffMode}
                        className={`a2a-mode-seg-btn ${isHandoffMode ? "is-active" : ""}`}
                        onClick={() => setReplyActionMode("handoff")}
                      >
                        <Icon name="sparkle" size={12} /> {tr(`仅交给${assistantLabel}处理`, `Internal Handoff`)}
                      </button>
                    </div>
                  )}
                  {pinnedMsg ? (
                    <div className="a2a-target-chip" title={pinnedSnippet}>
                      <span>
                        {tr("针对：", "Target: ")}
                        {pinnedSnippet || tr("选中来信", "Selected mail")}
                      </span>
                      <button
                        type="button"
                        className="a2a-target-clear"
                        onClick={() => setPinnedTargetMsgId("")}
                        aria-label={tr("恢复默认最新来信", "Reset to latest message")}
                      >
                        <Icon name="close" size={12} />
                      </button>
                    </div>
                  ) : (
                    <span className="a2a-composer-mode-hint">
                      {isHandoffMode
                        ? tr("不对外发信，仅让助理内部查核并向你汇报", "Internal only — assistant reviews & reports to you")
                        : tr("由助理整理并发送回信给对方", "Assistant drafts and sends a reply to peer")}
                    </span>
                  )}
                </div>
              )}

              {!isHandoffMode && replyAttachments.length > 0 && (
                <div className="a2a-staged-row">
                  {replyAttachments.map((a) => (
                    <span key={a.id} className="a2a-staged-chip">
                      <span><Icon name="paperclip" size={14} /> {a.name} ({fmtBytes(a.size)})</span>
                      <button
                        type="button"
                        className="a2a-staged-rm"
                        onClick={() => setReplyAttachments((prev) => prev.filter((x) => x.id !== a.id))}
                        aria-label={tr("移除附件", "Remove attachment")}
                      >
                        <Icon name="close" size={15} />
                      </button>
                    </span>
                  ))}
                </div>
              )}

              <div className="a2a-reply-bar">
                <input
                  ref={replyFileRef}
                  type="file"
                  multiple
                  style={{ display: "none" }}
                  onChange={(e) => {
                    stageSelectedFiles(e.target.files, replyAttachments, setReplyAttachments);
                    e.target.value = "";
                  }}
                />
                <textarea
                  ref={replyInputRef}
                  rows={1}
                  className="a2a-reply-input"
                  value={replyInstruction}
                  onChange={(e) => {
                    setReplyInstruction(e.target.value);
                    resizeReplyInput(e.target);
                  }}
                  onKeyDown={(e) => {
                    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                      e.preventDefault();
                      handleSubmitThreadAction(e);
                    }
                  }}
                  placeholder={
                    isHandoffMode
                      ? tr(
                          `交代${assistantLabel}如何内部处理这封信（可留空直接转交查核）…`,
                          `Tell ${assistantLabel} how to handle internally (blank = inspect & report)…`
                        )
                      : tr(
                          `告诉${assistantLabel}如何回复对方… (Ctrl+Enter)`,
                          `Tell ${assistantLabel} how to reply… (Ctrl+Enter)`
                        )
                  }
                />
                <div className="a2a-reply-bar-acts">
                  {!isHandoffMode && (
                    <>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={uploadingAtt || !a2aState?.configured}
                        onClick={() => replyFileRef.current?.click()}
                        title={tr("附带文件（图片/patch/PDF，单文件 ≤ 8MB）", "Attach files (images/patches/PDF, ≤ 8MB each)")}
                      >
                        <Icon name={uploadingAtt ? "hourglass" : "paperclip"} size={14} />
                      </button>
                      <button
                        type="button"
                        className={`a2a-expect-pill ${replyIncludeCard ? "is-on" : ""}`}
                        aria-pressed={replyIncludeCard}
                        onClick={() => toggleIncludeCard(replyIncludeCard, setReplyIncludeCard)}
                        title={tr("随信夹带你的对外名片（头像/昵称/简介，默认不附带）", "Attach your profile card (avatar/nickname/bio; off by default)")}
                      >
                        {replyIncludeCard ? tr("● 附带名片", "● Card") : tr("○ 附带名片", "○ Card")}
                      </button>
                      <button
                        type="button"
                        className={`a2a-expect-pill ${replyExpectReply ? "is-on" : ""}`}
                        aria-pressed={replyExpectReply}
                        onClick={() => setReplyExpectReply((v) => !v)}
                        title={tr("切换是否期待对方助理继续回复", "Toggle whether you expect the peer assistant to reply")}
                      >
                        {replyExpectReply ? tr("● 等回复", "● Expect Reply") : tr("○ 等回复", "○ Expect Reply")}
                      </button>
                    </>
                  )}
                  <button
                    type="submit"
                    className="btn btn-sm btn-primary"
                    disabled={busy || (!isHandoffMode && !a2aState?.configured)}
                  >
                    {busy
                      ? tr("转交中…", "Working…")
                      : isHandoffMode
                      ? <><Icon name="sparkle" size={13} /> {tr(`交给${assistantLabel}`, `Hand Off`)}</>
                      : <><Icon name="mail" size={13} /> {tr(`让${assistantLabel}回信`, `Reply`)}</>}
                  </button>
                </div>
              </div>
            </form>
          );
        })()}
      </div>
    );
  };

  const isInboxSplit = tab === "inbox" && threads.length > 0;
  const selfAddress = formatDisplayAddress(a2aState?.self_node || "");
  const selfDomain =
    (selfAddress.includes("@") ? selfAddress.split("@")[1] : "") ||
    getRelayApexDomain(a2aState?.relay_url) ||
    "smucloud.com";

  return (
    <div className="modal-backdrop a2a-backdrop" {...backdropHandlers}>
      <div className="modal modal-lg a2a-modal">
        <div className="modal-head a2a-head">
          <div className="a2a-head-left">
            <h3><Icon name="mail" size={14} /> {tr("站内信", " Agent Mail")}</h3>
            {selfAddress ? (
              <button
                type="button"
                className="tag-chip mono a2a-self-pill"
                onClick={() => {
                  navigator.clipboard?.writeText?.(selfAddress);
                  toast?.(tr(`已复制我的地址：${selfAddress}`, `Copied my address: ${selfAddress}`), "ok");
                }}
                title={tr("点击复制你的站内信地址", "Click to copy your Agent Mail address")}
              >
                <span className="a2a-self-label">{tr("我的地址：", "My address: ")}</span>
                {selfAddress}
              </button>
            ) : (
              <span className="tag-chip">{tr("未配置中继", "Relay not configured")}</span>
            )}
          </div>
          {!isCompact && renderTabs("is-inline")}
          <div className="a2a-head-right">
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
                      ? tr("当前：浏览器桌面通知已开启（点击关闭）", "Desktop notifications enabled (click to disable)")
                      : tr("当前：浏览器桌面通知已关闭（点击开启）", "Desktop notifications disabled (click to enable)")
                    : browserNotifPerm === "denied"
                    ? tr("浏览器通知已被站点拦截，请在地址栏权限中放行", "Browser notifications are blocked — allow them in site permissions")
                    : tr("开启浏览器系统通知，来新邮件时弹出桌面提醒", "Enable browser desktop notifications for incoming mail")
                }
              >
                {browserNotifPerm === "granted"
                  ? browserNotifEnabled
                    ? <><Icon name="bell" size={13} /> {tr("通知已开", " Notif On")}</>
                    : <><Icon name="bell-off" size={13} /> {tr("通知已关", " Notif Off")}</>
                  : browserNotifPerm === "denied"
                  ? <><Icon name="ban" size={13} /> {tr("通知被拒", " Blocked")}</>
                  : <><Icon name="bell" size={13} /> {tr("开启通知", " Notify")}</>}
              </button>
            )}
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              disabled={syncing}
              onClick={handleSync}
              title={tr("与中继同步信箱", "Sync mailbox with relay")}
            >
              {syncing ? "…" : <><Icon name="refresh" size={13} /> {tr("同步", " Sync")}</>}
            </button>
            <button
              type="button"
              className={`btn btn-xs ${tab === "compose" ? "btn-accent" : "btn-primary"}`}
              onClick={() => setTab((cur) => (cur === "compose" ? "inbox" : "compose"))}
            >
              {tab === "compose" ? tr("← 回信箱", "← Inbox") : <><Icon name="sparkle" size={13} /> {tr("新邮件", " Compose")}</>}
            </button>
            <button type="button" className="btn btn-xs btn-icon" onClick={onClose} aria-label={tr("关闭", "Close")}>
              <Icon name="close" size={15} />
            </button>
          </div>
        </div>

        {isCompact && renderTabs("is-mobile")}

        <div className={`modal-body a2a-body ${isInboxSplit ? "is-split" : ""}`}>
          {!a2aState?.configured && (
            <div className="a2a-warn-banner">
              {tr("当前节点尚未配置 ", "This node has not configured ")}
              <code>relay.json</code>
              {tr("，配置公网中继后即可与其他节点助理互通。", ". Configure a relay server to exchange messages with peer assistants.")}
            </div>
          )}

          {tab === "inbox" && (
            threads.length === 0 ? (
              <div className="a2a-empty-box">
                <div className="a2a-empty-text">
                  {tr(
                    `信箱还是空的。可以随时吩咐${assistantLabel}给同中继上的其他节点助理发一封信。`,
                    `Your mailbox is empty. Tell ${assistantLabel} to message another node's assistant on the same relay anytime.`
                  )}
                </div>
                <button type="button" className="btn btn-sm btn-primary" onClick={() => setTab("compose")}>
                  <Icon name="sparkle" size={13} /> {tr(`指示${assistantLabel}发信`, ` Instruct ${assistantLabel} to Send`)}
                </button>
              </div>
            ) : isCompact ? (
              mobileDetailOpen ? renderThreadDetail() : renderThreadList()
            ) : (
              <div className="a2a-inbox-grid">
                {renderThreadList()}
                {renderThreadDetail()}
              </div>
            )
          )}

          {tab === "compose" && (
            <form onSubmit={handleInstructCompose} className="a2a-compose-form">
              <div className="a2a-sub-hint">
                {tr(
                  `只需用自然语言交代意图，${assistantLabel}会结合本机实情直接拟定并发送给对方助理，无需手工拆写格式。`,
                  `Just describe your intent in plain language — ${assistantLabel} will draft and send the message using local context automatically.`
                )}
              </div>
              <div>
                <label className="field-label">{tr("收件人地址", "Recipient Address")}</label>
                <div className="a2a-compose-to-row">
                  <input
                    type="text"
                    value={newTo}
                    onChange={(e) => setNewTo(e.target.value)}
                    placeholder={tr(`如 alice@${selfDomain}`, `e.g., alice@${selfDomain}`)}
                  />
                  <select value={newKind} onChange={(e) => setNewKind(e.target.value)}>
                    <option value="request">{tr("请求", "Request")}</option>
                    <option value="notify">{tr("通知", "Notify")}</option>
                  </select>
                </div>
                <div className="a2a-sub-hint" style={{ marginTop: 6 }}>
                  {tr(
                    `填写对方完整地址（同域 @${selfDomain} 可省略后缀，只填前缀会自动补全）。`,
                    `Enter full address (same-domain @${selfDomain} suffix can be omitted).`
                  )}
                </div>
                {selectableContacts.length > 0 ? (
                  <div className="a2a-compose-contacts-box">
                    <span className="a2a-compose-contacts-label">{tr("从已有联系人选择：", "Pick from contacts:")}</span>
                    <div className="a2a-peer-chips">
                      {selectableContacts.map((c) => {
                        const targetAddr = pickContactSendTarget(c);
                        const displayAddr = formatDisplayAddress(c.address || c.node_id);
                        const selected =
                          newTo.trim().toLowerCase() === String(targetAddr || "").toLowerCase() ||
                          newTo.trim().toLowerCase() === String(c.node_id || "").toLowerCase();
                        return (
                          <button
                            key={c.contact_key}
                            type="button"
                            className={`btn btn-xs ${selected ? "btn-primary" : "btn-ghost"}`}
                            onClick={() => setNewTo(targetAddr)}
                            title={displayAddr || targetAddr}
                          >
                            {c.alias ? `${c.alias} (${displayAddr || c.node_id})` : displayAddr || c.node_id}
                          </button>
                        );
                      })}
                    </div>
                  </div>
                ) : (
                  <div className="a2a-sub-hint" style={{ marginTop: 6 }}>
                    {tr("暂无联系人，可直接输入对方地址发信，或", "No contacts yet — enter an address directly, or ")}{" "}
                    <button
                      type="button"
                      className="a2a-inline-link"
                      onClick={() => {
                        setTab("contacts");
                        setAddingContact(true);
                      }}
                    >
                      {tr("去联系人列表添加", "add one in Contacts")}
                    </button>
                    {tr("。", ".")}
                  </div>
                )}
              </div>

              <div>
                <label className="field-label">
                  {tr(`给${assistantLabel}的发信指示`, `Instruction for ${assistantLabel}`)}
                </label>
                <textarea
                  rows={5}
                  value={newInstruction}
                  onChange={(e) => setNewInstruction(e.target.value)}
                  onKeyDown={(e) => {
                    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                      e.preventDefault();
                      handleInstructCompose(e);
                    }
                  }}
                  placeholder={tr("告诉助理要跟对方沟通什么…", "What should your assistant ask or send…")}
                />
              </div>

              <div>
                <input
                  ref={composeFileRef}
                  type="file"
                  multiple
                  style={{ display: "none" }}
                  onChange={(e) => {
                    stageSelectedFiles(e.target.files, newAttachments, setNewAttachments);
                    e.target.value = "";
                  }}
                />
                {newAttachments.length > 0 && (
                  <div className="a2a-staged-row" style={{ marginBottom: 8 }}>
                    {newAttachments.map((a) => (
                      <span key={a.id} className="a2a-staged-chip">
                        <span><Icon name="paperclip" size={14} /> {a.name} ({fmtBytes(a.size)})</span>
                        <button
                          type="button"
                          className="a2a-staged-rm"
                          onClick={() => setNewAttachments((prev) => prev.filter((x) => x.id !== a.id))}
                          aria-label={tr("移除附件", "Remove attachment")}
                        >
                          <Icon name="close" size={15} />
                        </button>
                      </span>
                    ))}
                  </div>
                )}
              </div>

              <div className="a2a-reply-foot">
                <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    disabled={uploadingAtt || !a2aState?.configured}
                    onClick={() => composeFileRef.current?.click()}
                  >
                    {uploadingAtt ? tr("上传中…", "Uploading…") : <><Icon name="paperclip" size={13} /> {tr("附带文件", " Attach Files")}</>}
                  </button>
                  <button
                    type="button"
                    className={`a2a-expect-pill ${newIncludeCard ? "is-on" : ""}`}
                    aria-pressed={newIncludeCard}
                    onClick={() => toggleIncludeCard(newIncludeCard, setNewIncludeCard)}
                    title={tr("可选勾选：随信夹带你的对外名片（≤8.5KB，默认不附带）", "Optional: attach your profile card (≤8.5KB, off by default)")}
                  >
                    {newIncludeCard ? tr("● 附带我的名片", "● Attach My Card") : tr("○ 附带我的名片", "○ Attach My Card")}
                  </button>
                  {newKind !== "notify" && (
                    <button
                      type="button"
                      className={`a2a-expect-pill ${newExpectReply ? "is-on" : ""}`}
                      aria-pressed={newExpectReply}
                      onClick={() => setNewExpectReply((v) => !v)}
                    >
                      {newExpectReply
                        ? tr("● 期待对方助理回复", "● Expect Peer Reply")
                        : tr("○ 期待对方助理回复", "○ Expect Peer Reply")}
                    </button>
                  )}
                </div>
                <button
                  type="submit"
                  className="btn btn-sm btn-primary"
                  disabled={sending || uploadingAtt || !a2aState?.configured}
                >
                  {sending ? tr("转交中…", "Sending…") : <><Icon name="sparkle" size={13} /> {tr(`交给${assistantLabel}发信`, ` Send via ${assistantLabel}`)}</>}
                </button>
              </div>
            </form>
          )}

          {tab === "contacts" && (
            <div className="a2a-list-stack">
              <input
                ref={profileAvatarInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) handleUploadMyAvatar(f);
                  e.target.value = "";
                }}
              />
              <input
                ref={contactAvatarInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                style={{ display: "none" }}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  const ck = contactAvatarTargetRef.current;
                  if (f && ck) handleUploadContactAvatar(ck, f);
                  e.target.value = "";
                }}
              />

              {/* Compact collapsible My Profile Card ("我的名片") */}
              <div className={`a2a-my-profile-card ${profileOpen ? "is-open" : ""}`}>
                <div className="a2a-my-profile-head">
                  <div className="a2a-my-profile-left">
                    <ContactAvatar
                      avatarUrl={myProfile?.avatar_url || ""}
                      fallbackName={myProfile?.display_name || selfAddress || "我"}
                      mode="auto_readonly"
                      undercover={undercover}
                      size="md"
                    />
                    <div className="a2a-my-profile-summary">
                      <div className="a2a-my-profile-title-row">
                        <strong>{myProfile?.display_name || tr("我的对外名片", "My Profile Card")}</strong>
                        <span className="tag-chip">
                          {myProfile?.ready ? tr("已就绪", "Ready") : tr("未设置", "Not Set")}
                        </span>
                        {myProfile?.has_avatar && myProfile?.avatar_size > 0 && (
                          <span className="a2a-sub-hint mono">{(myProfile.avatar_size / 1024).toFixed(1)} KB</span>
                        )}
                      </div>
                      <div className="a2a-my-profile-bio">
                        {myProfile?.bio ||
                          tr(
                            "仅保存在本机 data/a2a_profile.json；发信勾选「附带我的名片」时才会发送给对方。",
                            "Stored locally; only sent when you opt into \"Attach My Card\"."
                          )}
                      </div>
                    </div>
                  </div>
                  <button
                    type="button"
                    className={`btn btn-xs ${profileOpen ? "btn-accent" : "btn-ghost"}`}
                    onClick={() => setProfileOpen((v) => !v)}
                  >
                    {profileOpen ? tr("收起", "Done") : <><Icon name="edit" size={13} /> {tr("编辑名片", "Edit Card")}</>}
                  </button>
                </div>

                {profileOpen && (
                  <form className="a2a-my-profile-body" onSubmit={handleSaveMyProfile}>
                    <div className="a2a-profile-avatar-bar">
                      <span className="a2a-edit-label">{tr("头像", "Avatar")}</span>
                      <div className="a2a-profile-avatar-acts">
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          disabled={uploadingAvatarKey === "_self"}
                          onClick={() => profileAvatarInputRef.current?.click()}
                        >
                          {uploadingAvatarKey === "_self" ? tr("处理中…", "Working…") : tr("上传 PNG/JPG/WebP", "Upload Image")}
                        </button>
                        <button
                          type="button"
                          className="btn btn-xs btn-ghost"
                          disabled={uploadingAvatarKey === "_self"}
                          onClick={handleUseAssistantAvatar}
                        >
                          {tr("一键用助理头像", "Use Assistant Avatar")}
                        </button>
                        {myProfile?.has_avatar && (
                          <button
                            type="button"
                            className="btn btn-xs btn-ghost"
                            disabled={uploadingAvatarKey === "_self"}
                            onClick={handleClearMyAvatar}
                          >
                            {tr("清除", "Clear")}
                          </button>
                        )}
                      </div>
                    </div>
                    <div className="a2a-add-contact-grid">
                      <div>
                        <label className="field-label">{tr("对外昵称（≤48 字）", "Display Name (≤48 chars)")}</label>
                        <input
                          type="text"
                          maxLength={48}
                          value={profileNameDraft}
                          onChange={(e) => setProfileNameDraft(e.target.value)}
                          placeholder={tr("对方看到的你的昵称", "Nickname shown to peers")}
                        />
                      </div>
                      <div>
                        <label className="field-label">
                          {tr(`一句话简介（${profileBioDraft.length}/120）`, `Short Bio (${profileBioDraft.length}/120)`)}
                        </label>
                        <input
                          type="text"
                          maxLength={120}
                          value={profileBioDraft}
                          onChange={(e) => setProfileBioDraft(e.target.value)}
                          placeholder={tr("一句话介绍自己或协作方向", "One-line intro or focus")}
                        />
                      </div>
                    </div>
                    <div className="a2a-add-contact-foot">
                      <span className="a2a-sub-hint">
                        {tr("头像自动压缩为 96×96 静态 WebP（≤6KB），禁 SVG/GIF 与外链。", "Auto-compressed to 96×96 static WebP (≤6KB); no SVG/GIF or external URLs.")}
                      </span>
                      <button type="submit" className="btn btn-xs btn-primary" disabled={savingProfile}>
                        {savingProfile ? tr("保存中…", "Saving…") : tr("保存名片", "Save Card")}
                      </button>
                    </div>
                  </form>
                )}
              </div>

              <div className="a2a-contacts-toolbar">
                <input
                  type="search"
                  className="a2a-search-input a2a-contacts-search"
                  value={contactSearch}
                  onChange={(e) => setContactSearch(e.target.value)}
                  placeholder={tr("搜索地址、别名或备注…", "Search address, alias or note…")}
                />
                <button
                  type="button"
                  className={`btn btn-xs ${addingContact ? "btn-ghost" : "btn-primary"}`}
                  onClick={() => setAddingContact((v) => !v)}
                >
                  {addingContact ? tr("收起表单", "Cancel") : tr("+ 添加联系人", "+ Add Contact")}
                </button>
              </div>

              {addingContact && (
                <form className="a2a-add-contact-card" onSubmit={handleAddContact}>
                  <div className="a2a-add-contact-title">{tr("添加新联系人", "Add New Contact")}</div>
                  <div className="a2a-add-contact-grid">
                    <div>
                      <label className="field-label">{tr("对方地址 *", "Contact Address *")}</label>
                      <input
                        type="text"
                        autoFocus
                        value={newContactAddr}
                        onChange={(e) => setNewContactAddr(e.target.value)}
                        placeholder={tr(`如 alice@${selfDomain}`, `e.g., alice@${selfDomain}`)}
                      />
                    </div>
                    <div>
                      <label className="field-label">{tr("本地别名", "Local Alias")}</label>
                      <input
                        type="text"
                        maxLength={48}
                        value={newContactAlias}
                        onChange={(e) => setNewContactAlias(e.target.value)}
                        placeholder={tr("仅本机展示（可选）", "Local display name (optional)")}
                      />
                    </div>
                    <div>
                      <label className="field-label">{tr("备注", "Note")}</label>
                      <input
                        type="text"
                        maxLength={200}
                        value={newContactNote}
                        onChange={(e) => setNewContactNote(e.target.value)}
                        placeholder={tr("协作方向或说明（可选）", "Role or context (optional)")}
                      />
                    </div>
                    <div>
                      <label className="field-label">{tr("默认策略", "Default Policy")}</label>
                      <select value={newContactMode} onChange={(e) => setNewContactMode(e.target.value)}>
                        <option value="manual">{tr("先审后发（默认）", "Review First (Default)")}</option>
                        <option value="auto_readonly">{tr("允许自动回复", "Allow Auto-Reply")}</option>
                        <option value="blocked">{tr("拉黑拒收", "Blocked")}</option>
                      </select>
                    </div>
                  </div>
                  <div className="a2a-add-contact-foot">
                    <span className="a2a-sub-hint">
                      {tr(
                        `支持完整地址（同域 @${selfDomain} 可省略后缀，只填前缀会自动补全）。`,
                        `Full address supported (same-domain @${selfDomain} suffix can be omitted).`
                      )}
                    </span>
                    <div style={{ display: "flex", gap: 6 }}>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => setAddingContact(false)}
                      >
                        {tr("取消", "Cancel")}
                      </button>
                      <button
                        type="submit"
                        className="btn btn-xs btn-primary"
                        disabled={savingNewContact || !newContactAddr.trim()}
                      >
                        {savingNewContact ? tr("添加中…", "Adding…") : tr("保存联系人", "Save Contact")}
                      </button>
                    </div>
                  </div>
                </form>
              )}

              <div className="a2a-sub-hint">
                {tr(
                  "联系人可用于发信快速选择及独立配置自动回复策略（默认「先审后发」；开启「允许自动回复」后仅满足放行标准时自动代回，不满足则转你确认）。",
                  "Contacts can be picked quickly when composing and hold per-contact reply policies (default \"Review First\"; \"Allow Auto-Reply\" only replies automatically when the allow-rule matches)."
                )}
              </div>

              {filteredContacts.length === 0 ? (
                <div className="a2a-empty-box">
                  <div className="a2a-empty-text">
                    {contacts.length === 0
                      ? tr("通讯录还是空的。点击上方「+ 添加联系人」主动添加，或收到对方来信时自动收录。", "Your contacts book is empty. Click \"+ Add Contact\" above, or contacts will be added automatically when you receive mail.")
                      : tr("没有匹配的联系人。", "No contacts match your search.")}
                  </div>
                  {contacts.length === 0 && !addingContact && (
                    <button type="button" className="btn btn-sm btn-primary" onClick={() => setAddingContact(true)}>
                      {tr("+ 添加第一个联系人", "+ Add First Contact")}
                    </button>
                  )}
                </div>
              ) : (
                <div className="a2a-contacts-directory">
                  {filteredContacts.map((c) => {
                    const ck = c.contact_key;
                    const displayAddr = formatDisplayAddress(c.address || c.node_id);
                    const displayName = c.alias || c.card_display_name || c.node_id || displayAddr;
                    const isExpanded = expandedContactKey === ck;
                    const isConfirmDel = confirmDeleteKey === ck;
                    const modeEntry = MODE_LABELS[c.reply_mode] || MODE_LABELS.manual;
                    const currentRule = Object.prototype.hasOwnProperty.call(ruleDrafts, ck)
                      ? ruleDrafts[ck]
                      : c.allow_rule || "";
                    const ruleDirty = currentRule.trim() !== String(c.allow_rule || "").trim();
                    const currentAlias = Object.prototype.hasOwnProperty.call(aliasDrafts, ck)
                      ? aliasDrafts[ck]
                      : c.alias || "";
                    const aliasDirty = currentAlias.trim() !== String(c.alias || "").trim();
                    const currentNote = Object.prototype.hasOwnProperty.call(noteDrafts, ck)
                      ? noteDrafts[ck]
                      : c.note || "";
                    const noteDirty = currentNote.trim() !== String(c.note || "").trim();

                    return (
                      <div key={ck} className={`a2a-contact-card ${isExpanded ? "is-expanded" : ""}`}>
                        <div className="a2a-contact-row">
                          <div className="a2a-contact-top">
                            <ContactAvatar
                              avatarUrl={c.avatar_url || ""}
                              fallbackName={displayName}
                              mode={c.reply_mode || "manual"}
                              undercover={undercover}
                              size="md"
                            />
                            <div className="a2a-contact-main">
                              <div className="a2a-contact-title-line">
                                <span className="a2a-contact-name">{displayName}</span>
                                <span className={`a2a-mode-pill mode-${c.reply_mode || "manual"}`}>
                                  {tr(modeEntry.zh, modeEntry.en)}
                                </span>
                              </div>
                              {displayAddr && displayAddr !== displayName && (
                                <div className="a2a-contact-addr mono" title={displayAddr}>{displayAddr}</div>
                              )}
                              {c.card_bio ? (
                                <div className="a2a-contact-bio-preview" title={c.card_bio}>{c.card_bio}</div>
                              ) : null}
                              <div className="a2a-contact-sub-line">
                                {c.assistant_name ? (
                                  <span>{tr(`助理：${c.assistant_name}`, `Assistant: ${c.assistant_name}`)}</span>
                                ) : null}
                                <span>
                                  {(c.received_count || 0) > 0
                                    ? tr(`收信 ${c.received_count} 封`, `${c.received_count} received`)
                                    : tr("手动添加", "Added manually")}
                                </span>
                                {c.last_seen_at ? <span>{fmtRelative(c.last_seen_at)}</span> : null}
                              </div>
                              {c.note && !isExpanded ? <div className="a2a-contact-note-preview"><Icon name="file-text" size={13} /> {c.note}</div> : null}
                            </div>
                          </div>

                          <div className="a2a-contact-actions">
                            {isConfirmDel ? (
                              <div className="a2a-confirm-del">
                                <span className="a2a-sub-hint">{tr("确认移除？", "Remove?")}</span>
                                <button
                                  type="button"
                                  className="btn btn-xs btn-danger"
                                  disabled={updatingContact === ck}
                                  onClick={() => handleDeleteContact(ck, displayName)}
                                >
                                  {tr("删除", "Confirm")}
                                </button>
                                <button
                                  type="button"
                                  className="btn btn-xs btn-ghost"
                                  onClick={() => setConfirmDeleteKey("")}
                                >
                                  {tr("取消", "Cancel")}
                                </button>
                              </div>
                            ) : (
                              <>
                                {c.reply_mode !== "blocked" && (
                                  <button
                                    type="button"
                                    className="btn btn-xs btn-primary a2a-contact-send-btn"
                                    onClick={() => {
                                      setNewTo(pickContactSendTarget(c, a2aState?.relay_url));
                                      setTab("compose");
                                    }}
                                  >
                                    <Icon name="mail" size={14} /> {tr("发信", "Mail")}
                                  </button>
                                )}
                                <button
                                  type="button"
                                  className={`btn btn-xs ${isExpanded ? "btn-accent" : "btn-ghost"}`}
                                  onClick={() => setExpandedContactKey(isExpanded ? "" : ck)}
                                >
                                  {isExpanded ? tr("收起", "Done") : <><Icon name="settings" size={13} /> {tr("设置", "Edit")}</>}
                                </button>
                                <button
                                  type="button"
                                  className="btn btn-xs btn-ghost a2a-del-btn"
                                  title={tr("从通讯录移除（保留历史信件）", "Remove from contacts (keeps mail history)")}
                                  onClick={() => setConfirmDeleteKey(ck)}
                                >
                                  <Icon name="trash" size={15} />
                                </button>
                              </>
                            )}
                          </div>
                        </div>

                        {c.pending_card && (
                          <div className="a2a-pending-card-banner is-inline">
                            <div className="a2a-pending-card-info">
                              <div className="a2a-pending-card-title">
                                <Icon name="user" size={13} />
                                <strong>{tr("对方附带了名片", "Attached profile card")}</strong>
                                {c.pending_card.display_name ? <span>· {c.pending_card.display_name}</span> : null}
                                {c.pending_card.has_avatar ? <span className="tag-chip">{tr("含头像", "Avatar")}</span> : null}
                              </div>
                              {c.pending_card.bio ? <div className="a2a-pending-card-bio">{c.pending_card.bio}</div> : null}
                            </div>
                            <div className="a2a-pending-card-acts">
                              <button
                                type="button"
                                className="btn btn-xs btn-primary"
                                disabled={updatingContact === ck}
                                onClick={() => handleAcceptCard(ck)}
                              >
                                {tr("收下名片", "Accept")}
                              </button>
                              <button
                                type="button"
                                className="btn btn-xs btn-ghost"
                                disabled={updatingContact === ck}
                                onClick={() => handleDismissCard(ck)}
                              >
                                {tr("忽略", "Dismiss")}
                              </button>
                            </div>
                          </div>
                        )}

                        {isExpanded && (
                          <div className="a2a-contact-drawer">
                            <div className="a2a-contact-edit-grid">
                              <div className="a2a-alias-row">
                                <span className="a2a-edit-label">{tr("头像", "Avatar")}</span>
                                <div className="a2a-profile-avatar-acts">
                                  <span className="a2a-sub-hint">
                                    {c.has_custom_avatar
                                      ? tr("本地自定（不被名片覆盖）", "Custom local")
                                      : c.has_card_avatar
                                      ? tr("来自对方名片", "From peer card")
                                      : tr("默认首字母", "Default initial")}
                                  </span>
                                  <button
                                    type="button"
                                    className="btn btn-xs btn-ghost"
                                    disabled={uploadingAvatarKey === ck}
                                    onClick={() => {
                                      contactAvatarTargetRef.current = ck;
                                      contactAvatarInputRef.current?.click();
                                    }}
                                  >
                                    {uploadingAvatarKey === ck ? tr("处理中…", "Working…") : tr("覆盖头像", "Override")}
                                  </button>
                                  {(c.has_custom_avatar || c.has_card_avatar) && (
                                    <button
                                      type="button"
                                      className="btn btn-xs btn-ghost"
                                      disabled={uploadingAvatarKey === ck}
                                      onClick={() => handleClearContactAvatar(ck)}
                                    >
                                      {tr("清除头像", "Clear")}
                                    </button>
                                  )}
                                </div>
                              </div>
                              <div className="a2a-alias-row">
                                <span className="a2a-edit-label">{tr("策略", "Policy")}</span>
                                <select
                                  value={c.reply_mode}
                                  disabled={updatingContact === ck}
                                  onChange={(e) => handleChangeContactMode(ck, e.target.value)}
                                >
                                  <option value="manual">{tr("先审后发", "Review First")}</option>
                                  <option value="auto_readonly">{tr("允许自动回复", "Allow Auto-Reply")}</option>
                                  <option value="blocked">{tr("拉黑拒收", "Blocked")}</option>
                                </select>
                              </div>

                              <div className="a2a-alias-row">
                                <span className="a2a-edit-label">{tr("别名", "Alias")}</span>
                                <input
                                  type="text"
                                  maxLength={48}
                                  value={currentAlias}
                                  onChange={(e) => setAliasDrafts((prev) => ({ ...prev, [ck]: e.target.value }))}
                                  onKeyDown={(e) => {
                                    if (e.key === "Enter" && aliasDirty) {
                                      e.preventDefault();
                                      handleSaveAlias(ck, currentAlias);
                                    }
                                  }}
                                  placeholder={tr(`本地备注名（默认 ${c.node_id}）`, `Local alias (default: ${c.node_id})`)}
                                />
                                <button
                                  type="button"
                                  className={`btn btn-xs ${aliasDirty ? "btn-primary" : "btn-ghost"}`}
                                  disabled={updatingContact === ck || !aliasDirty}
                                  onClick={() => handleSaveAlias(ck, currentAlias)}
                                >
                                  {aliasDirty ? tr("保存", "Save") : <Icon name="check" size={13} />}
                                </button>
                              </div>

                              <div className="a2a-alias-row">
                                <span className="a2a-edit-label">{tr("备注", "Note")}</span>
                                <input
                                  type="text"
                                  maxLength={200}
                                  value={currentNote}
                                  onChange={(e) => setNoteDrafts((prev) => ({ ...prev, [ck]: e.target.value }))}
                                  onKeyDown={(e) => {
                                    if (e.key === "Enter" && noteDirty) {
                                      e.preventDefault();
                                      handleSaveNote(ck, currentNote);
                                    }
                                  }}
                                  placeholder={tr("记录协作关系或用途…", "Add context or notes…")}
                                />
                                <button
                                  type="button"
                                  className={`btn btn-xs ${noteDirty ? "btn-primary" : "btn-ghost"}`}
                                  disabled={updatingContact === ck || !noteDirty}
                                  onClick={() => handleSaveNote(ck, currentNote)}
                                >
                                  {noteDirty ? tr("保存", "Save") : <Icon name="check" size={13} />}
                                </button>
                              </div>
                            </div>

                            {c.reply_mode !== "blocked" && (
                              <div className="a2a-rule-box">
                                <div className="a2a-rule-head">
                                  <span><Icon name="shield" size={14} /> {tr("自动回复放行标准", " Auto-Reply Allow Rule")}</span>
                                  <div className="a2a-preset-row">
                                    {ALLOW_RULE_PRESETS.map((pr) => (
                                      <button
                                        key={pr.key}
                                        type="button"
                                        className="btn btn-xs btn-ghost"
                                        onClick={() => setRuleDrafts((prev) => ({ ...prev, [ck]: tr(pr.textZh, pr.textEn) }))}
                                      >
                                        + {tr(pr.labelZh, pr.labelEn)}
                                      </button>
                                    ))}
                                  </div>
                                </div>
                                <textarea
                                  rows={2}
                                  value={currentRule}
                                  onChange={(e) => setRuleDrafts((prev) => ({ ...prev, [ck]: e.target.value }))}
                                  placeholder={tr("留空用默认规则（仅放行问候与确认）", "Blank = default (greetings & acks only)")}
                                />
                                <div className="a2a-handoff-acts">
                                  <button
                                    type="button"
                                    className={`btn btn-xs ${ruleDirty ? "btn-primary" : "btn-ghost"}`}
                                    disabled={updatingContact === ck || !ruleDirty}
                                    onClick={() => handleSaveAllowRule(ck, currentRule)}
                                  >
                                    {updatingContact === ck
                                      ? tr("保存中…", "Saving…")
                                      : ruleDirty
                                      ? tr("保存标准", "Save Rule")
                                      : <><Icon name="check" size={13} /> {tr("已保存", " Saved")}</>}
                                  </button>
                                </div>
                              </div>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {tab === "activity" && (
            <div className="a2a-list-stack" onClick={handleMailAreaClick}>
              {activityLog.length > 0 && (
                <div className="a2a-activity-bar">
                  <span className="a2a-sub-hint">
                    {tr(`共保留最近 ${activityLog.length} 条记录`, `Showing ${activityLog.length} recent record(s)`)}
                  </span>
                  {confirmCleanupKey === "activity_top" ? (
                    <div className="a2a-confirm-del">
                      <span className="a2a-sub-hint">{tr("确认清空？", "Clear all?")}</span>
                      <button
                        type="button"
                        className="btn btn-xs btn-danger"
                        disabled={cleanupBusy === "activity_log"}
                        onClick={() => handleRunCleanup("activity_log")}
                      >
                        {tr("清空", "Clear")}
                      </button>
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        onClick={() => setConfirmCleanupKey("")}
                      >
                        {tr("取消", "Cancel")}
                      </button>
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      onClick={() => setConfirmCleanupKey("activity_top")}
                    >
                      <Icon name="trash" size={12} /> {tr("清空记录", "Clear Log")}
                    </button>
                  )}
                </div>
              )}
              {activityLog.length === 0 ? (
                <div className="a2a-empty-box">{tr("暂无处理记录。", "No activity logs yet.")}</div>
              ) : (
                activityLog.map((item) => {
                  const rawMeta = ACTIVITY_META[item.action];
                  const meta = rawMeta
                    ? { icon: rawMeta.icon, label: tr(rawMeta.zh, rawMeta.en), color: rawMeta.color }
                    : { icon: "", label: item.action, color: "var(--text)" };
                  const actorEntry = ACTOR_LABELS[item.actor];
                  const bodyText = getUnifiedBody(item);
                  const summaryText = getPrimarySummary(item, bodyText);
                  const canExpand = hasExpandableRawBody(summaryText, bodyText);
                  const expanded = Boolean(expandedBodyIds[item.id]);
                  return (
                    <div key={item.id} className="a2a-msg-card is-activity">
                      <div className="a2a-msg-meta">
                        <div className="a2a-msg-badges">
                          <strong className="ui-inline" style={{ color: meta.color }}>
                            {meta.icon ? <Icon name={meta.icon} size={13} /> : null}
                            {meta.label}
                          </strong>
                          <span className="tag-chip">
                            {actorEntry?.icon ? <Icon name={actorEntry.icon} size={12} /> : null} {actorEntry ? tr(actorEntry.zh, actorEntry.en) : item.actor}
                          </span>
                          <span className="tag-chip mono">{formatDisplayAddress(item.peer)}</span>
                        </div>
                        <span className="a2a-msg-time">{item.ts ? fmtRelative(item.ts) : ""}</span>
                      </div>
                      <div className="a2a-msg-brief">{summaryText}</div>
                      {canExpand && (
                        <div className="a2a-raw-wrap">
                          <button type="button" className="a2a-raw-toggle" onClick={() => toggleRawBody(item.id)}>
                            {expanded
                              ? tr("▾ 收起助理原始正文", "▾ Hide raw assistant body")
                              : tr(`▸ 展开助理原始正文（${bodyText.length} 字）`, `▸ Expand raw assistant body (${bodyText.length} chars)`)}
                          </button>
                          {expanded && (
                            <div
                              className="a2a-msg-body a2a-raw-body md-body"
                              dangerouslySetInnerHTML={{ __html: renderMarkdown(bodyText) }}
                            />
                          )}
                        </div>
                      )}
                      {item.note && <div className="a2a-owner-note">{item.note}</div>}
                      {item.thread_id && (
                        <div className="a2a-msg-actions">
                          <button type="button" className="btn btn-xs btn-ghost" onClick={() => openThread(item.thread_id)}>
                            {tr("查看会话 →", "View Thread →")}
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>
          )}

          {tab === "cleanup" && (
            <div className="a2a-list-stack a2a-cleanup-pane">
              <div className="a2a-cleanup-card">
                <div className="a2a-cleanup-card-head">
                  <strong>{tr("存储占用概览", "Storage Overview")}</strong>
                  <button
                    type="button"
                    className="btn btn-xs btn-ghost"
                    disabled={loadingStorage}
                    onClick={loadStorageStats}
                  >
                    <Icon name="refresh" size={12} /> {loadingStorage ? tr("刷新中…", "Refreshing…") : tr("刷新", "Refresh")}
                  </button>
                </div>
                {storageStats ? (
                  <div className="a2a-storage-grid">
                    <div className="a2a-storage-tile">
                      <span className="a2a-storage-label">{tr("邮件 / 会话", "Messages / Threads")}</span>
                      <strong className="a2a-storage-val mono">
                        {storageStats.message_count} / {storageStats.max_messages}
                      </strong>
                      <span className="a2a-storage-sub">
                        {tr(`${storageStats.thread_count} 个会话 · ${storageStats.protected_count} 封受保护`, `${storageStats.thread_count} threads · ${storageStats.protected_count} protected`)}
                      </span>
                    </div>
                    <div className="a2a-storage-tile">
                      <span className="a2a-storage-label">{tr("本地附件缓存", "Local Attachments")}</span>
                      <strong className="a2a-storage-val mono">{fmtBytes(storageStats.attachment_bytes)}</strong>
                      <span className="a2a-storage-sub">
                        {tr(`${storageStats.attachment_files} 个文件`, `${storageStats.attachment_files} file(s)`)}
                        {storageStats.orphan_attachment_files > 0
                          ? tr(` · 含 ${storageStats.orphan_attachment_files} 个孤儿`, ` · ${storageStats.orphan_attachment_files} orphan`)
                          : ""}
                      </span>
                    </div>
                    <div className="a2a-storage-tile">
                      <span className="a2a-storage-label">{tr("索引与记录", "Index & Activity")}</span>
                      <strong className="a2a-storage-val mono">{fmtBytes(storageStats.store_bytes)}</strong>
                      <span className="a2a-storage-sub">
                        {tr(`活动记录 ${storageStats.activity_count} 条`, `${storageStats.activity_count} activity log(s)`)}
                      </span>
                    </div>
                    <div className="a2a-storage-tile">
                      <span className="a2a-storage-label">{tr("合计占用", "Total Disk")}</span>
                      <strong className="a2a-storage-val mono">{fmtBytes(storageStats.total_bytes)}</strong>
                      <span className="a2a-storage-sub">
                        {storageStats.staged_files > 0
                          ? tr(`待发暂存 ${storageStats.staged_files} 个`, `${storageStats.staged_files} staged`)
                          : tr("无残留暂存", "No staged leftovers")}
                      </span>
                    </div>
                  </div>
                ) : (
                  <div className="a2a-sub-hint">{tr("正在读取存储统计…", "Loading storage stats…")}</div>
                )}
              </div>

              <div className="a2a-cleanup-card">
                <div className="a2a-cleanup-card-head">
                  <strong>{tr("自动清理策略", "Auto-Cleanup Policy")}</strong>
                  {storageStats?.retention?.last_auto_cleanup_at && (
                    <span className="a2a-sub-hint">
                      {tr("上次巡检：", "Last sweep: ")}
                      {fmtRelative(storageStats.retention.last_auto_cleanup_at)}
                    </span>
                  )}
                </div>
                <div className="a2a-retention-grid">
                  <label className="a2a-retention-row">
                    <span>{tr("自动清理过期已读邮件", "Auto-delete old read mail")}</span>
                    <select
                      disabled={savingRetention || !storageStats}
                      value={String(storageStats?.retention?.auto_cleanup_days ?? 30)}
                      onChange={(e) => handleUpdateRetention({ auto_cleanup_days: Number(e.target.value) })}
                    >
                      <option value="0">{tr("关闭", "Off")}</option>
                      <option value="7">{tr("7 天前", "Older than 7 days")}</option>
                      <option value="14">{tr("14 天前", "Older than 14 days")}</option>
                      <option value="30">{tr("30 天前（默认）", "Older than 30 days (Default)")}</option>
                      <option value="90">{tr("90 天前", "Older than 90 days")}</option>
                    </select>
                  </label>
                  <label className="a2a-retention-row">
                    <span>{tr("自动清理本地附件缓存", "Auto-prune local attachment cache")}</span>
                    <select
                      disabled={savingRetention || !storageStats}
                      value={String(storageStats?.retention?.attachment_retention_days ?? 30)}
                      onChange={(e) => handleUpdateRetention({ attachment_retention_days: Number(e.target.value) })}
                    >
                      <option value="0">{tr("跟随邮件生命周期", "Follow message lifetime")}</option>
                      <option value="7">{tr("7 天前（保留文字）", "Older than 7 days (keep text)")}</option>
                      <option value="14">{tr("14 天前（保留文字）", "Older than 14 days (keep text)")}</option>
                      <option value="30">{tr("30 天前（默认）", "Older than 30 days (Default)")}</option>
                      <option value="90">{tr("90 天前", "Older than 90 days")}</option>
                    </select>
                  </label>
                </div>
                <div className="a2a-sub-hint">
                  {tr(
                    `孤儿附件与超期暂存文件始终自动回收；未读、待审核（放行拦截）与含草稿的邮件永不自动删除。平时也可直接对${assistantLabel}说「帮我清理一下站内信」。`,
                    `Orphan & expired staged attachments are always recycled automatically. Unread, policy-held, and drafted messages are never auto-deleted. You can also ask ${assistantLabel} directly to clean up your mail.`
                  )}
                </div>
              </div>

              <div className="a2a-cleanup-card">
                <div className="a2a-cleanup-card-head">
                  <strong>{tr("手动清理", "Manual Cleanup")}</strong>
                  <span className="a2a-sub-hint">{tr("联系人与名片始终保留", "Contacts & profile are always kept")}</span>
                </div>
                <div className="a2a-cleanup-actions-list">
                  <div className="a2a-cleanup-action-row">
                    <div className="a2a-cleanup-action-info">
                      <div className="a2a-cleanup-action-title">
                        <span>{tr("清理过期已读邮件", "Clean old read mail")}</span>
                        <select
                          className="a2a-inline-days-select"
                          value={String(cleanupOldDays)}
                          onChange={(e) => setCleanupOldDays(Number(e.target.value))}
                        >
                          <option value="7">{tr("7 天前", "7d+")}</option>
                          <option value="14">{tr("14 天前", "14d+")}</option>
                          <option value="30">{tr("30 天前", "30d+")}</option>
                          <option value="90">{tr("90 天前", "90d+")}</option>
                        </select>
                      </div>
                      <div className="a2a-sub-hint">
                        {tr("删除指定天数前的已读邮件及其本地附件，自动跳过未读与待审核。", "Deletes read messages older than selected days and their local attachments; keeps unread/pending.")}
                      </div>
                    </div>
                    {confirmCleanupKey === "old_read" ? (
                      <div className="a2a-confirm-del">
                        <button
                          type="button"
                          className="btn btn-xs btn-danger"
                          disabled={Boolean(cleanupBusy)}
                          onClick={() => handleRunCleanup("old_read", { older_than_days: cleanupOldDays })}
                        >
                          {cleanupBusy === "old_read" ? tr("清理中…", "Working…") : tr("确认清理", "Confirm")}
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => setConfirmCleanupKey("")}>
                          {tr("取消", "Cancel")}
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={Boolean(cleanupBusy)}
                        onClick={() => setConfirmCleanupKey("old_read")}
                      >
                        {tr("立即清理", "Clean")}
                      </button>
                    )}
                  </div>

                  <div className="a2a-cleanup-action-row">
                    <div className="a2a-cleanup-action-info">
                      <div className="a2a-cleanup-action-title">{tr("仅清理本地附件缓存", "Clear local attachment cache only")}</div>
                      <div className="a2a-sub-hint">
                        {tr(
                          `保留全部邮件文字记录，仅删除本机缓存的附件文件（当前 ${fmtBytes(storageStats?.attachment_bytes || 0)}）。`,
                          `Keeps all message texts intact and removes locally cached attachment files (${fmtBytes(storageStats?.attachment_bytes || 0)}).`
                        )}
                      </div>
                    </div>
                    {confirmCleanupKey === "attachments_only" ? (
                      <div className="a2a-confirm-del">
                        <button
                          type="button"
                          className="btn btn-xs btn-danger"
                          disabled={Boolean(cleanupBusy)}
                          onClick={() => handleRunCleanup("attachments_only")}
                        >
                          {cleanupBusy === "attachments_only" ? tr("清理中…", "Working…") : tr("确认释放", "Confirm")}
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => setConfirmCleanupKey("")}>
                          {tr("取消", "Cancel")}
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={Boolean(cleanupBusy) || !(storageStats?.attachment_files || storageStats?.staged_files)}
                        onClick={() => setConfirmCleanupKey("attachments_only")}
                      >
                        {tr("释放空间", "Free Space")}
                      </button>
                    )}
                  </div>

                  <div className="a2a-cleanup-action-row">
                    <div className="a2a-cleanup-action-info">
                      <div className="a2a-cleanup-action-title">{tr("清空全部已读邮件", "Clear all read mail")}</div>
                      <div className="a2a-sub-hint">
                        {tr("清空所有已读历史邮件与对应附件；未读、待审核与含草稿邮件仍保留。", "Removes all read mail & their attachments; unread, policy-held, and drafted mail are preserved.")}
                      </div>
                    </div>
                    {confirmCleanupKey === "all_read" ? (
                      <div className="a2a-confirm-del">
                        <button
                          type="button"
                          className="btn btn-xs btn-danger"
                          disabled={Boolean(cleanupBusy)}
                          onClick={() => handleRunCleanup("all_read")}
                        >
                          {cleanupBusy === "all_read" ? tr("清理中…", "Working…") : tr("确认清空", "Confirm")}
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => setConfirmCleanupKey("")}>
                          {tr("取消", "Cancel")}
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={Boolean(cleanupBusy) || !(storageStats?.message_count)}
                        onClick={() => setConfirmCleanupKey("all_read")}
                      >
                        {tr("清空已读", "Clear Read")}
                      </button>
                    )}
                  </div>

                  <div className="a2a-cleanup-action-row">
                    <div className="a2a-cleanup-action-info">
                      <div className="a2a-cleanup-action-title">{tr("清空活动记录", "Clear activity log")}</div>
                      <div className="a2a-sub-hint">
                        {tr(`清除「记录」页的收发与处理流水（当前 ${storageStats?.activity_count ?? activityLog.length} 条），不影响信箱邮件。`, `Clears the Activity log (${storageStats?.activity_count ?? activityLog.length} items) without deleting mail.`)}
                      </div>
                    </div>
                    {confirmCleanupKey === "activity_log" ? (
                      <div className="a2a-confirm-del">
                        <button
                          type="button"
                          className="btn btn-xs btn-danger"
                          disabled={Boolean(cleanupBusy)}
                          onClick={() => handleRunCleanup("activity_log")}
                        >
                          {cleanupBusy === "activity_log" ? tr("清空中…", "Working…") : tr("确认清空", "Confirm")}
                        </button>
                        <button type="button" className="btn btn-xs btn-ghost" onClick={() => setConfirmCleanupKey("")}>
                          {tr("取消", "Cancel")}
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className="btn btn-xs btn-ghost"
                        disabled={Boolean(cleanupBusy) || !(storageStats?.activity_count ?? activityLog.length)}
                        onClick={() => setConfirmCleanupKey("activity_log")}
                      >
                        {tr("清空记录", "Clear Log")}
                      </button>
                    )}
                  </div>
                </div>
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
