// CC-092: ccd's own question message in Messages has an Answer button; Answer binds the next send to that message
// (replyTo), Cancel unbinds it, and an ordinary message has no button. The server decides what counts (test_chat.py);
// this checks what the browser sends.
import { test, expect, open, problems, NOW } from "./fixture";

test.use({ ui: "hq" });

const S = Math.floor(NOW / 1000);
const lead = { name: "samvision", state: "ready", status: "idle", running: true, idle: true, paused: false };
const conv = (id: string, name: string, kind: "cto" | "project") => ({ id, name, kind, lead: { ...lead, name: id }, unread: 0, waiting: 0, last: null, nudges: { count: 0, lastAt: null } });
const row = (id: number, side: "jay" | "lead", author: string, text: string, ref: string | null = null) => ({ id, conversation: "samvision", side, author,
  text, via: "cli", ref, replyTo: null, at: S - 600 + id, seenAt: S - 500, files: [] });
const MSGS = [
  row(1, "lead", "agent:lead-samvision", "Nothing is blocked."),
  row(2, "lead", "ccd", "CommandCenter: SV-009 has 1 open question, written by an agent. Reply to this message to answer.\nPick one\n   1. wide\n   2. narrow", "questions:SV-009"),
];

test("Answer on ccd's question message sends replyTo that message; Cancel clears it; other rows have no button", async ({ page, watch }) => {
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/chat", (r) => r.fulfill({ json: { canStart: false, unread: 0, limits: { text: 16000, fileBytes: 20971520, filesPerMessage: 10 },
    conversations: [conv("cto", "CTO", "cto"), conv("samvision", "SamVision", "project")] } }));
  await page.route("**/api/chat/samvision", (r) => r.fulfill({ json: { conversation: "samvision", messages: MSGS, lead } }));
  await page.route("**/api/chat/samvision/messages", async (r) => {
    sent.push(r.request().postDataJSON());
    await r.fulfill({ json: { ok: true, delivery: "handled", message: { ...row(3, "jay", "jay", "2"), via: "app", replyTo: 2 } } });
  });
  await open(page, "messages?c=samvision");
  const log = page.getByRole("region", { name: "Conversation with the SamVision lead" }).getByRole("log");
  await expect(log.locator(".hq-msg")).toHaveCount(2);
  await expect(log.getByRole("button", { name: /^Answer / })).toHaveCount(1);
  await expect(log.locator(".hq-msg-from")).toHaveText("CommandCenter");

  const box = page.getByRole("textbox", { name: /^Message / });
  await log.getByRole("button", { name: "Answer SV-009's questions" }).click();
  await expect(page.locator(".hq-chat-answering")).toContainText("SV-009");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.locator(".hq-chat-answering")).toHaveCount(0);
  await box.fill("not bound");
  await page.getByRole("button", { name: "Send" }).click();
  await expect.poll(() => sent.length).toBe(1);
  expect(sent[0].replyTo).toBeUndefined();

  await log.getByRole("button", { name: "Answer SV-009's questions" }).click();
  await box.fill("2");
  await page.getByRole("button", { name: "Send" }).click();
  await expect.poll(() => sent.length).toBe(2);
  expect(sent[1]).toMatchObject({ text: "2", replyTo: 2 });
  await expect(page.locator(".hq-chat-answering")).toHaveCount(0);
  expect(await problems(page, watch)).toEqual([]);
});
