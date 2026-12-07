/**
 * CC-107: the Task Room's "Ask the coordinator to start it" sends the lead one message. It says to start Claude in a
 * NEW herdr pane and name that agent, and that the lead never renames its own agent or pane (CC-103's brief wording).
 * The whole text is compared, so dropping or rewording either sentence fails here. The pane's other text is pinned
 * too: e2e never renders a Task Room, so these are the only proof that this pane did not otherwise change.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";

vi.mock("../src/workspace/Terminal", () => ({ TerminalView: ({ label }: { label: string }) => <div data-testid="term">{label}</div> }));

import { PaneBody } from "../src/workspace/Room";
import { app } from "../src/store/app";
import { setDevSession } from "../src/api/developer";
import { UnlockDialog, unlockDialogGone } from "../src/components/DevMode";
import React from "react";
import type { WorkspaceProject } from "../src/api/types";
import type { Room } from "../src/workspace/rooms";
import { state } from "./helpers";

const room = (key: string, project: string): Room => ({ id: `t:${key}`, kind: "task", project, key, slots: ["claude"], out: {}, where: "wall" });
const proj = (key: string, name = "Proj"): WorkspaceProject => ({ key, name, prefix: "XX", root: "/srv/x", exists: true, branch: "main", github: null,
  // The pane's own label for the lead: deliberately NOT the canonical name, so a build that prints it fails.
  coordinator: { id: "%9", name: "sv-064", status: "idle", cwd: null } });
const withLeads = (names: Record<string, string>) => {
  const s = state();
  s.coordinators = Object.fromEntries(Object.entries(names).map(([k, name]) => [k, { name, paneId: "%9", status: "idle", canonical: true }]));
  s.agents = [];
  app.store.patch({ state: s });
};
const msg = (KEY: string, lead: string) => `Start the Claude task session for ${KEY}. Start Claude in a new herdr pane, then name that new agent ` +
  `${KEY.toLowerCase()} (herdr agent rename <new pane> ${KEY.toLowerCase()}); Command Center's Task Room attaches to that name. ` +
  `The project lead (canonical name ${lead}) never renames its own agent or pane: Command Center finds it by its recorded session, ` +
  `then by that name. Then continue ${KEY} in that new session from its recorded work state (python -m ccd.pipeline_cli work ${KEY}).`;
const press = () => fireEvent.click(screen.getByRole("button", { name: /to start it$/ }));

let prompt: ReturnType<typeof vi.spyOn>;
let toast: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  setDevSession("s".repeat(43), 3600);
  prompt = vi.spyOn(app.api, "prompt").mockResolvedValue({ ok: true } as never);
  toast = vi.spyOn(app, "toast").mockImplementation(() => {});
});
afterEach(() => { cleanup(); unlockDialogGone(); setDevSession(null); vi.restoreAllMocks(); });

const ROWS: [string, string, string, string][] = [   // project, ticket, canonical lead name written out, text of the button's project
  ["samvision", "SV-071", "samvision", "SamVision"],
  ["gauzemate", "GM-012", "gauzemate", "GauzeMate"],
  ["mfe", "MFE-9", "mfe", "MFE"],
  ["gyst", "GYST-14", "gyst", "GYST"],
  ["commandcenter", "CC-107", "command-center", "Command Center"],
];

describe("the message the lead gets", () => {
  it.each(ROWS)("%s: the whole text, sent once, to the lead's pane", async (key, ticket, lead, name) => {
    withLeads({ [key]: lead });
    render(<PaneBody room={room(ticket, key)} tool="claude" proj={proj(key, name)} active />);
    press();
    await waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
    expect(prompt.mock.calls[0]).toEqual(["%9", msg(ticket, lead)]);
    await screen.findByRole("button", { name: "Asked the coordinator" });
  });

  it("uses the canonical name from state, whatever it is, and not the pane's own label", async () => {
    withLeads({ gyst: "lead-x" });
    render(<PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={proj("gyst")} active />);
    press();
    await waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
    expect(prompt.mock.calls[0][1]).toContain("(canonical name lead-x)");
    expect(prompt.mock.calls[0][1]).not.toContain("sv-064");
  });

  it("says to start in a new pane and rename the new agent, never a pane 'named' after the key", async () => {
    withLeads({ samvision: "samvision" });
    render(<PaneBody room={room("CC-107", "samvision")} tool="claude" proj={proj("samvision")} active />);
    press();
    await waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
    const t = prompt.mock.calls[0][1] as string;
    expect(t).toContain("in a new herdr pane, then name that new agent");
    expect(t).toContain("(herdr agent rename <new pane> cc-107)");
    expect(t).toContain("never renames its own agent or pane");
    expect(t).not.toContain("pane rename");
    expect(t).not.toContain("a herdr pane named");
  });
});

describe("fails closed when the lead's name is not known", () => {
  const refuses = async () => {
    press();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("The Proj coordinator's name is not known yet; try again in a moment", "bad"));
    expect(prompt).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /to start it$/ })).toBeEnabled();
  };
  it("no state yet", async () => {
    app.store.patch({ state: null });
    render(<PaneBody room={room("CC-107", "gyst")} tool="claude" proj={proj("gyst")} active />);
    await refuses();
  });
  it("an older ccd with no coordinators map still renders the pane", async () => {
    const s = state(); (s as unknown as Record<string, unknown>).coordinators = undefined; s.agents = [];
    app.store.patch({ state: s });
    render(<PaneBody room={room("CC-107", "gyst")} tool="claude" proj={proj("gyst")} active />);
    await refuses();
  });
  it("this project is missing from the map (no key or command-center fallback)", async () => {
    withLeads({ samvision: "samvision" });
    render(<PaneBody room={room("CC-107", "commandcenter")} tool="claude" proj={proj("commandcenter")} active />);
    await refuses();
  });
  it("an empty name", async () => {
    withLeads({ gyst: "" });
    render(<PaneBody room={room("CC-107", "gyst")} tool="claude" proj={proj("gyst")} active />);
    await refuses();
  });
});

describe("Developer Mode", () => {
  // The dialog is mounted as the shell mounts it: its own `cc:dev-unlock` listener opens it, and the unlock runs the
  // pressed action from the dialog, with no second press (scope-editor.test.tsx does the same).
  function Host() {
    const [open, setOpen] = React.useState(false);
    React.useEffect(() => {
      const on = () => setOpen(true);
      window.addEventListener("cc:dev-unlock", on);
      return () => window.removeEventListener("cc:dev-unlock", on);
    }, []);
    return open ? <UnlockDialog onClose={() => setOpen(false)} /> : null;
  }
  it("locked: the press waits for unlock in the dialog, then sends once with the name read at that time", async () => {
    setDevSession(null);
    withLeads({});                                    // no lead name yet when the press happens
    vi.spyOn(app.api, "developerStatus").mockResolvedValue({ active: false, expiresIn: null, tokenFile: null } as never);
    vi.spyOn(app.api, "unlock").mockResolvedValue({ ok: true, session: "s".repeat(43), expiresIn: 3600 } as never);
    render(<><Host /><PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={proj("gyst")} active /></>);
    press();
    expect(prompt).not.toHaveBeenCalled();
    act(() => withLeads({ gyst: "gyst" }));           // the name arrives while the dialog is open
    fireEvent.change(await screen.findByLabelText("Developer token"), { target: { value: "k".repeat(43) } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));  // the dialog runs the pressed action
    await waitFor(() => expect(prompt).toHaveBeenCalledTimes(1));
    expect(prompt.mock.calls[0][1]).toBe(msg("GYST-14", "gyst"));
  });
});

describe("what the pane showed before is unchanged", () => {
  it("button and empty-state text", () => {
    withLeads({ gyst: "gyst" });
    render(<PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={proj("gyst")} active />);
    expect(screen.getByText("NO TASK SESSION")).toBeInTheDocument();
    expect(screen.getByText("No Claude task session for GYST-14 is running (it would be named gyst-14). Command Center never starts one itself.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask sv-064 to start it" })).toBeEnabled();
  });
  it("no lead running: the old toast, nothing sent", async () => {
    withLeads({ gyst: "gyst" });
    const p = { ...proj("gyst", "GYST"), coordinator: { id: null, name: null, status: null, cwd: null } };
    render(<PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={p} active />);
    expect(screen.getByRole("button", { name: "Ask the coordinator to start it" })).toBeInTheDocument();
    press();
    expect(toast).toHaveBeenCalledWith("GYST has no coordinator running", "bad");
    expect(prompt).not.toHaveBeenCalled();
  });
  it("success toast, and a failed send leaves the button enabled", async () => {
    withLeads({ gyst: "gyst" });
    prompt.mockRejectedValueOnce(new Error("nope"));
    render(<PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={proj("gyst")} active />);
    press();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("nope", "bad"));
    expect(screen.getByRole("button", { name: /to start it$/ })).toBeEnabled();
    press();
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Asked sv-064 to start gyst-14", "ok"));
    expect(screen.getByRole("button", { name: "Asked the coordinator" })).toBeDisabled();
  });
  it("several sessions: no button", () => {
    const s = state();
    s.coordinators = { gyst: { name: "gyst", paneId: "%9", status: "idle", canonical: true } };
    const a = { ...s.agents[0], agent: "claude", live: true, agent_name: "gyst-14", label: null };
    s.agents = [{ ...a, id: "%1" }, { ...a, id: "%2" }] as never;
    app.store.patch({ state: s });
    render(<PaneBody room={room("GYST-14", "gyst")} tool="claude" proj={proj("gyst")} active />);
    expect(screen.getByText("SEVERAL SESSIONS")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /to start it/ })).toBeNull();
  });
});
