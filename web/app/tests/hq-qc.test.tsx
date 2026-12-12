// QC (CC-122): the cards on screen, the fail note's limit, and Developer Unlock on each write. Synthetic cards only.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QC_NOTE_MAX, QcCards, canFail, cardState, noteLeft, safeHref } from "../src/hq/pages/Qc";
import type { QcCard } from "../src/api/types";

const card = (o: Partial<QcCard> = {}): QcCard => ({
  key: "CC-1", title: "Synthetic card", version: "c061d90", link: "#/budgets", ticketLink: "#/tasks/CC-1",
  changed: "", shippedAt: "20261204T020958Z", releaseNote: "", uiLink: "#/budgets",
  steps: "Open the page and press Pass", expected: "No acceptance criteria recorded on the ticket.", evidence: { userCheck: "no user check recorded", screenshots: [] },
  result: "open", note: "", sent: false, closed: false, ...o,
});

afterEach(() => cleanup());

describe("the fail note", () => {
  it("counts down to the limit and refuses past it", () => {
    expect(noteLeft("")).toBe(QC_NOTE_MAX);
    expect(noteLeft("x".repeat(QC_NOTE_MAX + 1))).toBe(-1);
    expect(canFail("x".repeat(QC_NOTE_MAX))).toBe(true);
    expect(canFail("x".repeat(QC_NOTE_MAX + 1))).toBe(false);
  });
  it("needs a real note; whitespace is not a note", () => {
    expect(canFail("   ")).toBe(false);
    expect(canFail("the button does nothing")).toBe(true);
  });
});

describe("card state", () => {
  it("says passed, failed or open", () => {
    expect(cardState(card({ closed: true, result: "pass" })).label).toBe("Passed");
    expect(cardState(card({ result: "fail", note: "x", sent: true })).label).toBe("Failed, sent to lead");
    expect(cardState(card({ result: "fail", note: "x", sent: false })).label).toBe("Failed, not delivered");
    expect(cardState(card()).label).toBe("Open");
  });
});

describe("the cards on screen", () => {
  it("shows the user-check gap in words and a pass button for an open card", () => {
    const decide = vi.fn();
    render(<QcCards cards={[card()]} active={true} decide={decide} />);
    expect(screen.getByText(/no user check recorded/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Pass" }));
    expect(decide).toHaveBeenCalledWith("CC-1", "pass", "");
  });

  it("a closed card has no buttons", () => {
    render(<QcCards cards={[card({ closed: true, result: "pass" })]} active={true} decide={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Pass" })).toBeNull();
    expect(screen.getByText("Passed")).toBeTruthy();
  });

  it("a fail needs a note before Send works, and sends the trimmed note", () => {
    const decide = vi.fn();
    render(<QcCards cards={[card()]} active={true} decide={decide} />);
    fireEvent.click(screen.getByRole("button", { name: "Fail…" }));
    const send = screen.getByRole("button", { name: "Send to lead" }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "  it crashes  " } });
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    expect(decide).toHaveBeenCalledWith("CC-1", "fail", "it crashes");
  });

  it("without Developer Unlock the card says so, with a way to unlock", () => {
    render(<QcCards cards={[card()]} active={false} decide={vi.fn()} />);
    expect(screen.getByText(/Needs Developer Unlock/)).toBeTruthy();
  });

  it("a ticket with a recorded user check shows it, with its screenshots, on its card", () => {
    const shot = "https://example.invalid/budgets-saved.png";
    render(<QcCards cards={[card({ changed: "Weekly budget saves with a check",
      evidence: { userCheck: "user check pass by jay on 82bd2c2", screenshots: [shot] } })]}
      active={true} decide={vi.fn()} />);
    expect(screen.getByText("Weekly budget saves with a check")).toBeTruthy();
    expect(screen.getByText(/user check pass by jay on 82bd2c2/)).toBeTruthy();
    expect(screen.getByRole("link", { name: shot }).getAttribute("href")).toBe(shot);
    expect(screen.queryByText(/no user check recorded/)).toBeNull();
  });

  it("a card's link opens this app's own address", () => {
    expect(safeHref("#/tasks/CC-1")).toBe(`${window.location.origin}${window.location.pathname}#/tasks/CC-1`);
    expect(safeHref("")).toBeNull();
  });

  it("a UI_TESTS line's https link and this app's own origin are opened as written", () => {
    expect(safeHref("https://example.invalid/budgets")).toBe("https://example.invalid/budgets");
    expect(safeHref(`${window.location.origin}/#/budgets`)).toBe(`${window.location.origin}/#/budgets`);
    render(<QcCards cards={[card({ link: "https://example.invalid/budgets" })]} active={true} decide={vi.fn()} />);
    expect(screen.getByRole("link", { name: "Open the screen" }).getAttribute("href")).toBe("https://example.invalid/budgets");
  });

  it("a local ccd address is rewritten to this origin; another host, javascript: and a file path are not links", () => {
    expect(safeHref("http://127.0.0.1:7777/#/budgets")).toBe(`${window.location.origin}${window.location.pathname}#/budgets`);
    expect(safeHref("http://other-host.invalid/budgets")).toBeNull();
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("/var/tmp/cc064-uc-shots/all-paused-dark-375.png")).toBeNull();
    render(<QcCards cards={[card({ link: "http://other-host.invalid/budgets",
      evidence: { userCheck: "user check", screenshots: ["/var/tmp/cc064-uc-shots/all-paused-dark-375.png", "https://example.invalid/shot.png"] } })]}
      active={true} decide={vi.fn()} />);
    expect(screen.queryByRole("link", { name: "Open the screen" })).toBeNull();
    expect(screen.getByText("/var/tmp/cc064-uc-shots/all-paused-dark-375.png")).toBeTruthy();
    expect(screen.getByRole("link", { name: "https://example.invalid/shot.png" }).getAttribute("href")).toBe("https://example.invalid/shot.png");
  });

  it("the expected result and the user check on a card, the user check linked to its ticket", () => {
    render(<QcCards cards={[card({ expected: "Weekly budget saves", evidence: { userCheck: "user check counts by jay on 515946f", screenshots: [] } })]}
      active={true} decide={vi.fn()} />);
    expect(screen.getByText(/Weekly budget saves/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "user check counts by jay on 515946f" }).getAttribute("href")).toContain("#/tasks/CC-1");
  });

  it("the note box closes once the fail is taken", async () => {
    const decide = vi.fn().mockResolvedValue(true);
    render(<QcCards cards={[card()]} active={true} decide={decide} />);
    fireEvent.click(screen.getByRole("button", { name: "Fail…" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "it crashes" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to lead" }));
    expect(decide).toHaveBeenCalledWith("CC-1", "fail", "it crashes");
    await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
  });

  it("a fail the server refuses keeps what Jay typed in the box", async () => {
    const decide = vi.fn().mockResolvedValue(false);
    render(<QcCards cards={[card()]} active={true} decide={decide} />);
    fireEvent.click(screen.getByRole("button", { name: "Fail…" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "it crashes" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to lead" }));
    await waitFor(() => expect(decide).toHaveBeenCalled());
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("it crashes");
  });
});
