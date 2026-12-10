// The weekly budget's arithmetic for the page (CC-064 a). Money is whole cents and shares are whole percents, so the
// page never adds binary fractions. The server checks the same rules and is the one that decides.

/** "250", "250.5" or "250.50" as whole cents, or null for anything else (a sign, 3 decimals, text, empty). */
export function amountCents(text: string): number | null {
  const m = /^(\d{1,7})(?:\.(\d{1,2}))?$/.exec(text.trim());
  if (!m) return null;
  const cents = Number(m[1]) * 100 + Number((m[2] ?? "").padEnd(2, "0") || 0);
  return cents > 0 && cents <= 100_000_000 ? cents : null;
}

/** Whole cents as the string the server takes: 25000 -> "250.00". */
export function centsText(cents: number): string {
  return `${Math.floor(cents / 100)}.${String(cents % 100).padStart(2, "0")}`;
}

/** An app's share of the week, in cents, half up, as the server computes it. */
export function shareCents(totalCents: number, percent: number): number {
  return Math.floor((totalCents * percent + 50) / 100);
}

/** As even as whole percents allow, the first apps taking the extra points. */
export function evenShares(keys: string[], paused: string[] = []): Record<string, number> {
  const out: Record<string, number> = {};
  const live = keys.filter((k) => !paused.includes(k));
  keys.forEach((k) => { out[k] = 0; });
  live.forEach((k, i) => { out[k] = Math.floor(100 / live.length) + (i < 100 % live.length ? 1 : 0); });
  return out;
}

/** The saved shares as a form can edit them after the roster changed (CC-064, Codex round 1): ccd zeroes an app paused
 *  since the save and drops one that is gone, so what is left may add up to less than 100. Keep a paused app at 0, give
 *  the rest their share of 100 in proportion (largest remainder, earlier app first on a tie), or evenly when nothing is
 *  left. `changed` says the saved shares did not add up to 100, so the form must be saved to match. */
export function normalizeShares(saved: Record<string, number>, keys: string[], paused: string[] = []): { shares: Record<string, number>; changed: boolean } {
  const live = keys.filter((k) => !paused.includes(k));
  const had = live.map((k) => Math.max(0, Math.round(saved[k] ?? 0)));
  const total = had.reduce((n, x) => n + x, 0);
  const zero = Object.fromEntries(keys.map((k) => [k, 0]));
  if (total === 100) return { shares: { ...zero, ...Object.fromEntries(live.map((k, i) => [k, had[i]])) }, changed: false };
  if (!live.length) return { shares: zero, changed: true };
  if (total === 0) return { shares: evenShares(keys, paused), changed: true };
  const ideal = had.map((x) => x * 100 / total);
  const floors = ideal.map(Math.floor);
  let spare = 100 - floors.reduce((n, x) => n + x, 0);
  const order = ideal.map((x, i) => [x - Math.floor(x), i] as const).sort((a, b) => b[0] - a[0] || a[1] - b[1]);
  for (const [, i] of order) { if (spare <= 0) break; floors[i] += 1; spare -= 1; }
  return { shares: { ...zero, ...Object.fromEntries(live.map((k, i) => [k, floors[i]])) }, changed: true };
}

/** The same apps with the same percents (CC-064, Codex round 3): key sets matter, so a leftover 0% app or a missing new
 *  one counts as a difference even when both add up to 100. */
export function sameShares(a: Record<string, number>, b: Record<string, number>): boolean {
  const ka = Object.keys(a);
  return ka.length === Object.keys(b).length && ka.every((k) => k in b && a[k] === b[k]);
}

/** The status note under the sliders (CC-064, Codex round 6, answer 453): it names only which apps were added, removed
 *  or paused compared with the shares the editor started from, and claims nothing about any percent, any share moving
 *  or any total, so no share or roster combination can make it wrong. Only the keys of `before` and `after` are
 *  compared. A paused app is named when it was not paused at the start (`pausedBefore`), whatever share it held, and not
 *  when it was already paused. "" when nothing was added, removed or newly paused. Save is disabled with no active
 *  app, so then the note says so instead of asking to save. `names` are the apps' display names (a removed app has none). */
export function changeNote(before: Record<string, number>, after: Record<string, number>, paused: string[] = [],
  names: Record<string, string> = {}, pausedBefore: string[] = []): string {
  const nm = (k: string) => names[k] ?? "An app";
  const parts = [
    ...Object.keys(after).filter((k) => !(k in before)).map((k) => `${nm(k)} was added.`),
    ...Object.keys(before).filter((k) => !(k in after)).map((k) => `${nm(k)} was removed.`),
    ...Object.keys(after).filter((k) => k in before && paused.includes(k) && !pausedBefore.includes(k)).map((k) => `${nm(k)} was paused.`),
  ];
  if (!parts.length) return "";
  const anyActive = Object.keys(after).some((k) => !paused.includes(k));
  parts.push(anyActive ? "Check the shares, then save." : "No app is active.");
  return parts.join(" ");
}

/** One slider moved to `value`: the others share what is left in proportion to what they had (largest remainder, so
 *  the total stays exactly 100), or evenly when they had nothing. Moving a slider never changes it by itself. */
export function rebalance(shares: Record<string, number>, key: string, value: number, paused: string[] = []): Record<string, number> {
  const keys = Object.keys(shares);
  const v = Math.max(0, Math.min(100, Math.round(value)));
  // CC-064: a paused app stays at 0 and never takes points back.
  const others = keys.filter((k) => k !== key && !paused.includes(k));
  if (!others.length) return { ...Object.fromEntries(keys.map((k) => [k, 0])), [key]: 100 };
  const left = 100 - v;
  const had = others.reduce((n, k) => n + shares[k], 0);
  const ideal = others.map((k) => had > 0 ? shares[k] * left / had : left / others.length);
  const floors = ideal.map(Math.floor);
  let spare = left - floors.reduce((n, x) => n + x, 0);
  // Largest fractional part first; ties go to the earlier app, so the result is the same every time.
  const order = ideal.map((x, i) => [x - Math.floor(x), i] as const).sort((a, b) => b[0] - a[0] || a[1] - b[1]);
  for (const [, i] of order) { if (spare <= 0) break; floors[i] += 1; spare -= 1; }
  const out: Record<string, number> = {};
  for (const k of keys) out[k] = k === key ? v : paused.includes(k) ? 0 : floors[others.indexOf(k)];
  return out;
}
