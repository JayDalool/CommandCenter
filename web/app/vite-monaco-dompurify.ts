import type { Plugin } from "vite";

// CC-229: monaco-editor 0.57.0 does not import the npm `dompurify` package. Its
// domSanitize.js imports a vendored copy (3.4.15, HIGH advisory GHSA-hrxw-jjj6-2g2j,
// fixed in 3.5.0), so an npm `overrides` entry alone makes `npm audit` green while the
// browser bundle still ships the old sanitizer. This plugin sends that one import to the
// npm package (3.5.2, same default export, and monaco only calls addHook, removeAllHooks
// and sanitize), so the bundle ships the fixed copy.
//
// Known limit: this is a build-time resolveId hook. The dev server pre-bundles monaco
// (optimizeDeps) and does not run it, so `npm run dev` on 127.0.0.1:5173 still serves
// the vendored 3.4.15. That never ships; dist/ is what ccd serves.
//
// The redirect is keyed to an internal monaco path. If a monaco upgrade moves it, the
// build floor check below fails the build instead of shipping the old copy silently.

export const MONACO_SANITIZE_DIR = "/node_modules/monaco-editor/esm/vs/base/browser/";
export const VENDORED_SPECIFIER = "./dompurify/dompurify.js";
export const DOMPURIFY_FLOOR = "3.5.2";

export function monacoDompurify(): Plugin {
  return {
    name: "cc-monaco-dompurify",
    enforce: "pre",
    async resolveId(source, importer, options) {
      if (source !== VENDORED_SPECIFIER || !importer) return null;
      if (!importer.replace(/\\/g, "/").includes(MONACO_SANITIZE_DIR)) return null;
      const resolved = await this.resolve("dompurify", importer, { ...options, skipSelf: true });
      return resolved ?? null;
    },
  };
}

function parse(v: string): number[] {
  return v.split(".").map((n) => Number(n));
}

export function versionBelow(version: string, floor: string): boolean {
  const a = parse(version);
  const b = parse(floor);
  for (let i = 0; i < 3; i++) {
    if ((a[i] ?? 0) !== (b[i] ?? 0)) return (a[i] ?? 0) < (b[i] ?? 0);
  }
  return false;
}

// Every DOMPurify version string a built file declares: the license banner
// ("DOMPurify 3.5.2 |") and the `.version = "3.5.2"` assignment (minified: backticks) next to isSupported.
const BANNER = /DOMPurify (\d+\.\d+\.\d+) \|/g;
const ASSIGN = /\.version\s*=\s*["'`](\d+\.\d+\.\d+)["'`]\s*[,;]\s*\w+\.removed\s*=\s*\[\]/g;

export function dompurifyVersions(code: string): string[] {
  const found = new Set<string>();
  for (const re of [BANNER, ASSIGN]) {
    re.lastIndex = 0;
    for (const m of code.matchAll(re)) found.add(m[1]);
  }
  return [...found];
}

// Returns one message per problem; empty means the output is acceptable. Checks every
// emitted JS file (workers included): any DOMPurify below the floor fails, and so does
// output with no DOMPurify at all (the check would otherwise pass for the wrong reason).
export function checkDompurifyFloor(files: { name: string; code: string }[], floor = DOMPURIFY_FLOOR): string[] {
  const errors: string[] = [];
  let seen = 0;
  for (const f of files) {
    for (const v of dompurifyVersions(f.code)) {
      seen++;
      if (versionBelow(v, floor)) errors.push(`${f.name}: DOMPurify ${v} is below the ${floor} floor`);
    }
  }
  if (seen === 0) errors.push(`no DOMPurify version found in the build output (expected ${floor} or later)`);
  return errors;
}

type BundleItem = { type: "chunk"; code: string } | { type: "asset"; source: string | Uint8Array };

const JS_FILE = /\.[cm]?js$/;

// CC-229 review: Vite builds each `?worker` import (src/workspace/monaco.ts) in its own
// bundle and emits the result into this one as an *asset*, not a chunk. A check that
// read only chunks never saw worker JavaScript, so a worker carrying monaco's vendored
// DOMPurify would have shipped unchecked. Every emitted .js/.mjs/.cjs counts, chunk or
// asset, and asset bytes are decoded as text.
export function bundleJs(bundle: Record<string, BundleItem>): { name: string; code: string }[] {
  const files: { name: string; code: string }[] = [];
  for (const [name, item] of Object.entries(bundle)) {
    if (item.type === "chunk") files.push({ name, code: item.code });
    else if (JS_FILE.test(name)) {
      const code = typeof item.source === "string" ? item.source : new TextDecoder().decode(item.source);
      files.push({ name, code });
    }
  }
  return files;
}

export function dompurifyFloorCheck(): Plugin {
  return {
    name: "cc-dompurify-floor",
    apply: "build",
    // Post, and last among generateBundle hooks: the worker assets are emitted by Vite's own
    // vite:worker generateBundle, so a check that ran before it would miss them again.
    enforce: "post",
    generateBundle: {
      order: "post",
      handler(_options, bundle) {
        const errors = checkDompurifyFloor(bundleJs(bundle as unknown as Record<string, BundleItem>));
        if (errors.length) this.error(`CC-229 DOMPurify floor check failed:\n${errors.join("\n")}`);
      },
    },
  };
}
