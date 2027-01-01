// Reads the built JS and the installed dompurify version for bundle-deps.spec.ts. Plain .mjs so the type check
// needs no @types/node (same pattern as serve.mjs).
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";

/** Every .js file under dist (assets, workers included), as { name, code }. */
export function distJs(dist) {
  const out = [];
  const walk = (dir) => {
    for (const e of readdirSync(dir, { withFileTypes: true })) {
      const p = join(dir, e.name);
      if (e.isDirectory()) walk(p);
      else if (e.name.endsWith(".js")) out.push({ name: p.slice(dist.length + 1), code: readFileSync(p, "utf8") });
    }
  };
  walk(dist);
  return out;
}

/** The version npm installed for dompurify. */
export function installedDompurify() {
  return JSON.parse(readFileSync("node_modules/dompurify/package.json", "utf8")).version;
}
