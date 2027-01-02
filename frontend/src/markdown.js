/* Guaranteed O(N) Markdown + KaTeX math renderer (zero catastrophic backtracking / ReDoS). */
import katex from "katex";
import { appUrl } from "./api.js";

const KATEX_OPTS_INLINE = { displayMode: false, throwOnError: false, strict: "ignore", trust: false };
const KATEX_OPTS_DISPLAY = { displayMode: true, throwOnError: false, strict: "ignore", trust: false };

function renderLatex(expr, displayMode = false) {
  const clean = String(expr || "").trim();
  if (!clean) return "";
  try {
    const rendered = katex.renderToString(clean, displayMode ? KATEX_OPTS_DISPLAY : KATEX_OPTS_INLINE);
    return displayMode
      ? `<div class="md-math-block">${rendered}</div>`
      : `<span class="md-math-inline">${rendered}</span>`;
  } catch (_) {
    return displayMode ? `<pre><code>${esc(clean)}</code></pre>` : `<code>${esc(clean)}</code>`;
  }
}

function isEscaped(str, pos) {
  let slashes = 0;
  let k = pos - 1;
  while (k >= 0 && str[k] === "\\") {
    slashes++;
    k--;
  }
  return (slashes & 1) === 1;
}

/* Linear O(N) scanner for inline/single-line LaTeX:
   $$...$$, \[...\], \(...\), and $...$ (with currency false-positive guards). */
function replaceInlineMath(str, pushMath) {
  let out = "";
  let i = 0;
  const n = str.length;

  while (i < n) {
    const ch = str[i];

    // 1) \[ ... \] or \( ... \)
    if (ch === "\\" && i + 1 < n && !isEscaped(str, i)) {
      const next = str[i + 1];
      if (next === "[" || next === "(") {
        const isDisplay = next === "[";
        const closeSeq = isDisplay ? "\\]" : "\\)";
        let j = i + 2;
        let closePos = -1;
        while (j < n - 1) {
          if (str[j] === "\u0000") break;
          if (str[j] === "\\" && str[j + 1] === closeSeq[1] && !isEscaped(str, j)) {
            closePos = j;
            break;
          }
          j++;
        }
        if (closePos !== -1) {
          const expr = str.slice(i + 2, closePos);
          if (expr.trim()) {
            out += pushMath(expr, isDisplay);
            i = closePos + 2;
            continue;
          }
        }
      }
      out += ch;
      i++;
      continue;
    }

    // 2) $$ ... $$ or $ ... $
    if (ch === "$" && !isEscaped(str, i)) {
      if (i + 1 < n && str[i + 1] === "$") {
        // Inline display math $$...$$
        let j = i + 2;
        let closePos = -1;
        while (j < n - 1) {
          if (str[j] === "\u0000") break;
          if (str[j] === "$" && str[j + 1] === "$" && !isEscaped(str, j)) {
            closePos = j;
            break;
          }
          j++;
        }
        if (closePos !== -1) {
          const expr = str.slice(i + 2, closePos);
          if (expr.trim()) {
            out += pushMath(expr, true);
            i = closePos + 2;
            continue;
          }
        }
        out += "$$";
        i += 2;
        continue;
      }

      // Single $...$: opening $ cannot be followed by whitespace
      if (i + 1 < n && !/\s/.test(str[i + 1])) {
        let j = i + 1;
        let closePos = -1;
        while (j < n) {
          const c = str[j];
          if (c === "\n" || c === "\r" || c === "\u0000") break;
          if (c === "$" && !isEscaped(str, j)) {
            // Closing $ cannot be preceded by whitespace or followed by a digit ($5 and $10)
            const prevOk = j > i + 1 && !/\s/.test(str[j - 1]);
            const nextOk = j + 1 >= n || !/[0-9$]/.test(str[j + 1]);
            if (prevOk && nextOk) {
              closePos = j;
              break;
            }
          }
          j++;
        }
        if (closePos !== -1) {
          const expr = str.slice(i + 1, closePos);
          if (expr.trim()) {
            out += pushMath(expr, false);
            i = closePos + 1;
            continue;
          }
        }
      }
    }

    out += ch;
    i++;
  }
  return out;
}

const DISPLAY_MATH_ENVS = new Set([
  "equation",
  "equation*",
  "align",
  "align*",
  "aligned",
  "gather",
  "gather*",
  "multline",
  "multline*",
]);

/* Linear O(N) block extractor for multi-line / standalone display math:
   $$...$$, \[...\], and \begin{equation|align|gather|...}...\end{...} */
function extractDisplayMathBlocks(src, pushBlock) {
  let out = "";
  let i = 0;
  const n = src.length;

  const isLineStart = (pos) => {
    let k = pos - 1;
    while (k >= 0 && (src[k] === " " || src[k] === "\t")) k--;
    return k < 0 || src[k] === "\n";
  };

  while (i < n) {
    // Skip already-extracted fence placeholders
    if (src[i] === "\u0000" && src.startsWith("\u0000FENCE", i)) {
      const end = src.indexOf("\u0000", i + 1);
      if (end !== -1) {
        out += src.slice(i, end + 1);
        i = end + 1;
        continue;
      }
    }

    // 1) Block $$ ... $$ (starting on its own line)
    if (src[i] === "$" && i + 1 < n && src[i + 1] === "$" && !isEscaped(src, i) && isLineStart(i)) {
      let j = i + 2;
      let closePos = -1;
      while (j < n - 1) {
        if (src[j] === "\u0000" && src.startsWith("\u0000FENCE", j)) break;
        if (src[j] === "$" && src[j + 1] === "$" && !isEscaped(src, j)) {
          closePos = j;
          break;
        }
        j++;
      }
      if (closePos !== -1) {
        const expr = src.slice(i + 2, closePos);
        // Only treat as standalone block if multi-line OR rest of closing line is blank
        let lineEnd = closePos + 2;
        while (lineEnd < n && (src[lineEnd] === " " || src[lineEnd] === "\t")) lineEnd++;
        const endsLine = lineEnd >= n || src[lineEnd] === "\n";
        if (expr.trim() && (expr.includes("\n") || endsLine)) {
          out += `\n${pushBlock(renderLatex(expr, true))}\n`;
          i = endsLine && lineEnd < n ? lineEnd + 1 : closePos + 2;
          continue;
        }
      }
    }

    // 2) Block \[ ... \] (starting on its own line)
    if (src[i] === "\\" && i + 1 < n && src[i + 1] === "[" && !isEscaped(src, i) && isLineStart(i)) {
      let j = i + 2;
      let closePos = -1;
      while (j < n - 1) {
        if (src[j] === "\u0000" && src.startsWith("\u0000FENCE", j)) break;
        if (src[j] === "\\" && src[j + 1] === "]" && !isEscaped(src, j)) {
          closePos = j;
          break;
        }
        j++;
      }
      if (closePos !== -1) {
        const expr = src.slice(i + 2, closePos);
        let lineEnd = closePos + 2;
        while (lineEnd < n && (src[lineEnd] === " " || src[lineEnd] === "\t")) lineEnd++;
        const endsLine = lineEnd >= n || src[lineEnd] === "\n";
        if (expr.trim() && (expr.includes("\n") || endsLine)) {
          out += `\n${pushBlock(renderLatex(expr, true))}\n`;
          i = endsLine && lineEnd < n ? lineEnd + 1 : closePos + 2;
          continue;
        }
      }
    }

    // 3) Bare \begin{equation|align|...} ... \end{...} starting on its own line
    if (src[i] === "\\" && src.startsWith("\\begin{", i) && !isEscaped(src, i) && isLineStart(i)) {
      const closeName = src.indexOf("}", i + 7);
      if (closeName !== -1 && closeName - (i + 7) <= 20) {
        const envName = src.slice(i + 7, closeName);
        if (DISPLAY_MATH_ENVS.has(envName)) {
          const endTag = `\\end{${envName}}`;
          const endPos = src.indexOf(endTag, closeName + 1);
          const fencePos = src.indexOf("\u0000FENCE", closeName + 1);
          if (endPos !== -1 && (fencePos === -1 || endPos < fencePos)) {
            const fullExpr = src.slice(i, endPos + endTag.length);
            out += `\n${pushBlock(renderLatex(fullExpr, true))}\n`;
            i = endPos + endTag.length;
            continue;
          }
        }
      }
    }

    out += src[i];
    i++;
  }
  return out;
}

export function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

const POSIX_LOCAL_PATH_RE = /^\/(?:Users|home|Volumes|opt|srv|workspace|workspaces|projects|tmp|var|mnt|data|etc)\//i;
const BLOCKED_LOCAL_PROXY_PORTS = new Set([3721, 3722]);

function isRemoteBrowserOrigin() {
  if (typeof window === "undefined" || !window.location) return false;
  const host = String(window.location.hostname || "").toLowerCase();
  return Boolean(host) && host !== "127.0.0.1" && host !== "localhost" && host !== "::1" && host !== "[::1]";
}

function maybeRewriteLoopbackHttpUrl(url) {
  if (!isRemoteBrowserOrigin() || !/^http:\/\//i.test(url)) return null;
  try {
    const parsed = new URL(url);
    const host = String(parsed.hostname || "").toLowerCase();
    if (host !== "127.0.0.1" && host !== "localhost" && host !== "0.0.0.0") return null;
    const port = Number(parsed.port || 0);
    if (!Number.isInteger(port) || port < 1024 || port > 65535 || BLOCKED_LOCAL_PROXY_PORTS.has(port)) {
      return null;
    }
    const pathname = parsed.pathname && parsed.pathname.startsWith("/") ? parsed.pathname : `/${parsed.pathname || ""}`;
    return appUrl(`/api/local-proxy/${port}${pathname}${parsed.search || ""}${parsed.hash || ""}`);
  } catch (_) {
    return null;
  }
}

function buildLinkHtml(rawUrl, renderedLabel, forceLocal = false, extraClass = "") {
  let url = String(rawUrl || "").trim();
  if (url.startsWith("<") && url.endsWith(">") && url.length >= 2) {
    url = url.slice(1, -1).trim();
  }
  const isLocal = forceLocal || /^file:/i.test(url) || /^[a-zA-Z]:[\\/]/.test(url) || POSIX_LOCAL_PATH_RE.test(url);
  const cls = ["md-local-link", extraClass].filter(Boolean).join(" ");
  if (isLocal) {
    return `<a href="#" class="${cls}" data-local-url="${esc(url)}" title="点击打开（Shift+点击定位目录）：${esc(url)}">${renderedLabel}</a>`;
  }
  const proxiedLoopback = maybeRewriteLoopbackHttpUrl(url);
  if (proxiedLoopback) {
    return `<a href="${esc(proxiedLoopback)}" target="_blank" rel="noopener noreferrer" title="通过 Swarmunity 隧道远程打开本机服务：${esc(url)}">${renderedLabel}</a>`;
  }
  const safeUrl = /^(https?:|mailto:|\/)/i.test(url) ? url : "#";
  return `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer">${renderedLabel}</a>`;
}

function parseCitationAttrs(rawAttrs) {
  const attrs = {};
  let i = 0;
  const n = rawAttrs.length;
  while (i < n) {
    while (i < n && (rawAttrs[i] === " " || rawAttrs[i] === "\t")) i++;
    if (i >= n) break;
    const keyStart = i;
    while (i < n && /[a-zA-Z0-9_-]/.test(rawAttrs[i])) i++;
    const key = rawAttrs.slice(keyStart, i).toLowerCase();
    while (i < n && (rawAttrs[i] === " " || rawAttrs[i] === "\t")) i++;
    if (!key || rawAttrs[i] !== "=") {
      while (i < n && rawAttrs[i] !== " " && rawAttrs[i] !== "\t") i++;
      continue;
    }
    i++; // skip '='
    while (i < n && (rawAttrs[i] === " " || rawAttrs[i] === "\t")) i++;
    let val = "";
    if (i < n && (rawAttrs[i] === '"' || rawAttrs[i] === "'")) {
      const quote = rawAttrs[i++];
      while (i < n && rawAttrs[i] !== quote) {
        if (rawAttrs[i] === "\\" && i + 1 < n && rawAttrs[i + 1] === quote) {
          val += quote;
          i += 2;
        } else {
          val += rawAttrs[i++];
        }
      }
      if (i < n && rawAttrs[i] === quote) i++;
    } else {
      const vStart = i;
      while (i < n && rawAttrs[i] !== " " && rawAttrs[i] !== "\t") i++;
      val = rawAttrs.slice(vStart, i);
    }
    attrs[key] = val;
  }
  return attrs;
}

/* Linear O(N) scanner for Codex file citations:
   :codex-file-citation{path="C:/.../file.docx" purpose="output"}
   ::codex-file-citation{path="..." purpose="source" page_number="4"} */
function replaceCodexFileCitations(str, pushCitation) {
  const MARKER = ":codex-file-citation{";
  let out = "";
  let i = 0;
  const n = str.length;
  while (i < n) {
    const pos = str.indexOf(MARKER, i);
    if (pos === -1) {
      out += str.slice(i);
      break;
    }
    const start = pos > i && str[pos - 1] === ":" ? pos - 1 : pos;
    let j = pos + MARKER.length;
    let quote = "";
    let closeBrace = -1;
    while (j < n) {
      const ch = str[j];
      if (ch === "\n" || ch === "\r") break;
      if (quote) {
        if (ch === "\\" && j + 1 < n && str[j + 1] === quote) {
          j += 2;
          continue;
        }
        if (ch === quote) quote = "";
      } else if (ch === '"' || ch === "'") {
        quote = ch;
      } else if (ch === "}") {
        closeBrace = j;
        break;
      }
      j++;
    }
    if (closeBrace === -1) {
      out += str.slice(i, pos + MARKER.length);
      i = pos + MARKER.length;
      continue;
    }
    const attrs = parseCitationAttrs(str.slice(pos + MARKER.length, closeBrace));
    const rawPath = (attrs.path || "").trim();
    if (!rawPath) {
      out += str.slice(i, closeBrace + 1);
      i = closeBrace + 1;
      continue;
    }
    const lineNum = attrs.line || attrs.start_line || attrs.line_number || "";
    const endLine = attrs.end_line || "";
    const pageNum = attrs.page_number || attrs.page || "";
    let targetUrl = rawPath;
    if (/^\d+$/.test(lineNum) && !/#L?\d+/i.test(targetUrl)) {
      targetUrl = `${targetUrl}#L${lineNum}`;
    }
    const parts = rawPath.replace(/^file:\/+/i, "").split(/[\\/]+/).filter(Boolean);
    const baseName = (attrs.label || "").trim() || parts[parts.length - 1] || rawPath;
    let display = baseName;
    if (/^\d+$/.test(lineNum)) {
      display += /^\d+$/.test(endLine) ? `:${lineNum}-${endLine}` : `:${lineNum}`;
    } else if (pageNum) {
      display += ` (p.${pageNum})`;
    }
    out += str.slice(i, start) + pushCitation(targetUrl, display, attrs.purpose || "");
    i = closeBrace + 1;
  }
  return out;
}

function replaceMarkdownLinks(str, pushLink, pushImage = null) {
  let out = "";
  let i = 0;
  const n = str.length;
  const skipOptionalTitleToParen = (startPos) => {
    let p = startPos;
    while (p < n && (str[p] === " " || str[p] === "\t")) p++;
    if (p < n && str[p] === ")") return p;
    if (p < n && (str[p] === '"' || str[p] === "'")) {
      const q = str[p++];
      while (p < n && str[p] !== q) {
        if (str[p] === "\n" || str[p] === "\r") return -1;
        if (str[p] === "\\" && p + 1 < n && str[p + 1] === q) p += 2;
        else p++;
      }
      if (p >= n || str[p] !== q) return -1;
      p++;
      while (p < n && (str[p] === " " || str[p] === "\t")) p++;
      if (p < n && str[p] === ")") return p;
    }
    return -1;
  };
  while (i < n) {
    const openB = str.indexOf("[", i);
    if (openB === -1) {
      out += str.slice(i);
      break;
    }
    const isImage = Boolean(pushImage && openB > i && str[openB - 1] === "!");
    const closeB = str.indexOf("]", openB + 1);
    if (closeB === -1 || str[closeB + 1] !== "(") {
      out += str.slice(i, openB + 1);
      i = openB + 1;
      continue;
    }
    let j = closeB + 2;
    while (j < n && (str[j] === " " || str[j] === "\t")) j++;
    let url = "";
    let endParen = -1;
    let valid = false;
    if (j < n && str[j] === "<") {
      // CommonMark angle-bracketed destination: [label](<path with spaces or parens>)
      let k = j + 1;
      let closeAngle = -1;
      while (k < n) {
        const ch = str[k];
        if (ch === "\n" || ch === "\r" || ch === "<") break;
        if (ch === ">") {
          closeAngle = k;
          break;
        }
        k++;
      }
      if (closeAngle !== -1) {
        const candEnd = skipOptionalTitleToParen(closeAngle + 1);
        if (candEnd !== -1) {
          url = str.slice(j + 1, closeAngle).trim();
          endParen = candEnd;
          valid = true;
        }
      }
    } else {
      const urlStart = j;
      let depth = 0;
      while (j < n) {
        const ch = str[j];
        if (ch === " " || ch === "\t") {
          const candEnd = skipOptionalTitleToParen(j);
          if (candEnd !== -1 && depth === 0) {
            url = str.slice(urlStart, j);
            endParen = candEnd;
            valid = true;
          }
          break;
        }
        if (ch === "\n" || ch === "\r") break;
        if (ch === "(") depth++;
        else if (ch === ")") {
          if (depth === 0) {
            url = str.slice(urlStart, j);
            endParen = j;
            valid = true;
            break;
          }
          depth--;
        }
        j++;
      }
    }
    const label = str.slice(openB + 1, closeB);
    if (isImage && valid && url && !label.includes("\n")) {
      const imgTok = pushImage(url, label);
      if (imgTok) {
        out += str.slice(i, openB - 1) + imgTok;
        i = endParen + 1;
        continue;
      }
    }
    if (valid && label && url && !label.includes("\n")) {
      out += str.slice(i, openB) + pushLink(url, label);
      i = endParen + 1;
    } else {
      out += str.slice(i, openB + 1);
      i = openB + 1;
    }
  }
  return out;
}

function sanitizeControlChars(str) {
  return String(str ?? "")
    .replace(/\r\n?/g, "\n")
    .replace(/[\u2028\u2029]/g, "\n")
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "");
}

export function renderInlineMd(raw, opts = null) {
  const codeTokens = [];
  let s = sanitizeControlChars(raw).replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code>${esc(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  const mathTokens = [];
  const pushMath = (expr, displayMode) => {
    const idx = mathTokens.length;
    mathTokens.push(renderLatex(expr, displayMode));
    return `\u0000MATH${idx}\u0000`;
  };
  s = replaceInlineMath(s, pushMath);

  const linkTokens = [];
  const pushLink = (url, labelRaw) => {
    const idx = linkTokens.length;
    const labelHtml = esc(labelRaw)
      .replace(/\u0000MATH(\d+)\u0000/g, (_, mi) => mathTokens[Number(mi)] || "")
      .replace(/\u0000CODE(\d+)\u0000/g, (_, ci) => codeTokens[Number(ci)] || "");
    linkTokens.push(buildLinkHtml(url, labelHtml));
    return `\u0000LINK${idx}\u0000`;
  };
  const pushImage =
    opts && typeof opts.resolveImage === "function"
      ? (url, altRaw) => {
          const resolved = opts.resolveImage(url, altRaw);
          if (!resolved || !resolved.src) return null;
          const idx = linkTokens.length;
          const altText = String(altRaw || resolved.name || "").trim();
          const previewAttr = resolved.previewPath
            ? ` data-preview-path="${esc(resolved.previewPath)}"`
            : "";
          const capHtml = altText ? `<figcaption class="md-inline-img-cap">${esc(altText)}</figcaption>` : "";
          linkTokens.push(
            `<figure class="md-inline-img-wrap"><img class="md-inline-img" src="${esc(resolved.src)}" alt="${esc(altText)}" loading="lazy"${previewAttr} />${capHtml}</figure>`
          );
          return `\u0000LINK${idx}\u0000`;
        }
      : null;
  const pushCitation = (url, labelRaw, purpose) => {
    const idx = linkTokens.length;
    const iconSvg =
      purpose === "output"
        ? '<svg class="ui-icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18.2 11.4 L10.8 18.8 A4.2 4.2 0 0 1 4.9 12.9 L13.4 4.4 A2.8 2.8 0 0 1 17.4 8.4 L9.2 16.6 A1.4 1.4 0 0 1 7.2 14.6 L14.5 7.3"/></svg>'
        : '<svg class="ui-icon" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.8 H14 L18.5 8.3 V19.2 A1.2 1.2 0 0 1 17.3 20.4 H6.7 A1.2 1.2 0 0 1 5.5 19.2 V5 A1.2 1.2 0 0 1 6.7 3.8 Z" fill="currentColor" fill-opacity="0.08"/><polyline points="13.8,3.8 13.8,8.5 18.5,8.5"/></svg>';
    linkTokens.push(buildLinkHtml(url, `${iconSvg} ${esc(labelRaw)}`, true, "md-citation-link"));
    return `\u0000LINK${idx}\u0000`;
  };

  s = replaceCodexFileCitations(s, pushCitation);
  s = replaceMarkdownLinks(s, pushLink, pushImage);
  s = s.replace(/<((?:https?:|file:|mailto:)[^>\s]+)>/gi, (_, url) => pushLink(url, url));
  s = esc(s);

  s = s.replace(/(https?:\/\/[^\s<>"'`\u3000-\u303F\uFF00-\uFFEF]+)/g, (match) => {
    let url = match;
    let tail = "";
    while (/[.,;:!?)\]]$/.test(url)) {
      const ch = url.slice(-1);
      if (ch === ")" && (url.match(/\(/g) || []).length >= (url.match(/\)/g) || []).length) break;
      tail = ch + tail;
      url = url.slice(0, -1);
    }
    const rawUrl = url.replaceAll("&amp;", "&");
    const idx = linkTokens.length;
    linkTokens.push(buildLinkHtml(rawUrl, url));
    return `\u0000LINK${idx}\u0000${tail}`;
  });

  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/__([^_\n]+)__/g, "<strong>$1</strong>");
  s = s.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  s = s.replace(/\u0000LINK(\d+)\u0000/g, (_, i) => linkTokens[Number(i)] || "");
  s = s.replace(/\u0000MATH(\d+)\u0000/g, (_, i) => mathTokens[Number(i)] || "");
  s = s.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeTokens[Number(i)] || "");
  return s;
}

function extractCodeFences(src, pushBlock) {
  const lines = src.split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const openMatch = lines[i].match(/^([ ]{0,3})(`{3,})([a-zA-Z0-9_+-]*)[ \t]*$/);
    if (!openMatch) {
      out.push(lines[i]);
      i++;
      continue;
    }
    const openIndent = openMatch[1].length;
    const fenceLen = openMatch[2].length;
    const lang = openMatch[3] || "";
    const codeLines = [];
    let j = i + 1;
    let closed = false;
    while (j < lines.length) {
      const closeMatch = lines[j].match(/^([ ]{0,3})(`{3,})[ \t]*$/);
      if (closeMatch && closeMatch[1].length <= openIndent && closeMatch[2].length >= fenceLen) {
        closed = true;
        break;
      }
      codeLines.push(lines[j]);
      j++;
    }
    if (closed) {
      const tok = pushBlock(
        `<div class="md-code-wrap"><div class="md-code-bar"><span>${esc(lang || "code")}</span><button type="button" class="btn btn-sm btn-ghost" data-copy-code="1">复制</button></div><pre><code>${esc(codeLines.join("\n"))}</code></pre></div>`
      );
      out.push("", tok, "");
      i = j + 1;
    } else {
      // Unclosed fence: render remaining lines as code cleanly rather than hanging
      const tok = pushBlock(
        `<div class="md-code-wrap"><div class="md-code-bar"><span>${esc(lang || "code")}</span><button type="button" class="btn btn-sm btn-ghost" data-copy-code="1">复制</button></div><pre><code>${esc(codeLines.join("\n"))}</code></pre></div>`
      );
      out.push("", tok, "");
      i = lines.length;
    }
  }
  return out.join("\n");
}

export function renderMarkdown(mdText, opts = null) {
  const src = sanitizeControlChars(mdText).trim();
  if (!src) return "";
  const inline = opts ? (s) => renderInlineMd(s, opts) : renderInlineMd;

  const blocks = [];
  const pushBlock = (htmlStr) => {
    const idx = blocks.length;
    blocks.push(htmlStr);
    return `\u0000FENCE${idx}\u0000`;
  };
  let textWithPlaceholders = extractCodeFences(src, pushBlock);
  textWithPlaceholders = extractDisplayMathBlocks(textWithPlaceholders, pushBlock);

  const lines = textWithPlaceholders.split("\n");
  const html = [];
  let i = 0;

  const getIndent = (s) => {
    let n = 0;
    for (let k = 0; k < s.length; k++) {
      if (s[k] === " ") n += 1;
      else if (s[k] === "\t") n += 2;
      else break;
    }
    return n;
  };

  while (i < lines.length) {
    const prevI = i;
    const line = lines[i];
    const trimmed = line.trim();
    const fenceMatch = trimmed ? trimmed.match(/^\u0000FENCE(\d+)\u0000$/) : null;
    const hMatch = trimmed ? trimmed.match(/^(#{1,4})\s+([\s\S]+)$/) : null;
    const olStartMatch = trimmed ? trimmed.match(/^(\d+)\.\s+/) : null;

    if (!trimmed) {
      i++;
    } else if (fenceMatch) {
      html.push(blocks[Number(fenceMatch[1])]);
      i++;
    } else if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      html.push("<hr />");
      i++;
    } else if (hMatch) {
      const level = hMatch[1].length;
      html.push(`<h${level}>${inline(hMatch[2].trim())}</h${level}>`);
      i++;
    } else if (trimmed.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i++;
      }
      html.push(`<blockquote>${qLines.map(inline).join("<br />")}</blockquote>`);
    } else if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(lines[i + 1])
    ) {
      const parseCells = (row) => {
        const trimmedRow = row.trim().replace(/^\|/, "").replace(/\|$/, "");
        const cells = [];
        let cur = "";
        const n = trimmedRow.length;
        for (let k = 0; k < n; k++) {
          const ch = trimmedRow[k];
          if (ch === "\\" && k + 1 < n) {
            if (trimmedRow[k + 1] === "|") {
              cur += "|";
            } else {
              cur += ch + trimmedRow[k + 1];
            }
            k++;
            continue;
          }
          // Backtick code span: only protect pipes if a matching closing backtick exists on this row
          if (ch === "`") {
            let ticks = 1;
            while (k + ticks < n && trimmedRow[k + ticks] === "`") ticks++;
            const delim = "`".repeat(ticks);
            const closeIdx = trimmedRow.indexOf(delim, k + ticks);
            if (closeIdx !== -1) {
              cur += trimmedRow.slice(k, closeIdx + ticks);
              k = closeIdx + ticks - 1;
              continue;
            }
            cur += delim;
            k += ticks - 1;
            continue;
          }
          // Inline math ($...$ or $$...$$): only protect pipes for genuine in-cell LaTeX,
          // NEVER for currency tokens like `<$20`, `$3,959.37`, `+$616.62`
          if (ch === "$") {
            const isDouble = k + 1 < n && trimmedRow[k + 1] === "$";
            if (isDouble) {
              let j = k + 2;
              let closePos = -1;
              while (j < n - 1) {
                if (trimmedRow[j] === "\\" && j + 1 < n) {
                  j += 2;
                  continue;
                }
                if (trimmedRow[j] === "|" && j > 0 && trimmedRow[j - 1] === " " && j + 1 < n && trimmedRow[j + 1] === " ") {
                  break;
                }
                if (trimmedRow[j] === "$" && trimmedRow[j + 1] === "$") {
                  closePos = j;
                  break;
                }
                j++;
              }
              if (closePos > k + 2) {
                cur += trimmedRow.slice(k, closePos + 2);
                k = closePos + 1;
                continue;
              }
            } else if (k + 1 < n && !/\s/.test(trimmedRow[k + 1])) {
              const afterDollar = trimmedRow.slice(k + 1);
              const looksLikeCurrency = /^\d[\d,]*(?:\.\d+)?(?:[%kKmMbB])?(?=\s*(?:\||$))/.test(afterDollar);
              if (looksLikeCurrency) {
                cur += ch;
                continue;
              }
              let j = k + 1;
              let closePos = -1;
              while (j < n) {
                const c = trimmedRow[j];
                if (c === "\\" && j + 1 < n) {
                  j += 2;
                  continue;
                }
                // Stop immediately at an unescaped spaced table column separator ` | `
                if (c === "|" && j > 0 && trimmedRow[j - 1] === " " && j + 1 < n && trimmedRow[j + 1] === " ") {
                  break;
                }
                if (c === "$") {
                  const prevOk = j > k + 1 && !/\s/.test(trimmedRow[j - 1]);
                  const nextOk = j + 1 >= n || !/[0-9$]/.test(trimmedRow[j + 1]);
                  if (prevOk && nextOk) {
                    closePos = j;
                    break;
                  }
                  break;
                }
                j++;
              }
              if (closePos !== -1) {
                cur += trimmedRow.slice(k, closePos + 1);
                k = closePos;
                continue;
              }
            }
            cur += ch;
            continue;
          }
          if (ch === "|") {
            cells.push(cur.trim());
            cur = "";
            continue;
          }
          cur += ch;
        }
        cells.push(cur.trim());
        return cells;
      };
      const headers = parseCells(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && !lines[i].trim().startsWith("\u0000FENCE")) {
        bodyRows.push(parseCells(lines[i]));
        i++;
      }
      html.push(
        `<div class="md-table-wrap"><table><thead><tr>${headers.map((h) => `<th>${inline(h)}</th>`).join("")}</tr></thead><tbody>${bodyRows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
      );
    } else if (/^[-*+]\s+/.test(trimmed)) {
      const baseIndent = getIndent(line);
      const items = [];
      while (i < lines.length) {
        const curRaw = lines[i];
        const curTrim = curRaw.trim();
        const curIndent = getIndent(curRaw);
        if (!curTrim) {
          // Allow single blank line between list items if next line continues same list
          if (i + 1 < lines.length && /^[-*+]\s+/.test(lines[i + 1].trim()) && getIndent(lines[i + 1]) <= baseIndent) {
            i++;
            continue;
          }
          break;
        }
        if (/^[-*+]\s+/.test(curTrim) && curIndent <= baseIndent) {
          let body = inline(curTrim.replace(/^[-*+]\s+/, ""));
          i++;
          // Collect nested indented sub-bullets under this item
          const subBullets = [];
          while (i < lines.length) {
            const subRaw = lines[i];
            const subTrim = subRaw.trim();
            const subIndent = getIndent(subRaw);
            if (subTrim && subIndent > baseIndent && /^[-*+]\s+/.test(subTrim)) {
              subBullets.push(`<li>${inline(subTrim.replace(/^[-*+]\s+/, ""))}</li>`);
              i++;
            } else {
              break;
            }
          }
          if (subBullets.length) body += `<ul>${subBullets.join("")}</ul>`;
          items.push(`<li>${body}</li>`);
        } else {
          break;
        }
      }
      if (items.length) {
        html.push(`<ul>${items.join("")}</ul>`);
      }
    } else if (olStartMatch) {
      const baseIndent = getIndent(line);
      const startNum = parseInt(olStartMatch[1], 10);
      const items = [];
      let expectedNum = startNum;
      while (i < lines.length) {
        const curRaw = lines[i];
        const curTrim = curRaw.trim();
        const curIndent = getIndent(curRaw);
        if (!curTrim) {
          if (i + 1 < lines.length && /^\d+\.\s+/.test(lines[i + 1].trim()) && getIndent(lines[i + 1]) <= baseIndent) {
            i++;
            continue;
          }
          break;
        }
        const m = curTrim.match(/^(\d+)\.\s+([\s\S]*)$/);
        if (m && curIndent <= baseIndent) {
          const num = parseInt(m[1], 10);
          const valAttr = num !== expectedNum ? ` value="${num}"` : "";
          expectedNum = num + 1;
          let body = inline(m[2]);
          i++;
          // Collect nested sub-bullets (indented OR immediate unindented sub-bullets before next numbered item)
          const subBullets = [];
          while (i < lines.length) {
            const subRaw = lines[i];
            const subTrim = subRaw.trim();
            if (!subTrim) {
              if (
                i + 1 < lines.length &&
                (/^[-*+]\s+/.test(lines[i + 1].trim()) ||
                  (/^\d+\.\s+/.test(lines[i + 1].trim()) && getIndent(lines[i + 1]) <= baseIndent))
              ) {
                i++;
                continue;
              }
              break;
            }
            if (/^[-*+]\s+/.test(subTrim)) {
              subBullets.push(`<li>${inline(subTrim.replace(/^[-*+]\s+/, ""))}</li>`);
              i++;
            } else {
              break;
            }
          }
          if (subBullets.length) body += `<ul>${subBullets.join("")}</ul>`;
          items.push(`<li${valAttr}>${body}</li>`);
        } else {
          break;
        }
      }
      if (items.length) {
        const startAttr = startNum !== 1 ? ` start="${startNum}"` : "";
        html.push(`<ol${startAttr}>${items.join("")}</ol>`);
      }
    } else {
      const paraLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^\u0000FENCE\d+\u0000$/.test(lines[i].trim()) &&
        !/^(#{1,4}\s+\S|[-*+]\s+|\d+\.\s+|>\s?|(-{3,}|\*{3,}|_{3,})$)/.test(lines[i].trim())
      ) {
        paraLines.push(inline(lines[i]));
        i++;
      }
      if (paraLines.length === 0 && i < lines.length) {
        paraLines.push(inline(lines[i]));
        i++;
      }
      html.push(`<p>${paraLines.join("<br />")}</p>`);
    }

    if (i <= prevI) {
      html.push(`<p>${inline(lines[prevI])}</p>`);
      i = prevI + 1;
    }
  }

  return html.join("\n");
}
