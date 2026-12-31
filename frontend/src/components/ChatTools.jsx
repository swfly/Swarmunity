import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api";
import { useI18n } from "../i18n";
import { Icon } from "./Icons";
import "./chat-tools.css";

const sideCommand = /^\/side(?:\s|$)/i;
const controls = "button,input,textarea,select,[contenteditable],.md-code-bar,[role=toolbar]";
const element = node => node.nodeType === 1 ? node : node.parentElement;

// Keep code whitespace and block boundaries without cloning media or reading toolbar labels.
function bodyText(root, range) {
  const parts = [];
  const newline = () => {
    if (parts.length && !parts.at(-1).endsWith("\n")) parts.push("\n");
  };
  function read(node) {
    if (range && !range.intersectsNode(node)) return;
    if (node.nodeType === Node.TEXT_NODE) {
      const from = range?.startContainer === node ? range.startOffset : 0;
      const to = range?.endContainer === node ? range.endOffset : node.length;
      if (to > from) parts.push(node.data.slice(from, to));
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE || node.matches(controls + ",[hidden],.katex-html")) return;
    if (node.tagName === "BR") {
      parts.push("\n");
      return;
    }
    if (node.tagName === "TR") {
      newline();
      let first = true;
      for (const cell of node.cells) {
        if (range && !range.intersectsNode(cell)) continue;
        if (!first) parts.push("\t");
        first = false;
        read(cell);
      }
      parts.push("\n");
      return;
    }
    const block = node.matches("p,div,pre,blockquote,li,h1,h2,h3,h4,h5,h6");
    if (block) newline();
    node.childNodes.forEach(read);
    if (block) newline();
  }
  read(root);
  return parts.join("").replace(/\n$/, "");
}

// Slice Unicode code points, never half a surrogate pair.
function clip(text, limit, tail = false) {
  if (text.length <= limit) return text;
  const sample = tail ? text.slice(-2 * limit) : text.slice(0, 2 * limit);
  const chars = Array.from(sample);
  return (tail ? chars.slice(-limit) : chars.slice(0, limit)).join("");
}

// Render only emphasis and code as React text children. No HTML, links or image requests.
function SideReply({ text }) {
  return <div>{text.split("```").map((part, index) => {
    if (index % 2) return <pre key={index}><code>{part.replace(/^[\w+-]*\n/, "")}</code></pre>;
    return <React.Fragment key={index}>{part.split(/(\*\*[^*\n]+\*\*|`[^`\n]+`)/).map((token, i) => {
      if (i % 2 === 0) return token;
      return token.startsWith("`") ? <code key={i}>{token.slice(1, -1)}</code>
        : <strong key={i}>{token.slice(2, -2)}</strong>;
    })}</React.Fragment>;
  })}</div>;
}

function selectedText(scope) {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return null;
  const range = selection.getRangeAt(0);
  const start = element(range.startContainer);
  const end = element(range.endContainer);
  const body = start.closest("[data-chat-body]");
  if (!body || !body.contains(end) || start.closest(controls) || end.closest(controls) ||
      body.closest("[data-chat-scope]")?.dataset.chatScope !== scope) return null;
  const text = bodyText(element(range.commonAncestorContainer), range);
  if (!text.trim()) return null;
  const rect = range.getBoundingClientRect();
  const viewport = window.visualViewport;
  const x = viewport?.offsetLeft || 0, y = viewport?.offsetTop || 0;
  const width = viewport?.width || innerWidth, height = viewport?.height || innerHeight;
  if (rect.bottom < y || rect.top > y + height || !rect.height) return null;
  const left = Math.max(x + 6, Math.min(x + width - 180, rect.left + rect.width / 2 - 87));
  const top = Math.max(y + 4, Math.min(rect.top > y + 58 ? rect.top - 54 : rect.bottom + 10, y + height - 52));
  return { text, left, top };
}

// Only rendered conversation text. No tools, thinking, attachment metadata or hidden history.
function recentText(scope) {
  const root = Array.from(document.querySelectorAll("[data-chat-scope]"))
    .find(el => el.dataset.chatScope === scope);
  if (!root) return [];
  return Array.from(root.querySelectorAll("[data-chat-body]")).slice(-6).map(el => ({
    role: el.dataset.chatBody, text: clip(bodyText(el), 1500, true),
  }));
}

export function useChatTools(scope, title, input, update, value) {
  const { tr } = useI18n();
  const label = sideCommand.test(value.trimStart()) ? tr("旁聊", "Side chat") : "";
  const [selection, select] = useState(null);
  const [open, show] = useState(false);
  const [excerpt, setExcerpt] = useState("");
  const [draft, setDraft] = useState("");
  const [turns, setTurns] = useState([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const request = useRef(null);
  const question = useRef(null);
  const log = useRef(null);
  const panel = useRef(null);
  const scroll = useRef(null);
  const caret = useRef(null);
  const position = useRef(null);
  function remember(e) {
    const field = e.currentTarget;
    if (window.getSelection()?.isCollapsed) {
      position.current = { value: field.value, index: field.selectionStart };
    }
  }

  useLayoutEffect(() => {
    if (caret.current !== null && input.current) {
      input.current.focus({ preventScroll: true });
      input.current.setSelectionRange(caret.current, caret.current);
      position.current = { value: input.current.value, index: caret.current };
      caret.current = null;
    }
  });
  useLayoutEffect(() => {
    if (open && log.current) log.current.scrollTop = scroll.current ?? log.current.scrollHeight;
  }, [open]);
  useLayoutEffect(() => {
    scroll.current = null;
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [turns, busy, error]);

  // Mobile keyboards can shrink the visual viewport without resizing the layout.
  useLayoutEffect(() => {
    const viewport = window.visualViewport;
    if (!open || !viewport) return;
    if (scope === "assistant") panel.current.style.setProperty("--composer-gap", "calc(126px + env(safe-area-inset-bottom))");
    const fit = () => {
      panel.current.style.setProperty("--keyboard", Math.max(0, innerHeight - viewport.height - viewport.offsetTop) + "px");
      panel.current.style.setProperty("--available", viewport.height + "px");
    };
    fit();
    viewport.addEventListener("resize", fit);
    viewport.addEventListener("scroll", fit);
    return () => {
      viewport.removeEventListener("resize", fit);
      viewport.removeEventListener("scroll", fit);
    };
  }, [open, scope]);

  function cancel() {
    request.current?.abort();
    request.current = null;
  }
  useEffect(() => cancel, []);
  useEffect(() => {
    const read = () => select(open ? null : selectedText(scope));
    const hide = () => select(null);
    const escape = e => {
      if (e.key !== "Escape" || e.isComposing || (!selection && !open)) return;
      e.stopPropagation();
      hide();
      show(false);
    };
    document.addEventListener("selectionchange", read);
    document.addEventListener("visibilitychange", hide);
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    window.addEventListener("keydown", escape, true);
    window.visualViewport?.addEventListener("scroll", hide);
    window.visualViewport?.addEventListener("resize", hide);
    return () => {
      document.removeEventListener("selectionchange", read);
      document.removeEventListener("visibilitychange", hide);
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
      window.removeEventListener("keydown", escape, true);
      window.visualViewport?.removeEventListener("scroll", hide);
      window.visualViewport?.removeEventListener("resize", hide);
    };
  }, [scope, open, Boolean(selection)]);

  function quote(text) {
    const field = input.current;
    const index = position.current?.value === field.value ? position.current.index : field.value.length;
    const before = field.value.slice(0, index);
    const after = field.value.slice(index);
    const block = text.replace(/\r\n?/g, "\n").split("\n").map(line => "> " + line).join("\n");
    const prefix = before + (before && !before.endsWith("\n") ? "\n" : "") + block + "\n\n";
    caret.current = prefix.length;
    update(prefix + after);
    show(false);
  }

  async function ask(value) {
    const text = value.trim();
    if (!text || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    setDraft(text);
    const history = turns.slice(-4).flatMap(turn => [
      { role: "user", text: clip(turn.question, 1500) },
      { role: "assistant", text: clip(turn.reply, 1500) },
    ]);
    try {
      const result = await api("/api/chat/side", {
        method: "POST", signal: controller.signal,
        body: JSON.stringify({ question: text, selection: excerpt, recent: recentText(scope), history }),
      });
      if (request.current !== controller) return;
      if (!result.reply) throw new Error(tr("旁聊没有返回内容", "Empty side reply"));
      setTurns(prev => [...prev.slice(-19), { question: text, reply: result.reply }]);
      setDraft("");
    } catch (err) {
      if (request.current === controller) setError(err.message);
    } finally {
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  function route(value, override = false) {
    if (!sideCommand.test(value.trimStart())) return false;
    if (override) return true; // Suggestions must never dispatch slash commands.
    show(true);
    select(null);
    const text = value.trimStart().slice(5).trim();
    if (Array.from(text).length > 4000) {
      setError(tr("请将问题缩短至 4000 字以内。", "Shorten your question to 4000 characters."));
    } else if (text && (request.current || draft)) {
      setError(tr("请先完成当前旁聊，问题已保留在主输入框。", "Finish the current side draft first. Your question remains in the main input."));
    } else {
      update("");
      if (text) ask(text);
    }
    return true;
  }

  function clear() {
    cancel();
    setBusy(false);
    setTurns([]);
    setDraft("");
    setExcerpt("");
    setError("");
    question.current?.focus();
  }

  const tools = createPortal(<>
    {selection && <div className="quote-tools" role="toolbar" style={{ left: selection.left, top: selection.top }}
      onMouseDown={e => e.preventDefault()}>
      <button type="button" onClick={() => {
        quote(selection.text);
        select(null);
        window.getSelection()?.removeAllRanges();
      }}>{tr("引用", "Quote")}</button>
      <button type="button" disabled={busy} onClick={() => {
        setExcerpt(clip(selection.text, 4000));
        select(null);
        show(true);
        window.getSelection()?.removeAllRanges();
      }}>{tr("旁聊", "Side chat")}</button>
    </div>}
    {open && <aside ref={panel} className="side-chat" role="dialog" aria-label={tr("旁聊", "Side chat")}>
      <header>
        <strong>{tr("旁聊", "Side chat")}</strong>
        <button type="button" onClick={clear}>{tr("清空", "Clear")}</button>
        <button type="button" onClick={() => show(false)}>{tr("关闭", "Close")}</button>
      </header>
      <small>{title} · {tr("只读 Codex · 最近 6 条正文、选段（最多 4000 字）和 4 轮旁聊", "Read-only Codex · last 6 messages, selection (up to 4000 chars) and 4 side turns")}</small>
      {excerpt && <blockquote>{excerpt}<button type="button" disabled={busy}
        onClick={() => setExcerpt("")}>{tr("移除选段", "Remove selection")}</button></blockquote>}
      <div className="side-log" ref={log} aria-live="polite" onScroll={e => { scroll.current = e.currentTarget.scrollTop; }}>
        {turns.map((turn, i) => <React.Fragment key={i}>
          <p>{turn.question}</p>
          <SideReply text={turn.reply} />
          <button type="button" onClick={() => quote(turn.reply)}>{tr("引用到主草稿", "Quote in main draft")}</button>
        </React.Fragment>)}
        {busy && <small>{tr("正在回答…", "Answering…")}</small>}
        {error && <div role="alert">{error}</div>}
      </div>
      <footer>
        <textarea ref={question} autoFocus rows={2} value={draft} maxLength={4000} readOnly={busy}
          placeholder={tr("单独提问，不影响主任务", "Ask without interrupting the main task")}
          onChange={e => setDraft(e.target.value)}
          onKeyDown={e => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
              e.preventDefault();
              ask(draft);
            }
          }} />
        <button type="button" disabled={busy || !draft.trim()} onClick={() => ask(draft)}>
          {tr("提问", "Ask")}
        </button>
      </footer>
    </aside>}
  </>, document.body);
  const hint = tr("旁聊 (/side)", "Side chat (/side)");
  const toggle = <button type="button" className="side-toggle" title={hint} aria-label={hint}
    aria-expanded={open} onClick={() => { select(null); show(prev => !prev); }}>
    <Icon name="chat" size={16} />
  </button>;
  return { route, tools, remember, label, toggle, open };
}
