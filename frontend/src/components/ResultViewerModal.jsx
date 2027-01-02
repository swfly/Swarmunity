import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Icon } from "./Icons";
import { api, appUrl } from "../api";
import { useBackdropClose } from "../hooks/useBackdropClose";
import { tr as trStatic, useI18n } from "../i18n";
import { renderMarkdown } from "../markdown";

const TM_MODES = [
  { id: "aces", zh: "ACES", en: "ACES" },
  { id: "reinhard", zh: "Reinhard", en: "Reinhard" },
  { id: "linear", zh: "Linear", en: "Linear" },
  { id: "falsecolor", zh: "热力图", en: "False Color" },
  { id: "nan", zh: "NaN/Inf", en: "NaN/Inf" },
];

const DIFF_MODES = [
  { id: "abs", zh: "|A-B|", en: "|A-B|" },
  { id: "rel", zh: "相对误差", en: "Relative" },
  { id: "signed", zh: "正负差", en: "Signed" },
];

const DIFF_GAINS = [1, 4, 16, 64];

function fmtBytes(n) {
  const b = Number(n || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  return `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

function fmtNum(v) {
  if (v === undefined || v === null || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  if (Math.abs(n) >= 100) return n.toFixed(1);
  if (Math.abs(n) >= 1) return n.toFixed(2);
  return n.toFixed(4);
}

export function mediaRenderUrl(path, { ev = 0, tm = "aces", maxDim = 1440, fmt = "webp", quality = 82, v = "", m = "" } = {}) {
  const qs = new URLSearchParams({
    path: String(path || ""),
    ev: String(ev),
    tm: String(tm),
    max_dim: String(maxDim),
    fmt: String(fmt),
    quality: String(quality),
  });
  if (v) qs.set("v", String(v));
  if (m) qs.set("m", String(m));
  return appUrl(`/api/media/render?${qs.toString()}`);
}

export function mediaDiffUrl(pathA, pathB, { ev = 0, gain = 4, mode = "abs", maxDim = 1440, fmt = "webp", v = "" } = {}) {
  const qs = new URLSearchParams({
    path_a: String(pathA || ""),
    path_b: String(pathB || ""),
    ev: String(ev),
    gain: String(gain),
    mode: String(mode),
    max_dim: String(maxDim),
    fmt: String(fmt),
  });
  if (v) qs.set("v", String(v));
  return appUrl(`/api/media/diff?${qs.toString()}`);
}

export function mediaRawUrl(path, opts = {}) {
  const qs = new URLSearchParams({ path: String(path || "") });
  if (opts && opts.preview) {
    qs.set("preview", "1");
    if (opts.maxHeight) qs.set("max_height", String(opts.maxHeight));
  }
  if (opts && opts.v) qs.set("v", String(opts.v));
  return appUrl(`/api/media/raw?${qs.toString()}`);
}

function mediaVerOf(meta) {
  if (!meta?.mtime) return "";
  return `${Math.round(Number(meta.mtime) * 1000)}_${Number(meta.size || 0)}`;
}

function normPathKey(rawPath) {
  const s = String(rawPath || "").trim().replaceAll("\\", "/");
  if (/^ssh:\/\//i.test(s)) {
    return "ssh://" + s.slice(6).replace(/\/{2,}/g, "/").toLowerCase();
  }
  if (/^a2a:\/\//i.test(s)) {
    return "a2a://" + s.slice(6).replace(/\/{2,}/g, "/").toLowerCase();
  }
  return s.replace(/\/{2,}/g, "/").toLowerCase();
}

export function mediaDownloadUrl(path, v = "") {
  const qs = new URLSearchParams({ path: String(path || ""), download: "1" });
  if (v) qs.set("v", String(v));
  return appUrl(`/api/media/raw?${qs.toString()}`);
}

function teardownVideoElement(el) {
  if (!el) return;
  try {
    if (document.fullscreenElement === el || document.fullscreenElement?.contains?.(el)) {
      document.exitFullscreen?.().catch?.(() => {});
    }
    if (document.webkitFullscreenElement) {
      document.webkitExitFullscreen?.();
    }
    if (el.webkitDisplayingFullscreen) {
      el.webkitExitFullscreen?.();
    }
  } catch (_) {}
  try {
    el.pause();
    el.removeAttribute("src");
    el.srcObject = null;
    // Forces Chromium/WebKit mobile browsers to abort in-flight Range fetches
    // and release hardware decoder + native SurfaceView immediately.
    el.load();
  } catch (_) {}
}

function SafeVideoPlayer({ src, videoRef, onReady }) {
  useEffect(() => {
    const el = videoRef.current;
    return () => {
      teardownVideoElement(el);
    };
  }, [src, videoRef]);

  return (
    <div className="rv-video-stage">
      <video
        ref={videoRef}
        src={src}
        controls
        playsInline
        webkit-playsinline="true"
        x5-playsinline="true"
        preload="metadata"
        disablePictureInPicture
        className="rv-video"
        onCanPlay={onReady}
        onLoadedData={onReady}
        onError={onReady}
      />
    </div>
  );
}

export function ResultViewerModal({
  viewer,
  remoteMode,
  onClose,
  onCopyText,
  onLocalSystemOpen,
}) {
  const { tr } = useI18n();
  const [curPath, setCurPath] = useState("");
  const [info, setInfo] = useState(null);
  const [loading, setLoading] = useState(false);
  const [errMsg, setErrMsg] = useState("");

  // Tev / HDR controls
  const [evInput, setEvInput] = useState(0);
  const [evApplied, setEvApplied] = useState(0);
  const [tm, setTm] = useState("aces");
  const [pixelMode, setPixelMode] = useState(false);
  const [showLdrControls, setShowLdrControls] = useState(false);
  const [videoPreviewMode, setVideoPreviewMode] = useState(false);
  const [videoBuffering, setVideoBuffering] = useState(false);

  // Zoom & pan
  const [zoom, setZoom] = useState(1);
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const dragRef = useRef(null);
  const pinchRef = useRef(null);
  const lastTapRef = useRef(0);

  // A/B Compare state
  const [compareMode, setCompareMode] = useState(false);
  const [compareSub, setCompareSub] = useState("swipe"); // swipe | blink | diff
  const [pathA, setPathA] = useState("");
  const [pathB, setPathB] = useState("");
  const [splitPct, setSplitPct] = useState(50);
  const [blinkShowB, setBlinkShowB] = useState(false);
  const [diffMode, setDiffMode] = useState("abs");
  const [diffGain, setDiffGain] = useState(4);
  const [diffStats, setDiffStats] = useState(null);
  const swipeBoxRef = useRef(null);
  const swipingRef = useRef(false);

  // Gallery multi-pick for A/B compare
  const [galleryPickMode, setGalleryPickMode] = useState(false);
  const [galleryPicked, setGalleryPicked] = useState([]);

  // Text & Markdown reader preview
  const [textContent, setTextContent] = useState("");
  const [mdRawMode, setMdRawMode] = useState(false);
  const [mdReaderTheme, setMdReaderTheme] = useState(() => {
    try {
      const saved = window.localStorage?.getItem("zl_md_reader_theme");
      if (saved === "dark" || saved === "light") return saved;
    } catch (_) {}
    return "light";
  });
  const [navHistory, setNavHistory] = useState([]);
  const videoRef = useRef(null);
  const loadSeqRef = useRef(0);
  const stageElRef = useRef(null);
  const mdScrollRef = useRef(null);

  const handleClose = useCallback(() => {
    const hadVideo = Boolean(videoRef.current);
    if (videoRef.current) {
      teardownVideoElement(videoRef.current);
    }
    setInfo(null);
    setCurPath("");
    onClose?.();
    if (hadVideo) {
      // Snap mobile visual viewport & release any focused native video control
      requestAnimationFrame(() => {
        try {
          if (document.activeElement && document.activeElement !== document.body) {
            document.activeElement.blur?.();
          }
          if (window.scrollY !== 0 || window.scrollX !== 0) {
            window.scrollTo(0, 0);
          }
        } catch (_) {}
      });
    }
  }, [onClose]);

  const rvBackdrop = useBackdropClose(handleClose);

  // Sync when modal opens or target changes
  useEffect(() => {
    if (!viewer?.open) {
      if (videoRef.current) teardownVideoElement(videoRef.current);
      setInfo(null);
      return;
    }
    const p = viewer.path || "";
    setCurPath(p);
    setEvInput(0);
    setEvApplied(0);
    setTm("aces");
    setPixelMode(false);
    setShowLdrControls(false);
    setZoom(1);
    setPan({ x: 0, y: 0 });
    setGalleryPickMode(false);
    setGalleryPicked([]);
    setMdRawMode(false);
    setNavHistory([]);
    if (viewer.comparePath && viewer.comparePath !== p) {
      setCompareMode(true);
      setCompareSub("swipe");
      setPathA(p);
      setPathB(viewer.comparePath);
      setSplitPct(50);
    } else {
      setCompareMode(false);
      setPathA(p);
      setPathB("");
    }
  }, [viewer?.open, viewer?.path, viewer?.comparePath]);

  // Debounce EV slider so dragging feels instant without flooding tunnel
  useEffect(() => {
    const t = setTimeout(() => setEvApplied(evInput), 110);
    return () => clearTimeout(t);
  }, [evInput]);

  // Inspect current path whenever curPath changes (race-guarded by loadSeqRef)
  const loadPath = useCallback(async (targetPath) => {
    if (!targetPath) return;
    const seq = ++loadSeqRef.current;
    setLoading(true);
    setErrMsg("");
    setTextContent("");
    setMdRawMode(false);
    if (mdScrollRef.current) mdScrollRef.current.scrollTop = 0;
    try {
      const data = await api(`/api/media/inspect?path=${encodeURIComponent(targetPath)}`, { cache: "no-store" });
      if (seq !== loadSeqRef.current) return;
      setInfo(data);
      if (data.kind === "video") {
        const shouldPreferPreview = Boolean(
          remoteMode &&
            data.video_preview_available &&
            (Number(data.size || 0) > 4 * 1024 * 1024 || data.moov_at_head === false)
        );
        setVideoPreviewMode(shouldPreferPreview);
        setVideoBuffering(shouldPreferPreview);
      } else {
        setVideoPreviewMode(false);
        setVideoBuffering(false);
      }
      if (data.kind === "text") {
        const dataVer = mediaVerOf(data);
        const res = await fetch(mediaRawUrl(data.path, { v: dataVer }), { cache: "no-store" });
        if (seq !== loadSeqRef.current) return;
        if (res.ok) {
          const txt = await res.text();
          if (seq !== loadSeqRef.current) return;
          setTextContent(txt.slice(0, 180000));
        }
      }
    } catch (err) {
      if (seq !== loadSeqRef.current) return;
      setErrMsg(err.message || trStatic("无法读取该路径", "Unable to read this path"));
      setInfo(null);
    } finally {
      if (seq === loadSeqRef.current) setLoading(false);
    }
  }, [remoteMode]);

  useEffect(() => {
    if (viewer?.open && curPath) {
      loadPath(curPath);
    }
  }, [viewer?.open, curPath, loadPath]);

  // Fetch A/B diff stats when entering diff sub-mode
  useEffect(() => {
    if (!viewer?.open || !compareMode || compareSub !== "diff" || !pathA || !pathB) return;
    let alive = true;
    setDiffStats(null);
    api(
      `/api/media/diff-stats?path_a=${encodeURIComponent(pathA)}&path_b=${encodeURIComponent(pathB)}&ev=${encodeURIComponent(evApplied)}`
    )
      .then((res) => {
        if (alive) setDiffStats(res);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [viewer?.open, compareMode, compareSub, pathA, pathB, evApplied]);

  // Keyboard shortcuts (Esc to close, ArrowLeft/Right for siblings, Space for Blink)
  useEffect(() => {
    if (!viewer?.open) return;
    const onKey = (e) => {
      if (e.key === "Escape") {
        handleClose();
      } else if (compareMode && compareSub === "blink" && e.code === "Space") {
        e.preventDefault();
        setBlinkShowB((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [viewer?.open, compareMode, compareSub, handleClose]);

  const imageSiblings = useMemo(() => {
    const raw = info?.siblings || [];
    const extras = (viewer?.extraPaths || []).map((ep) => ({
      path: ep,
      name: ep.split(/[\\/]/).pop() || ep,
      kind: /\.(exr|hdr|pfm)$/i.test(ep) ? "hdr" : "image",
    }));
    const indexByKey = new Map();
    const merged = [];
    for (const item of [...extras, ...raw]) {
      if (item.kind !== "hdr" && item.kind !== "image") continue;
      const k = normPathKey(item.path);
      if (!k) continue;
      if (indexByKey.has(k)) {
        // Enrich extraPaths stub with canonical metadata (mtime/size) from backend siblings
        const existingIdx = indexByKey.get(k);
        if (!merged[existingIdx].mtime && item.mtime) {
          merged[existingIdx] = { ...merged[existingIdx], mtime: item.mtime, size: item.size };
        }
        continue;
      }
      indexByKey.set(k, merged.length);
      merged.push(item);
    }
    return merged;
  }, [info?.siblings, viewer?.extraPaths]);

  // Non-passive native wheel listener so zoom prevents page scroll cleanly on macOS/Chrome
  useEffect(() => {
    const el = stageElRef.current;
    if (!el || !viewer?.open) return;
    const curIsImageLike = info?.kind === "hdr" || info?.kind === "image";
    const onNativeWheel = (e) => {
      if (!curIsImageLike && !compareMode) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      setZoom((z) => {
        const next = Math.max(1, Math.min(12, +(z * factor).toFixed(2)));
        if (next <= 1.01) {
          queueMicrotask(() => setPan({ x: 0, y: 0 }));
        }
        return next;
      });
    };
    el.addEventListener("wheel", onNativeWheel, { passive: false });
    return () => el.removeEventListener("wheel", onNativeWheel);
  }, [viewer?.open, info?.kind, compareMode, compareSub]);

  const kind = info?.kind || "";
  const isImageLike = kind === "hdr" || kind === "image";
  const isHdr = kind === "hdr" || /\.(exr|hdr|pfm)$/i.test(pathA || curPath);
  const isMarkdown = kind === "text" && /\.(md|markdown|mdx)$/i.test(info?.name || info?.path || curPath);
  const isMdReaderView = isMarkdown && !mdRawMode;

  const renderedMdHtml = useMemo(() => {
    if (!viewer?.open || !isMdReaderView || !textContent) return "";
    return renderMarkdown(textContent);
  }, [viewer?.open, isMdReaderView, textContent]);

  const toggleMdReaderTheme = useCallback(() => {
    setMdReaderTheme((prev) => {
      const next = prev === "light" ? "dark" : "light";
      try {
        window.localStorage?.setItem("zl_md_reader_theme", next);
      } catch (_) {}
      return next;
    });
  }, []);

  const handleMdArticleClick = useCallback(
    (e) => {
      const copyBtn = e.target?.closest?.(".md-copy-btn");
      if (copyBtn) {
        e.preventDefault();
        const codeEl = copyBtn.closest(".md-code-wrap")?.querySelector("pre code");
        const txt = codeEl?.textContent || "";
        if (txt) {
          onCopyText?.(txt);
          const orig = copyBtn.textContent;
          copyBtn.textContent = trStatic("已复制", "Copied");
          setTimeout(() => {
            copyBtn.textContent = orig || trStatic("复制", "Copy");
          }, 1400);
        }
        return;
      }
      const localLink = e.target?.closest?.("a.md-local-link, a[href^='file:']");
      if (localLink) {
        e.preventDefault();
        const target =
          localLink.getAttribute("data-local-url") ||
          localLink.getAttribute("data-local-path") ||
          localLink.getAttribute("href") ||
          "";
        if (target && target !== "#") {
          const cur = info?.path || curPath;
          if (cur) setNavHistory((prev) => [...prev.slice(-19), cur]);
          setCompareMode(false);
          setCurPath(target);
        }
      }
    },
    [info?.path, curPath, onCopyText]
  );

  const handleNavBack = useCallback(() => {
    setNavHistory((prev) => {
      if (prev.length === 0) return prev;
      const target = prev[prev.length - 1];
      setCompareMode(false);
      setCurPath(target);
      return prev.slice(0, -1);
    });
  }, []);

  const isCompactViewport = typeof window !== "undefined" && window.innerWidth <= 768;
  const maxDim = pixelMode ? 0 : remoteMode && isCompactViewport ? 1080 : 1440;
  const imgQuality = remoteMode && isCompactViewport ? 78 : 82;
  const videoPreviewHeight = remoteMode && isCompactViewport ? 540 : 720;
  const imgFmt = pixelMode ? "png" : "webp";
  const effTm = isHdr || showLdrControls || tm !== "aces" ? tm : "none";
  const fileVer = mediaVerOf(info);

  // Quietly prefetch immediate prev/next image siblings so Next/Prev flips hit VPS LRU cache (~4ms)
  useEffect(() => {
    if (!viewer?.open || compareMode || pixelMode || !isImageLike || !info?.path || imageSiblings.length < 2) {
      return;
    }
    const curKey = normPathKey(info.path);
    const idx = imageSiblings.findIndex((s) => normPathKey(s.path) === curKey);
    if (idx < 0) return;
    const neighbors = [];
    if (idx + 1 < imageSiblings.length) neighbors.push(imageSiblings[idx + 1]);
    if (idx - 1 >= 0) neighbors.push(imageSiblings[idx - 1]);
    if (!neighbors.length) return;

    const timer = setTimeout(() => {
      for (const nb of neighbors) {
        if (!nb?.path) continue;
        const nbVer = nb.mtime ? `${Math.round(Number(nb.mtime) * 1000)}_${Number(nb.size || 0)}` : "";
        const nbTm = nb.kind === "hdr" ? "aces" : "none";
        const url = mediaRenderUrl(nb.path, {
          ev: 0,
          tm: nbTm,
          maxDim,
          fmt: "webp",
          quality: imgQuality,
          v: nbVer,
        });
        const img = new Image();
        img.decoding = "async";
        img.src = url;
      }
    }, 280);
    return () => clearTimeout(timer);
  }, [viewer?.open, compareMode, pixelMode, isImageLike, info?.path, imageSiblings, maxDim, imgQuality]);

  if (!viewer?.open) return null;

  const openSibling = (p) => {
    setCurPath(p);
    setCompareMode(false);
    setZoom(1);
    setPan({ x: 0, y: 0 });
  };

  const enterCompare = () => {
    const a = info?.path || curPath;
    const aKey = normPathKey(a);
    const other = imageSiblings.find((s) => normPathKey(s.path) !== aKey);
    setPathA(a);
    setPathB(other?.path || a);
    setCompareMode(true);
    setCompareSub("swipe");
    setSplitPct(50);
    setZoom(1);
    setPan({ x: 0, y: 0 });
  };

  const openParentGallery = () => {
    const dir = info?.parent || curPath;
    if (!dir) return;
    setCompareMode(false);
    setGalleryPickMode(false);
    setGalleryPicked([]);
    setCurPath(dir);
  };

  // Stage pointer handlers (pan when zoomed, double-tap zoom)
  const onStagePointerDown = (e) => {
    if (compareMode && compareSub === "swipe") return;
    if (compareMode && compareSub === "blink") {
      setBlinkShowB(true);
      return;
    }
    const now = Date.now();
    if (now - lastTapRef.current < 280) {
      lastTapRef.current = 0;
      if (zoom > 1.1) {
        setZoom(1);
        setPan({ x: 0, y: 0 });
      } else {
        setZoom(2.5);
      }
      return;
    }
    lastTapRef.current = now;
    if (zoom > 1) {
      dragRef.current = { x: e.clientX, y: e.clientY, px: pan.x, py: pan.y };
      e.currentTarget.setPointerCapture?.(e.pointerId);
    }
  };

  const onStagePointerMove = (e) => {
    if (!dragRef.current) return;
    setPan({
      x: dragRef.current.px + (e.clientX - dragRef.current.x),
      y: dragRef.current.py + (e.clientY - dragRef.current.y),
    });
  };

  const onStagePointerUp = () => {
    dragRef.current = null;
    if (compareMode && compareSub === "blink") {
      setBlinkShowB(false);
    }
  };

  const onStageWheel = () => {};

  const onStageTouchStart = (e) => {
    if (e.touches.length === 2) {
      const dx = e.touches[0].clientX - e.touches[1].clientX;
      const dy = e.touches[0].clientY - e.touches[1].clientY;
      pinchRef.current = { dist: Math.hypot(dx, dy), startZoom: zoom };
    }
  };

  const onStageTouchMove = (e) => {
    if (e.touches.length === 2 && pinchRef.current) {
      const dx = e.touches[0].clientX - e.touches[1].clientX;
      const dy = e.touches[0].clientY - e.touches[1].clientY;
      const d = Math.hypot(dx, dy);
      if (pinchRef.current.dist > 10) {
        const next = Math.max(1, Math.min(12, +(pinchRef.current.startZoom * (d / pinchRef.current.dist)).toFixed(2)));
        setZoom(next);
        if (next <= 1.01) setPan({ x: 0, y: 0 });
      }
    }
  };

  const onStageTouchEnd = () => {
    pinchRef.current = null;
  };

  const updateSwipeFromClientX = (clientX) => {
    const el = swipeBoxRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return;
    const pct = ((clientX - rect.left) / rect.width) * 100;
    setSplitPct(Math.max(2, Math.min(98, pct)));
  };

  const handleGalleryCardClick = (f) => {
    if (galleryPickMode && (f.kind === "hdr" || f.kind === "image")) {
      setGalleryPicked((prev) => {
        const exists = prev.includes(f.path);
        const next = exists ? prev.filter((x) => x !== f.path) : [...prev, f.path].slice(-2);
        if (next.length === 2) {
          setPathA(next[0]);
          setPathB(next[1]);
          setCurPath(next[0]);
          setCompareMode(true);
          setCompareSub("swipe");
          setGalleryPickMode(false);
          return [];
        }
        return next;
      });
      return;
    }
    setCurPath(f.path);
  };

  const singleImgUrl = isImageLike
    ? mediaRenderUrl(info.path, { ev: evApplied, tm: effTm, maxDim, fmt: imgFmt, quality: imgQuality, v: fileVer })
    : "";
  const videoSrc =
    kind === "video" && info?.path
      ? mediaRawUrl(info.path, {
          preview: Boolean(videoPreviewMode && info.video_preview_available),
          maxHeight: videoPreviewHeight,
          v: fileVer,
        })
      : "";
  const verForPath = (p) => {
    if (!p) return "";
    const pk = normPathKey(p);
    if (info?.path && normPathKey(info.path) === pk) return fileVer;
    const hit = imageSiblings.find((s) => normPathKey(s.path) === pk);
    return mediaVerOf(hit);
  };
  const verA = compareMode ? verForPath(pathA) : "";
  const verB = compareMode ? verForPath(pathB) : "";
  const verDiff = verA || verB ? `${verA}_${verB}` : "";
  const urlA = compareMode && pathA ? mediaRenderUrl(pathA, { ev: evApplied, tm: effTm, maxDim, fmt: imgFmt, quality: imgQuality, v: verA }) : "";
  const urlB = compareMode && pathB ? mediaRenderUrl(pathB, { ev: evApplied, tm: effTm, maxDim, fmt: imgFmt, quality: imgQuality, v: verB }) : "";
  const urlDiff =
    compareMode && compareSub === "diff" && pathA && pathB
      ? mediaDiffUrl(pathA, pathB, { ev: evApplied, gain: diffGain, mode: diffMode, maxDim, fmt: imgFmt, v: verDiff })
      : "";

  const stats = info?.stats;
  const hasNanOrInf = Boolean(stats && (stats.nan_count > 0 || stats.inf_count > 0));
  const isA2AAttachment = info?.source === "a2a" || /^a2a:\/\//i.test(String(info?.path || curPath));
  const shortName = (p) => String(p || "").split(/[\\/]/).pop() || p;

  return (
    <div className={`rv-overlay ${isMarkdown ? "is-reader" : ""}`} {...rvBackdrop}>
      <div
        className={`rv-shell ${isMarkdown ? `is-reader is-reader-${mdReaderTheme}` : ""}`}
        data-theme={isMarkdown ? mdReaderTheme : undefined}
      >
        {/* Top Bar */}
        <header className="rv-header">
          <div className="rv-title-wrap">
            <div className="rv-title-row">
              {navHistory.length > 0 && (
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={handleNavBack}
                  title={tr("返回上一篇文档", "Back to previous document")}
                >
                  {tr("← 返回", "← Back")}
                </button>
              )}
              {kind === "hdr" && <span className="rv-badge hdr">EXR/HDR</span>}
              {kind === "image" && <span className="rv-badge img">IMG</span>}
              {kind === "html" && <span className="rv-badge html">HTML</span>}
              {kind === "video" && <span className="rv-badge video">VIDEO</span>}
              {kind === "pdf" && <span className="rv-badge pdf">PDF</span>}
              {kind === "dir" && <span className="rv-badge dir"><Icon name="folder" size={14} /> {tr("目录", " Folder")}</span>}
              {isMarkdown && <span className="rv-badge md">MD</span>}
              <span className="rv-title" title={info?.path || curPath}>
                {compareMode ? tr("A / B 对比", "A / B Compare") : info?.name || shortName(curPath)}
              </span>
            </div>
            <div className="rv-sub">
              {info?.width && info?.height && !compareMode ? (
                <span>
                  {info.width}×{info.height} · {fmtBytes(info.size)}
                  {stats && kind === "hdr" ? ` · p50 ${fmtNum(stats.p50)} · p95 ${fmtNum(stats.p95)} · max ${fmtNum(stats.max)}` : ""}
                  {hasNanOrInf ? <> · <Icon name="alert" size={12} /> NaN:{stats.nan_count} Inf:{stats.inf_count}</> : ""}
                </span>
              ) : isA2AAttachment ? (
                <span>
                  {tr("站内信附件", "Mail Attachment")}
                  {info?.size ? ` · ${fmtBytes(info.size)}` : ""}
                </span>
              ) : isMarkdown && info?.size ? (
                <span>
                  {fmtBytes(info.size)} · <span className="mono">{info?.path || curPath}</span>
                </span>
              ) : (
                <span className="mono">{info?.path || curPath}</span>
              )}
            </div>
          </div>

          <div className="rv-head-actions">
            {isMarkdown && (
              <>
                <button
                  type="button"
                  className={`btn btn-xs ${mdRawMode ? "btn-primary" : "btn-ghost"}`}
                  onClick={() => setMdRawMode((v) => !v)}
                  title={mdRawMode ? tr("切换回渲染阅读视图", "Switch to rendered reader view") : tr("查看 Markdown 源码", "View Markdown source")}
                >
                  {mdRawMode ? <><Icon name="book" size={13} /> {tr("阅读", "Read")}</> : tr("源码", "Raw")}
                </button>
                <button
                  type="button"
                  className="btn btn-xs btn-ghost"
                  onClick={toggleMdReaderTheme}
                  title={
                    mdReaderTheme === "light"
                      ? tr("切换暗色阅读背景", "Switch to dark reading background")
                      : tr("切换柔和纸白阅读背景", "Switch to soft paper-white reading background")
                  }
                >
                  {mdReaderTheme === "light" ? <><Icon name="moon" size={13} /> {tr("暗色", "Dark")}</> : <><Icon name="sun" size={13} /> {tr("纸白", "Light")}</>}
                </button>
              </>
            )}
            {isImageLike && !compareMode && (
              <button
                type="button"
                className={`btn btn-xs ${pixelMode ? "btn-primary" : "btn-ghost"}`}
                onClick={() => setPixelMode((v) => !v)}
                title={
                  pixelMode
                    ? tr("当前已显示原图 1:1 像素，点击切回轻量 WebP 预览", "Viewing 1:1 original — click for fast WebP preview")
                    : tr("当前为轻量 WebP 预览（省流秒开），点击切换原图 1:1 无损查看", "Viewing fast WebP preview — click for 1:1 original")
                }
              >
                {pixelMode ? <><Icon name="check" size={13} /> {tr("原图 1:1", "Original 1:1")}</> : tr("原图 1:1", "Original 1:1")}
              </button>
            )}
            {isImageLike && !compareMode && imageSiblings.length >= 2 && (
              <button type="button" className="btn btn-xs btn-accent" onClick={enterCompare}>
                {tr("⇄ 对比", "⇄ Compare")}
              </button>
            )}
            {compareMode && (
              <button type="button" className="btn btn-xs btn-ghost" onClick={() => setCompareMode(false)}>
                {tr("单图", "Single")}
              </button>
            )}
            {kind !== "dir" && info?.parent && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={openParentGallery}
                title={tr("打开所在目录画廊", "Open parent folder gallery")}
              >
                <Icon name="folder" size={14} /> {tr("画廊", " Gallery")}
              </button>
            )}
            {kind !== "dir" && info?.path && (
              <a
                href={mediaDownloadUrl(info.path, fileVer)}
                download={info.name || ""}
                className="btn btn-xs btn-primary"
                style={{ textDecoration: "none" }}
                title={tr("下载原文件到本地", "Download original file")}
              >
                <Icon name="download" size={14} /> {tr("下载", " Download")}
              </a>
            )}
            {kind === "html" && info?.site_url && (
              <a
                href={appUrl(info.site_url)}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-xs btn-primary"
                style={{ textDecoration: "none" }}
              >
                {tr("↗ 新标签", "↗ New Tab")}
              </a>
            )}
            {kind === "video" && info?.path && info?.video_preview_available && (
              <button
                type="button"
                className={`btn btn-xs ${videoPreviewMode ? "btn-primary" : "btn-ghost"}`}
                onClick={() => {
                  teardownVideoElement(videoRef.current);
                  const next = !videoPreviewMode;
                  setVideoPreviewMode(next);
                  setVideoBuffering(next);
                }}
                title={
                  videoPreviewMode
                    ? tr("当前为 720p faststart 轻量预览流，点击切换原片播放", "Playing lightweight 720p faststart preview — click for original")
                    : tr("当前为原片播放，点击切换 720p faststart 轻量预览以加速外网加载", "Playing original video — click for faststart preview")
                }
              >
                {videoPreviewMode ? <><Icon name="bolt" size={13} /> {tr("轻量预览", "Fast Preview")}</> : <><Icon name="video" size={13} /> {tr("原片播放", "Original")}</>}
              </button>
            )}
            {kind === "video" && info?.path && (
              <a
                href={videoSrc || mediaRawUrl(info.path, { v: fileVer })}
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn-xs btn-ghost"
                style={{ textDecoration: "none" }}
                onClick={() => teardownVideoElement(videoRef.current)}
              >
                {tr("↗ 新标签", "↗ New Tab")}
              </a>
            )}
            {!remoteMode && onLocalSystemOpen && curPath && (
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => onLocalSystemOpen(info?.path || curPath, false)}
                title={tr("用本机软件打开", "Open with local system app")}
              >
                <Icon name="laptop" size={14} /> {tr("本地开", " Open Locally")}
              </button>
            )}
            <button
              type="button"
              className="btn btn-xs btn-ghost"
              onClick={() => onCopyText?.(info?.path || curPath)}
              title={tr("复制完整路径", "Copy full path")}
            >
              {tr("复制", "Copy")}
            </button>
          </div>
          <button
            type="button"
            className="btn btn-xs btn-ghost rv-close-btn"
            onClick={handleClose}
            aria-label={tr("关闭", "Close")}
          >
            <Icon name="close" size={15} />
          </button>
        </header>

        {/* A/B Compare Toolbar */}
        {compareMode && (
          <div className="rv-compare-bar">
            <div className="rv-compare-picks">
              <label className="rv-pick">
                <span className="rv-pick-tag a">A</span>
                <select value={pathA} onChange={(e) => setPathA(e.target.value)}>
                  {imageSiblings.map((s) => (
                    <option key={s.path} value={s.path}>
                      {s.name}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="btn btn-xs btn-ghost"
                onClick={() => {
                  const a = pathA;
                  setPathA(pathB);
                  setPathB(a);
                }}
                title={tr("交换 A / B", "Swap A / B")}
              >
                ⇄
              </button>
              <label className="rv-pick">
                <span className="rv-pick-tag b">B</span>
                <select value={pathB} onChange={(e) => setPathB(e.target.value)}>
                  {imageSiblings.map((s) => (
                    <option key={s.path} value={s.path}>
                      {s.name}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div className="rv-compare-tabs">
              {[
                { id: "swipe", icon: "layers", label: tr("卷帘", "Swipe") },
                { id: "blink", icon: "eye", label: tr("瞬切", "Blink") },
                { id: "diff", icon: "flame", label: tr("误差图", "Diff") },
              ].map((t) => (
                <button
                  key={t.id}
                  type="button"
                  className={`rv-pill ${compareSub === t.id ? "active" : ""}`}
                  onClick={() => setCompareSub(t.id)}
                >
                  <Icon name={t.icon} size={13} /> {t.label}
                </button>
              ))}
              {compareSub === "diff" && (
                <>
                  {DIFF_MODES.map((dm) => (
                    <button
                      key={dm.id}
                      type="button"
                      className={`rv-pill sm ${diffMode === dm.id ? "active" : ""}`}
                      onClick={() => setDiffMode(dm.id)}
                    >
                      {tr(dm.zh, dm.en)}
                    </button>
                  ))}
                  {DIFF_GAINS.map((g) => (
                    <button
                      key={g}
                      type="button"
                      className={`rv-pill sm ${diffGain === g ? "active" : ""}`}
                      onClick={() => setDiffGain(g)}
                    >
                      {g}×
                    </button>
                  ))}
                </>
              )}
            </div>
            {compareSub === "diff" && diffStats && (
              <div className="rv-diff-metrics">
                <span>PSNR <strong>{diffStats.psnr} dB</strong></span>
                <span>RMSE <strong>{fmtNum(diffStats.rmse)}</strong></span>
                <span>MAE <strong>{fmtNum(diffStats.mae)}</strong></span>
                <span>RelMAE <strong>{(diffStats.rel_mae * 100).toFixed(2)}%</strong></span>
              </div>
            )}
          </div>
        )}

        {/* Main Viewport */}
        <div className="rv-body">
          {loading && !info ? (
            <div className="rv-center-msg"><Icon name="bolt" size={14} /> {tr("正在通过隧道加载结果…", " Loading result through tunnel…")}</div>
          ) : errMsg ? (
            <div className="rv-center-msg err"><Icon name="alert" size={14} /> {errMsg}</div>
          ) : compareMode ? (
            compareSub === "swipe" ? (
              <div
                ref={swipeBoxRef}
                className="rv-swipe-stage"
                onPointerDown={(e) => {
                  swipingRef.current = true;
                  e.currentTarget.setPointerCapture?.(e.pointerId);
                  updateSwipeFromClientX(e.clientX);
                }}
                onPointerMove={(e) => {
                  if (swipingRef.current) updateSwipeFromClientX(e.clientX);
                }}
                onPointerUp={() => {
                  swipingRef.current = false;
                }}
                onPointerCancel={() => {
                  swipingRef.current = false;
                }}
              >
                <img
                  src={urlB}
                  alt="B"
                  className={`rv-stage-img rv-swipe-base ${pixelMode ? "pixelated" : ""}`}
                  draggable={false}
                />
                <div className="rv-swipe-top-wrap" style={{ clipPath: `inset(0 ${100 - splitPct}% 0 0)` }}>
                  <img
                    src={urlA}
                    alt="A"
                    className={`rv-stage-img rv-swipe-top ${pixelMode ? "pixelated" : ""}`}
                    draggable={false}
                  />
                </div>
                <div className="rv-swipe-line" style={{ left: `${splitPct}%` }}>
                  <div className="rv-swipe-knob">⇄</div>
                </div>
                <div className="rv-float-tag left">A · {shortName(pathA)}</div>
                <div className="rv-float-tag right">B · {shortName(pathB)}</div>
              </div>
            ) : compareSub === "blink" ? (
              <div
                className="rv-image-stage"
                onPointerDown={onStagePointerDown}
                onPointerUp={onStagePointerUp}
                onPointerLeave={onStagePointerUp}
              >
                <img
                  src={blinkShowB ? urlB : urlA}
                  alt={blinkShowB ? "B" : "A"}
                  className={`rv-stage-img ${pixelMode ? "pixelated" : ""}`}
                  draggable={false}
                />
                <div className="rv-float-tag left">
                  {blinkShowB ? `B · ${shortName(pathB)}` : `A · ${shortName(pathA)}`}
                  {tr("（按住屏幕 / 空格键瞬切）", " (Hold screen / Space to blink)")}
                </div>
              </div>
            ) : (
              <div
                className="rv-image-stage"
                onPointerDown={onStagePointerDown}
                onPointerMove={onStagePointerMove}
                onPointerUp={onStagePointerUp}
                ref={stageElRef}
                onWheel={onStageWheel}
                onTouchStart={onStageTouchStart}
                onTouchMove={onStageTouchMove}
                onTouchEnd={onStageTouchEnd}
              >
                <img
                  src={urlDiff}
                  alt="Diff"
                  className={`rv-stage-img ${pixelMode ? "pixelated" : ""}`}
                  style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
                  draggable={false}
                />
              </div>
            )
          ) : isImageLike ? (
            <div
              className="rv-image-stage"
              onPointerDown={onStagePointerDown}
              onPointerMove={onStagePointerMove}
              onPointerUp={onStagePointerUp}
              ref={stageElRef}
              onWheel={onStageWheel}
              onTouchStart={onStageTouchStart}
              onTouchMove={onStageTouchMove}
              onTouchEnd={onStageTouchEnd}
            >
              <img
                src={singleImgUrl}
                alt={info.name}
                className={`rv-stage-img ${pixelMode ? "pixelated" : ""}`}
                style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}
                draggable={false}
              />
              <div className="rv-zoom-bar" onPointerDown={(e) => e.stopPropagation()}>
                <button
                  type="button"
                  className="rv-pill sm"
                  onClick={() => {
                    const next = Math.max(1, +(zoom / 1.5).toFixed(2));
                    setZoom(next);
                    if (next <= 1.01) setPan({ x: 0, y: 0 });
                  }}
                >
                  −
                </button>
                <button
                  type="button"
                  className="rv-pill sm"
                  onClick={() => {
                    setZoom(1);
                    setPan({ x: 0, y: 0 });
                  }}
                >
                  {Math.round(zoom * 100)}%
                </button>
                <button
                  type="button"
                  className="rv-pill sm"
                  onClick={() => setZoom((z) => Math.min(12, +(z * 1.5).toFixed(2)))}
                >
                  +
                </button>
                <button
                  type="button"
                  className={`rv-pill sm ${pixelMode ? "active" : ""}`}
                  onClick={() => setPixelMode((v) => !v)}
                  title={tr("原图无损像素放大（查噪点/firefly）", "Lossless 1:1 pixel zoom (inspect noise / fireflies)")}
                >
                  {pixelMode ? <><Icon name="check" size={13} /> {tr("原图 1:1", "1:1 Orig")}</> : tr("原图 1:1", "1:1 Orig")}
                </button>
                {kind === "image" && (
                  <button
                    type="button"
                    className={`rv-pill sm ${showLdrControls ? "active" : ""}`}
                    onClick={() => setShowLdrControls((v) => !v)}
                  >
                    <Icon name="sliders" size={14} /> {tr("曝光", " Exposure")}
                  </button>
                )}
              </div>
            </div>
          ) : kind === "dir" && info?.listing ? (
            <div className="rv-gallery-wrap">
              <div className="rv-gallery-bar">
                <div className="rv-gallery-nav">
                  {info.listing.parent && (
                    <button
                      type="button"
                      className="btn btn-xs btn-ghost"
                      onClick={() => setCurPath(info.listing.parent)}
                    >
                      {tr("↑ 上级目录", "↑ Up")}
                    </button>
                  )}
                  <span className="muted-sm">
                    {tr(
                      `${info.listing.dirs.length} 个子目录 · ${info.listing.files.length} 个结果文件`,
                      `${info.listing.dirs.length} folders · ${info.listing.files.length} files`
                    )}
                  </span>
                </div>
                {info.listing.files.filter((f) => f.kind === "hdr" || f.kind === "image").length >= 2 && (
                  <button
                    type="button"
                    className={`btn btn-xs ${galleryPickMode ? "btn-primary" : "btn-accent"}`}
                    onClick={() => {
                      setGalleryPickMode((v) => !v);
                      setGalleryPicked([]);
                    }}
                  >
                    {galleryPickMode
                      ? tr(`已选 ${galleryPicked.length}/2（再点一张）`, `Picked ${galleryPicked.length}/2 (pick next)`)
                      : tr("⇄ 选两张对比", "⇄ Pick 2 to Compare")}
                  </button>
                )}
              </div>

              {info.listing.dirs.length > 0 && (
                <div className="rv-dir-chips">
                  {info.listing.dirs.map((d) => (
                    <button key={d.path} type="button" className="rv-dir-chip" onClick={() => setCurPath(d.path)}>
                      <Icon name="folder" size={14} /> {d.name}
                    </button>
                  ))}
                </div>
              )}

              {info.listing.files.length === 0 ? (
                <div className="rv-center-msg">
                  {tr("该目录下暂无图片 / EXR / HTML / 视频结果。", "No image, EXR/HDR, HTML, or video results in this folder.")}
                </div>
              ) : (
                <div className="rv-gallery-grid">
                  {info.listing.files.map((f) => {
                    const pickedIdx = galleryPicked.indexOf(f.path);
                    const isMediaImg = f.kind === "hdr" || f.kind === "image";
                    return (
                      <button
                        key={f.path}
                        type="button"
                        className={`rv-gal-card ${pickedIdx >= 0 ? "is-picked" : ""}`}
                        onClick={() => handleGalleryCardClick(f)}
                      >
                        <div className="rv-gal-thumb">
                          {isMediaImg ? (
                            <img
                              src={mediaRenderUrl(f.path, { maxDim: 420, tm: f.kind === "hdr" ? "aces" : "none", v: mediaVerOf(f) })}
                              alt={f.name}
                              loading="lazy"
                            />
                          ) : (
                            <div className="rv-gal-icon">
                              <Icon name={f.kind === "html" ? "network" : f.kind === "video" ? "video" : f.kind === "pdf" ? "file-text" : "image"} size={28} />
                            </div>
                          )}
                          <span className={`rv-badge sm ${f.kind}`}>
                            {f.kind === "hdr" ? "EXR" : f.kind.toUpperCase()}
                          </span>
                          {pickedIdx >= 0 && <span className="rv-pick-badge">{pickedIdx === 0 ? "A" : "B"}</span>}
                        </div>
                        <div className="rv-gal-name" title={f.name}>
                          {f.name}
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          ) : kind === "html" && info?.site_url ? (
            <iframe
              key={`${info.path}:${fileVer}:${info.site_url}`}
              src={appUrl(info.site_url)}
              title={info.name}
              className="rv-iframe"
              sandbox="allow-scripts"
            />
          ) : kind === "video" ? (
            <div style={{ position: "relative", width: "100%", height: "100%", display: "flex", flexDirection: "column" }}>
              {videoBuffering && videoPreviewMode && (
                <div
                  style={{
                    position: "absolute",
                    top: 10,
                    left: "50%",
                    transform: "translateX(-50%)",
                    zIndex: 5,
                    padding: "4px 12px",
                    borderRadius: 999,
                    background: "rgba(15, 20, 32, 0.85)",
                    color: "#fbbf24",
                    fontSize: 12,
                    pointerEvents: "none",
                  }}
                >
                  <Icon name="bolt" size={14} /> {tr("正在准备轻量 faststart 预览流（首次需数秒，后续秒开）…", " Preparing faststart preview stream…")}
                </div>
              )}
              <div style={{ flex: 1, minHeight: 0, display: "flex" }}>
                <SafeVideoPlayer key={videoSrc} src={videoSrc} videoRef={videoRef} onReady={() => setVideoBuffering(false)} />
              </div>
            </div>
          ) : kind === "svg" ? (
            <div className="rv-image-stage">
              <img src={mediaRawUrl(info.path, { v: fileVer })} alt={info.name} className="rv-stage-img" />
            </div>
          ) : kind === "pdf" ? (
            <iframe
              key={`${info.path}:${fileVer}`}
              src={mediaRawUrl(info.path, { v: fileVer })}
              title={info.name}
              className="rv-iframe"
            />
          ) : isMdReaderView ? (
            <div ref={mdScrollRef} className="rv-md-scroll">
              {textContent ? (
                <article
                  className="rv-md-article md-body"
                  onClick={handleMdArticleClick}
                  dangerouslySetInnerHTML={{ __html: renderedMdHtml }}
                />
              ) : (
                <div className="rv-center-msg">{tr("（空文档）", "(Empty document)")}</div>
              )}
            </div>
          ) : kind === "text" ? (
            <pre className={`rv-text-view ${isMarkdown ? "is-md-raw" : ""}`}>
              {textContent || tr("（空文件）", "(Empty file)")}
            </pre>
          ) : (
            <div className="rv-center-msg">
              <div>
                {tr(
                  `该文件暂不支持在线预览（${info?.name || curPath}${info?.size ? ` · ${fmtBytes(info.size)}` : ""}），可直接下载到本地`,
                  `Inline preview is not supported for this file (${info?.name || curPath}${info?.size ? ` · ${fmtBytes(info.size)}` : ""}). You can download it directly.`
                )}
              </div>
              <div style={{ display: "flex", gap: 8, justifyContent: "center", flexWrap: "wrap", marginTop: 12 }}>
                {info?.path && (
                  <a
                    href={mediaDownloadUrl(info.path, fileVer)}
                    download={info.name || ""}
                    className="btn btn-sm btn-primary"
                    style={{ textDecoration: "none" }}
                  >
                    <Icon name="download" size={14} /> {tr("下载原文件", " Download File")}
                  </a>
                )}
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  onClick={() => onCopyText?.(info?.path || curPath)}
                >
                  <Icon name="copy" size={14} /> {tr("复制文件路径", " Copy File Path")}
                </button>
              </div>
            </div>
          )}
        </div>

        {/* Tev / HDR Exposure + Tonemap Controls */}
        {(isHdr || showLdrControls) && (isImageLike || compareMode) && (
          <div className="rv-tev-bar">
            <div className="rv-ev-row">
              <span className="rv-ev-label">
                EV <strong>{evInput >= 0 ? `+${evInput.toFixed(2)}` : evInput.toFixed(2)}</strong>
              </span>
              <input
                type="range"
                min={-6}
                max={6}
                step={0.25}
                value={evInput}
                onChange={(e) => setEvInput(parseFloat(e.target.value))}
                className="rv-ev-slider"
              />
              <div className="rv-ev-quick">
                <button type="button" className="rv-pill sm" onClick={() => setEvInput((v) => Math.max(-6, +(v - 1).toFixed(2)))}>
                  -1
                </button>
                <button type="button" className="rv-pill sm" onClick={() => setEvInput(0)}>
                  0
                </button>
                <button type="button" className="rv-pill sm" onClick={() => setEvInput((v) => Math.min(6, +(v + 1).toFixed(2)))}>
                  +1
                </button>
              </div>
            </div>
            <div className="rv-tm-row">
              {TM_MODES.map((m) => (
                <button
                  key={m.id}
                  type="button"
                  className={`rv-pill sm ${tm === m.id ? "active" : ""}`}
                  onClick={() => setTm(m.id)}
                >
                  {tr(m.zh, m.en)}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Sibling Filmstrip for 1-Tap Switching */}
        {isImageLike && !compareMode && imageSiblings.length > 1 && (
          <div className="rv-filmstrip">
            {imageSiblings.map((s) => {
              const active = normPathKey(s.path) === normPathKey(info?.path || curPath);
              return (
                <button
                  key={normPathKey(s.path)}
                  type="button"
                  className={`rv-film-item ${active ? "active" : ""}`}
                  onClick={() => openSibling(s.path)}
                  title={s.name}
                >
                  <img
                    src={mediaRenderUrl(s.path, { maxDim: 160, tm: s.kind === "hdr" ? "aces" : "none", v: mediaVerOf(s) })}
                    alt={s.name}
                    loading="lazy"
                  />
                  <span>{s.name}</span>
                </button>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
