/** CC-140: the Deployment section shows release receipts (build id, UTC release time) apart from the deploy request. */
import { render, screen } from "@testing-library/react";
import { DeploymentSection } from "../src/workspace/Dossier";

const R1 = { sha: "a".repeat(40), build: "20261211T031508Z-e0900b3", releasedAt: "2026-12-11T03:18:00Z", liveNow: true };
const R2 = { sha: "b".repeat(40), build: "20261212T040000Z-f1a2b3c", releasedAt: "2026-12-12T04:00:00Z", liveNow: true };

describe("DeploymentSection", () => {
  it("a receipt-only ticket shows the build and UTC time, never 'waiting for you' or 'Live in build'", () => {
    const { container } = render(<DeploymentSection work={{ deploy: null, liveReleases: [R1] }} />);
    expect(screen.getByText("Deployment")).toBeTruthy();
    expect(container.textContent).toContain("Shipped in build 20261211T031508Z-e0900b3, released 2026-12-11 03:18:00 UTC");
    expect(container.textContent).not.toContain("waiting for you");
    expect(container.textContent).not.toContain("Live in build");
    expect(container.textContent).not.toContain("Not in the live build now");
  });
  it("liveNow false says it is not in the live build now; null says nothing", () => {
    const { container, rerender } = render(<DeploymentSection work={{ liveReleases: [{ ...R1, liveNow: false }] }} />);
    expect(container.textContent).toContain("Not in the live build now");
    rerender(<DeploymentSection work={{ liveReleases: [{ ...R1, liveNow: null }] }} />);
    expect(container.textContent).not.toContain("Not in the live build now");
  });
  it("a deploy request and receipts show both", () => {
    const { container } = render(<DeploymentSection work={{ deploy: { env: "live", approvedAt: null, result: null }, liveReleases: [R1] }} />);
    expect(container.textContent).toContain("live · waiting for you");
    expect(container.textContent).toContain("Shipped in build 20261211T031508Z-e0900b3");
  });
  it("a reopened ticket has the newest as headline and the older listed", () => {
    const { container } = render(<DeploymentSection work={{ liveReleases: [R2, R1] }} />);
    const ps = container.querySelectorAll("p.dossier-p");
    expect(ps[0].textContent).toContain("20261212T040000Z-f1a2b3c");
    expect(container.querySelector("li")!.textContent).toContain("20261211T031508Z-e0900b3");
  });
  it("each receipt names its merge, and a newer merge without a receipt is not shown as shipped", () => {
    const newest = "c".repeat(40);
    const { container } = render(<DeploymentSection work={{ liveReleases: [R1], merge: { sha: newest } }} />);
    expect(container.textContent).toContain("No release record for the latest merge ccccccc yet");
    expect(container.textContent).toContain("merge aaaaaaa");
    const ps = container.querySelectorAll("p.dossier-p");
    expect(ps[0].textContent).toContain("No release record for the latest merge ccccccc yet");     // above the older receipts
    expect(ps[1].textContent).toContain("Shipped in build 20261211T031508Z-e0900b3");
  });
  it("no 'not in a release yet' line when the latest merge has a receipt or there is no merge", () => {
    const a = render(<DeploymentSection work={{ liveReleases: [R1], merge: { sha: R1.sha } }} />);
    expect(a.container.textContent).not.toContain("not in a release yet");
    a.unmount();
    const b = render(<DeploymentSection work={{ liveReleases: [R1], merge: null }} />);
    expect(b.container.textContent).not.toContain("not in a release yet");
  });
  it("neither deploy nor receipts shows nothing", () => {
    const { container } = render(<DeploymentSection work={{ deploy: null, liveReleases: [] }} />);
    expect(container.textContent).toBe("");
  });
});
