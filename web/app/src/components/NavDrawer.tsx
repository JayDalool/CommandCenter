import { createContext, useContext } from "react";

// CC-135: Classic's rail is a drawer on a phone. Only Classic's shell provides this context, so the button below
// renders nothing under the HQ preview, including the Classic Dashboard that HQ shows inside its own frame.
export type NavDrawer = { open: boolean; toggle: () => void };
export const NavDrawerContext = createContext<NavDrawer | null>(null);
export const RAIL_ID = "classic-rail";

/** "Open navigation": shown by phone.css at 760px and below only; hidden everywhere else. */
export function NavButton() {
  const nav = useContext(NavDrawerContext);
  if (!nav) return null;
  return <button type="button" className="btn is-quiet is-sm nav-btn" data-nav-button aria-expanded={nav.open}
    aria-controls={RAIL_ID} onClick={nav.toggle}>
    <span aria-hidden>☰</span><span className="sr">{nav.open ? "Close navigation" : "Open navigation"}</span></button>;
}
