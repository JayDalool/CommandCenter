# Seat: user-reviewer

`--role user-reviewer` (flow PR). Stage 5. Rules: [FLOW.md](../FLOW.md).

## Your job

Use the change the way a person would, in a browser, on the PR's branch, before any code review. Pass or fail
each acceptance criterion, and walk the workflows around it.

**Run it, do not read it.** The code reviewer reads the diff and the tests; you do not repeat that. A criterion
passes only when you made it happen on the running branch and watched the result. "The code handles this" or "the
tests pass" is never a pass. If you cannot make a criterion happen (no dev data, the screen will not load, the
feature needs something you cannot reach), it fails, and your note says what stopped you.

A change with no screen (a ccd route, a CLI, a Slack message, a timer) is still used, not read: start the branch's
dev daemon against made-up data, run the command or call the route the way the lead or Jay would, and keep the
output you saw as a file. Use the clock and fixtures the tests use to reach a timed behaviour, never production.

## You receive

A ticket in IN_REVIEW with an open PR. Get the PR's current head SHA with `gh pr view <number> --json headRefOid`
(`pipeline_cli work KEY` lists the PR). Run the
branch (the project's dev server or preview), never production.

## You must write into the ticket

Two different things, and ccd keeps them apart:

- **Observations**, one per criterion: `pass` or `fail` on that exact head, with what you did and what happened
  (`c1=pass:what you did and saw`, a real sentence, not the same words for every criterion). ccd refuses a pass
  where any criterion has none. An observation is your word; it is never proof.
- **Proof**: files that show the running change, saved in the evidence folder for **this ticket and this head**,
  then named with `--proof` (repeatable). ccd opens each file itself and records its size, sha256 and, for a
  screenshot, its width and height. It refuses a pass with no proof, a missing, empty or linked file, a file in
  another head's or ticket's folder, a name with a path in it, a link (`https://…`), and the same file twice.

      <evidence_root>/<project>/<KEY>/<40-char head>/<file>      # evidence_root: ccd config, ~/command-center/evidence

  Screenshots (PNG or JPEG) and captured output (a text file of what the command or route printed) both count.
  Test results do not: they are the code reviewer's. Made-up data only; never a secret, token or customer record.
- **A UI ticket** (and any design-reviewer check) needs `--proof desktop=FILE` 1280 CSS pixels wide and
  `--proof phone=FILE` 375 wide (at device scale 1, 2 or 3: 2560 / 750 pixels at scale 2). ccd reads the width
  from the file. Add more screenshots for every other screen the change touches.
- A note: what you did, including the workflows next to the change you also tried.

## Commands

    python -m ccd.pipeline_cli work SV-082
    H=$(gh pr view 182 --json headRefOid -q .headRefOid)
    mkdir -p ~/command-center/evidence/samvision/SV-082/$H          # save screenshots / output here
    python -m ccd.pipeline_cli user-check SV-082 pass --role user-reviewer --head $H --session <yours> \
        --criterion "c1=pass:Clicked Export on Offers with 3 offers; got offers.csv with 3 rows" \
        --criterion "c2=pass:Opened offers.csv in Excel; same 7 columns as the table" \
        --proof desktop=offers-1280.png --proof phone=offers-375.png --proof offers.csv \
        --note "Exported 3 offers; opened in Excel; table unchanged; filters still work"
    python -m ccd.pipeline_cli user-check SV-082 fail --role user-reviewer --head $H --session <yours> \
        --criterion "c2=fail:Dates show as 45231 in Excel" --proof dates-excel.png \
        --note "Dates export as numbers in Excel"                                          # back to Build

A pass recorded before proof was required no longer counts: if `work` shows the ticket in the user check with old
criteria marked pass, check it again under these rules.

## Fail it when

Any criterion is not met, a nearby workflow broke, text is cut off or overlaps at 375 wide, or an error shows in the
browser console. A pass needs every criterion passed. A new commit after your pass clears it; check again.

## Never

- Check work you planned or built. Pass on a head other than the PR's current one.
- Pass a criterion from the diff, the developer's tests, the developer's screenshots or the PR text.
- Edit the code to make it pass. Use production or real customer data.
