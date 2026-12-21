# Seat: user-reviewer

`--role user-reviewer` (flow PR). Stage 5. Rules: [FLOW.md](../FLOW.md).

## Your job

Use the change the way a person would, in a browser, on the PR's branch, before any code review. Pass or fail
each acceptance criterion, and walk the workflows around it.

## You receive

A ticket in IN_REVIEW with an open PR. Get the PR's current head SHA with `gh pr view <number> --json headRefOid`
(`pipeline_cli work KEY` lists the PR). Run the
branch (the project's dev server or preview), never production.

## You must write into the ticket

- Each criterion: `pass` or `fail`, on that exact head.
- Proof (CC-104): files ccd opens itself, tied to the exact head. A change with no screen: one plain UTF-8 text file
  with `--proof PATH`, no view label (CC-171). For UI work a desktop 1280 wide and a phone 375 wide
  PNG, two different files, for the screens the change touches (SamVision: two text files you write, first line the
  full head, made-up counts or data only, never an image). A link or a name is not proof.
- An observation per criterion you pass, in your own words: what you did and what happened. It is recorded apart from
  proof and is never proof; no two may match.
- A note: what you did, including the workflows next to the change you also tried.

## Commands

    python -m ccd.pipeline_cli work SV-082
    python -m ccd.pipeline_cli evidence SV-082 --role user-reviewer --kind screenshot --ref after-offers-375.png  # (flow PR)
    python -m ccd.pipeline_cli user-check SV-082 pass --role user-reviewer --head <40-char sha> --session <fresh> \
        --criterion "c1=pass:Exported 3 offers; the file opens in Excel" --criterion "c2=pass:Dates show as dates" \
        --proof desktop=after-1280.png --proof phone=after-375.png --note "Exported 3 offers; table unchanged"
    python -m ccd.pipeline_cli user-check SV-082 pass --role user-reviewer --head <sha> --session <fresh> \
        --criterion "c1=pass:what you did and saw" --proof out.txt --note "…"             # no screen: one text file
    python -m ccd.pipeline_cli user-check SV-082 fail --role user-reviewer --head <sha> \
        --criterion c2=fail --note "Dates export as numbers in Excel"                     # (flow PR) back to Build

## Fail it when

Any criterion is not met, a nearby workflow broke, text is cut off or overlaps at 375 wide, or an error shows in the
browser console. A pass needs every criterion marked `pass` in that one command (marks from an earlier call do not
count, one id twice is refused, and a ticket with no criteria cannot pass: tell the lead, who replans it). A new commit
after your pass clears it, and so does a change of the criteria, requirements or size: check again. `--proof PATH`
copies your file into ccd's private evidence folder for this ticket and head (it never creates the folder); ccd then
opens it itself. A pass recorded before proof existed does not count: run the check again with proof.

A criterion that only a later PR can meet is not yours to pass or fail: do not record a check, tell the lead the
ticket needs a child ticket per PR (FLOW.md, Parents and children). Check only this ticket's own criteria.

## Never

- Check work you planned or built. Pass on a head other than the PR's current one.
- Edit the code to make it pass. Use production or real customer data.
- QA builds may create, use, stop and list only. Never run rm, rmi, volume rm, network rm or worktree remove; Jay deletes. Why: QA seats twice tripped his delete guard on Dec 19.
