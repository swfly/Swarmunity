import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

const staticSubpathPrefix = () => ({
  name: "static-subpath-prefix",
  transformIndexHtml(html) {
    return html
      .replaceAll("\r\n", "\n")
      .replaceAll('src="./dist/', 'src="static/dist/')
      .replaceAll('href="./dist/', 'href="static/dist/');
  },
});

// Emit standalone PWA manifest + 4 audited PNG icons for GitHub Pages Strict E2EE build.
// Intentionally registers NO Service Worker so E2EE keys, tokens, RPC, or user data can never be cached.
const pagesPwaAssets = (outDir) => ({
  name: "pages-pwa-assets",
  transformIndexHtml(html) {
    return html
      .replaceAll("\r\n", "\n")
      .replaceAll('href="pwa/manifest.webmanifest"', 'href="./manifest.webmanifest"')
      .replaceAll('href="pwa/icons/apple-touch-icon.png"', 'href="./icons/apple-touch-icon.png"');
  },
  closeBundle() {
    const outRoot = path.resolve(__dirname, outDir);
    const srcIconsDir = path.resolve(__dirname, "../web/pwa/icons");
    const dstIconsDir = path.join(outRoot, "icons");
    fs.mkdirSync(dstIconsDir, { recursive: true });
    for (const fname of ["icon-192.png", "icon-512.png", "apple-touch-icon.png", "maskable-512.png"]) {
      const src = path.join(srcIconsDir, fname);
      if (!fs.existsSync(src)) {
        throw new Error(`Missing audited PWA icon: ${src}`);
      }
      fs.copyFileSync(src, path.join(dstIconsDir, fname));
    }
    const manifest = {
      id: "./",
      name: "Swarmunity E2EE",
      short_name: "Swarmunity",
      lang: "zh-CN",
      description: "Swarmunity 严格端到端加密工作台（Strict E2EE）",
      start_url: "./",
      scope: "./",
      display: "standalone",
      theme_color: "#151619",
      background_color: "#151619",
      icons: [
        {
          src: "./icons/icon-192.png",
          sizes: "192x192",
          type: "image/png",
          purpose: "any",
        },
        {
          src: "./icons/icon-512.png",
          sizes: "512x512",
          type: "image/png",
          purpose: "any",
        },
        {
          src: "./icons/maskable-512.png",
          sizes: "512x512",
          type: "image/png",
          purpose: "maskable",
        },
      ],
    };
    fs.writeFileSync(
      path.join(outRoot, "manifest.webmanifest"),
      JSON.stringify(manifest, null, 2) + "\n",
      "utf-8"
    );
  },
});

// Keep only modern .woff2 KaTeX fonts (saves ~1.1MB / 40 legacy .woff/.ttf files in dist & OTA)
const katexWoff2Only = () => ({
  name: "katex-woff2-only",
  enforce: "pre",
  transform(code, id) {
    if (id.split("?")[0].replaceAll("\\", "/").endsWith("katex/dist/katex.min.css")) {
      return {
        code: code.replace(/,url\(fonts\/[^)]+\.(?:woff|ttf)\)\s*format\("[^"]+"\)/g, ""),
        map: null,
      };
    }
    return null;
  },
});

const pagesOutDir = String(process.env.VITE_PAGES_OUT_DIR || "").trim();
const isPagesBuild = Boolean(pagesOutDir);

export default defineConfig({
  plugins: isPagesBuild
    ? [react(), pagesPwaAssets(pagesOutDir), katexWoff2Only()]
    : [react(), staticSubpathPrefix(), katexWoff2Only()],
  // Relative base + static/ prefix so `static/dist/...` resolves cleanly at BOTH `/` (local) and `/zl/` (public subpath)!
  base: "./",
  build: {
    outDir: isPagesBuild ? pagesOutDir : "../web",
    emptyOutDir: isPagesBuild,
    assetsDir: "dist",
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("node_modules/react") || id.includes("node_modules/react-dom") || id.includes("node_modules/scheduler")) {
            return "vendor-react";
          }
          if (id.includes("node_modules/katex")) {
            return "vendor-katex";
          }
        },
      },
    },
  },
});
