// QC (CC-122): the cards on screen, the fail note's limit, and Developer Unlock on each write. Synthetic cards only.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QC_NOTE_MAX, QcCards, canFail, cardState, noteLeft } from "../src/hq/pages/Qc";
import type { QcCard } from "../src/api/types";

const card = (o: Partial<QcCard> = {}): QcCard => ({
  key: "CC-1", title: "Synthetic card", version: "c061d90", link: "#/tasks/CC-1", changed: "", shippedAt: "20261204T020958Z",
  steps: "Open the page and press Pass", expected: "See the steps.", evidence: { userCheck: "no user check recorded", screenshots: [] },
  result: "open", note: "", closed: false, ...o,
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
    expect(cardState(card({ result: "fail", note: "x" })).label).toBe("Failed, sent to lead");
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
});
