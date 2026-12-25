// The routes the suite opens, in Classic and in the HQ preview, as the address bar shows them after "#/".

/** Every screen and Settings tab, plus a task detail and the two pop-out windows, with what each must show. The router
 *  sends an unknown screen to the Dashboard, so this is what stops a renamed or broken route from passing as one. */
export const SHOWS: Record<string, string> = {
  dashboard: "Dashboard", overview: "Dashboard", needs: "Needs You", workspace: "Workspace", tasks: "Task Manager",
  "tasks/SV-056": "SV-056", activity: "Activity / Logs", files: "Files", console: "Files",
  projects: "Projects", development: "Development", agents: "Agents", server: "Server", alerts: "Alerts",
  prs: "Pull requests", workspaces: "herdr layout",
  settings: "Settings › General", "settings?tab=desktop": "Settings › Desktop app",
  "settings?tab=developer": "Settings › Developer mode", "settings?tab=connection": "Settings › Connection",
  "settings?tab=policies": "Settings › Policies", "settings?tab=decisions": "Settings › Decisions",
  "settings?tab=workers": "Settings › Workers", "settings?tab=audit": "Settings › Audit",
  "settings?tab=usage": "Settings › Usage", "settings?tab=import": "Settings › Task migration preview",
  "settings?tab=diagnostics": "Settings › Diagnostics",
  room: "pop-out", pane: "pop-out",
};

/** What the HQ preview's top bar names differently: its sidebar's names for the same screens (hq/frame/nav.ts), and
 *  the HQ Settings section that holds each Classic one (hq/pages/Settings.tsx). */
export const SHOWS_HQ: Record<string, string> = { ...SHOWS, dashboard: "My Office", overview: "My Office", needs: "Decisions",
  tasks: "Engineering", activity: "Activity", agents: "Teams", projects: "Company",
  "settings?tab=desktop": "Settings › Connections", "settings?tab=developer": "Settings › Security",
  "settings?tab=connection": "Settings › Connections", "settings?tab=policies": "Settings › Operating profiles",
  "settings?tab=decisions": "Settings › Operating profiles", "settings?tab=audit": "Settings › Audit and usage",
  "settings?tab=usage": "Settings › Audit and usage", "settings?tab=import": "Settings › General",
  "settings?tab=diagnostics": "Settings › Other destinations" };

/** Each must load clean. */
export const LOAD = Object.keys(SHOWS);

/** Aliases: the same screen as another route, so parity does not screenshot them twice. */
const ALIASES = ["overview", "console"];

/** The screens whose pixels must not change unless a PR means to change Classic: every route but the aliases. */
export const PARITY = LOAD.filter((r) => !ALIASES.includes(r));

/** Pop-out windows: no navigation, no top bar. */
export const isBare = (route: string) => SHOWS[route] === "pop-out";

/** A file-name-safe name for a route: "settings?tab=audit" -> "settings-tab-audit". */
export const slug = (route: string) => route.replace(/[^A-Za-z0-9]+/g, "-").replace(/-$/, "");

/** What this branch adds to Classic on purpose, by route, as CSS selectors. Parity hides exactly these (display: none)
 *  and the rest of the screen must still match the base branch pixel for pixel; each must be on the page, so a stale
 *  entry fails. Anything listed here is not compared, so keep it to new elements and say why in the PR. Once the
 *  branch merges, its base has them too: the next branch starts this list empty. */
export const ADDED: Record<string, string[]> = {
  // Empty: CC-100 (6fd95c5) merged its Acceptance criteria section, so main has it. Its entry stayed here and hid the
  // section on every PR's head build but not on its base build, which made every parity run fail by 97 px (CC-124).
};

/** Not new, but different in the HQ preview by design, by route: the preview's screenshots are compared with the
 *  base branch's Classic ones, so a control that shows which interface is on cannot match. Permanent, unlike ADDED.
 *  Parity makes these invisible (visibility: hidden, so the layout is kept) on both sides, Classic and HQ alike. */
export const DIFFERS_IN_HQ: Record<string, string[]> = {
  // Settings › General › Interface has "HQ preview" selected in the preview, "Classic" in Classic.
  settings: ['[role="group"][aria-label="Interface"]'],
};

/** Screens whose parity check is skipped on purpose, for one ticket's intended pixel change. Each entry names exactly
 *  one route, one width, one interface and its themes, so nothing else loses its check. Remove the entry after the
 *  ticket merges: the next base build has the change, so parity compares it with itself again. */
export interface ParityException { route: string; width: number; ui: "classic" | "hq"; themes: readonly string[]; reason: string }

export const PARITY_EXCEPTIONS: readonly ParityException[] = [
  // CC-142: the Task Manager table fits at 1280, so its sideways scrollbar is gone on purpose.
  { route: "tasks", width: 1280, ui: "classic", themes: ["light", "dark"],
    reason: "CC-142 intended fix, Jay approved 2026-12-23; remove after merge" },
];

/** The exception covering this screen, or undefined. Exact match on all four, never a prefix. */
export const parityException = (route: string, width: number, ui: string, theme: string) =>
  PARITY_EXCEPTIONS.find((e) => e.route === route && e.width === width && e.ui === ui && e.themes.includes(theme));
