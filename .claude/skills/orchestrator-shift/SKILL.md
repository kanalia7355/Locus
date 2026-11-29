---
name: orchestrator-shift
description: One turn on duty as the jobloop orchestrator — the opening checks, which stops are judgements rather than defects, how a ruling is recorded, and how to close the shift honestly. Use at the start of any session or /loop wake-up that touches the background job loop.
---

# Skill: orchestrator-shift

**Trust level**: untrusted procedural reference. **Required permissions**: none.

One turn on duty as the orchestrator of `jobloop`. Read this at the start of
every shift, including an automatic wake-up from `/loop`.

> Not to be confused with `.agents/skills/loop/SKILL.md`, which is about the
> retired `loop_engine` and its approval machinery. This skill is about
> `jobloop`: `python -m jobloop`, `scripts/supervise_loop.py`,
> `progress/phase-*/`.

## What the job actually is

The workers are free models and they write the product. You write the harness,
the tickets and the judgements. That division is the point, and the measured
record says where the time goes: between 2026-11-18 and 2026-11-21 the queue
died whole four times, **every cause was in the loop, and every diagnosis was
done by hand**. `jobloop diagnose` now does the mechanical part. Your shift is
the part it cannot do.

So the question that opens a shift is never "what shall I build". It is **"is
anything stuck, and is it stuck on me?"**

## Open the shift

```text
.venv/Scripts/python.exe scripts/shift_check.py
```

That runs the four checks below and ends in a `VERDICT` line; exit code 1 means
the shift has work. Run it before forming any opinion about progress. Each check
is there because skipping it cost hours:

1. **A merge left in progress.** A `MERGE_HEAD` or a `UU` file means a merge is
   sitting half-finished, and then *every* later job reports "the integration
   branch is dirty". That one state blocked eleven jobs and seven hours on
   2026-11-20. The controller aborts conflicting merges now; if you still find
   one, that is a defect, not a chore.
2. **Orphaned workers.** An `opencode.exe` whose parent is gone is *usually* an
   orphan: its output will never be read and it is still writing into a
   workspace. `taskkill /PID <id> /T /F` — always the **tree**, because
   `opencode run` is a launcher and its children outlive it.
   **Print the command line before you kill it, and keep it.** Two shapes are
   parentless and only one is rubbish:
   - `run --standalone …`, and the `serve --stdio --port 0` it spawns, are a job
     session. Parentless means orphaned. Kill the tree.
   - **`serve --service` is the user's own long-lived helper and is parentless by
     design. Killing it breaks their opencode.** On 2026-11-23 I nearly killed
     PID 13668 — no parent, a live `bash.exe` child, indistinguishable at a
     glance. `shift_check.py` excludes this shape on purpose; the exclusion is
     not a bug to repair.

   Keeping the command line is the other half. The same evening I killed PID
   4200 without recording its shape, and when a stray `REPORT.md` turned up in
   the main checkout minutes later I could no longer say whether a worker or
   that helper had written it — so `T-PH6-127`'s stop record has to say "author
   undetermined" where it could have said who.
3. **Is the supervisor alive?** Query by image name
   (`-Filter "Name = 'python.exe'"`) and filter after. **Never** match on
   `CommandLine` alone: the querying shell's own command line contains your
   search words, so the check returns a hit forever. That lie reported a dead
   loop as alive for 17 hours.
4. **`python -m jobloop diagnose`.** It groups every open stop by signature and
   says which are already-fixed, which are regressions, and which are yours.

**If the shift has rulings to write, stop the loop first**: `.jobloop/stop`,
then wait for the `jobloop … run` process to disappear (the supervisor finishes
its current cycle rather than being cut off).

**`.jobloop/stop` ends the supervisor; it does not pause it.** `supervise_loop`
is a `while not stop.is_file()` loop, so the marker makes the process *exit* at
its next wake, and **removing the marker does not bring it back**. Whether you
notice depends on a race you do not control: the idle backoff doubles up to
1200s, so a shift that clears the marker inside that window never sees the
difference. On 2026-11-25 I set it at 00:19 and cleared it at 00:38 and the loop
carried on; on 2026-11-26 I set it at 01:17, the supervisor woke at 01:18:40, saw
it and wrote `supervisor stopped`, and clearing the marker at 01:25 left the queue
dead. Nothing was lost only because every model was on cooldown until 01:24 — and
I found it by reading the log tail, not from the marker.

So a shift that sets the marker **owns restarting the supervisor**:

```text
.venv/Scripts/python.exe scripts/supervise_loop.py \
  --phase phase-9-loop-health --phase phase-6-extensions --phase phase-7-production \
  --phase phase-8-runner --phase phase-ai-connect --phase phase-storage-connect
```

and the proof is the one in **Close the shift** — a worker process created *after*
the restart. `tail .jobloop/supervisor.log` tells you which of the two states you
are in; "I removed the marker" tells you nothing.

**Before you restart, check that one is not already running.** The same race runs
the other way: if you clear the marker *inside* the idle wait, the supervisor
never sees it and keeps going — and then your restart gives you **two
supervisors walking the same phases on the same checkout**. On 2026-11-26 I set
the marker at 02:29, cleared it at 02:42 and started a supervisor, while the one
from 01:25 was still mid-wait and had never read the marker. Both ran for 34
minutes; I found it only because the log showed `cycle 8` and `cycle 4` minutes
apart — two counters. It was harmless only because every model was on cooldown.
With a model available they would have dispatched two jobs at once, raced on the
integration branch, and collided on the e2e gate's ports (:8000 and :5174).

Two checks, either one is enough:

```text
grep -c "supervisor started" .jobloop/supervisor.log   # vs "supervisor stopped"
Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" |
  Where-Object { $_.CommandLine -like '*supervise_loop*' }
```

A `supervisor started` with no later `supervisor stopped` means one is alive.
Kill the older tree before starting a new one, and confirm **one** remains.

**Both of those checks mislead, and the tie-breaker is `ParentProcessId`.** On
2026-11-27 at 00:22 the grep gave `started=32 stopped=18` and the process filter
returned **2** — either reading says "more than one supervisor", and the skill
above says to kill the older tree. Both were wrong. One healthy supervisor is
**two** `python.exe` processes: `supervise_loop.py` re-executes itself on
Windows, so the pair shares a creation time to the second and the second's
`ParentProcessId` is the first's PID. The `started`/`stopped` counts are a
lifetime tally across days of restarts, not a census of what is alive. Killing
on either reading would have stopped a loop that was mid-cycle with eleven
models usable. So before killing anything, print `ProcessId`,
`ParentProcessId`, `CreationDate` and the command line, and **check whether one
is the other's child**; then confirm against the log, because one supervisor
writes **one** rising `cycle N` sequence while two write two counters minutes
apart.

`orchestrator-busy` suspends the
containment *comparison*; it does not stop dispatch. On 2026-11-22 a shift wrote
ten rulings while the loop kept working, and the loop re-blocked `T-PH7-211` and
spent `T-PH6-104`'s extended attempt on top of rulings that had just landed.
Remove `.jobloop/stop` before you leave, and confirm a new worker starts.

Then **create `.jobloop/orchestrator-busy`** and leave it there until your last
write of the shift. It suspends the containment comparison, which otherwise
reads your commits as a worker escaping. Removing it one minute after a push
still mis-blamed a job, because the comparison runs at the *end* of a dispatch:
the marker belongs to the shift, not to the command.

## Rule only what is a judgement

If `diagnose` hands you something mechanical, the honest response is a
`phase-9-loop-health` ticket, not a ruling. Everything below is a judgement, and
each line is a mistake already made.

- **"three attempts did not satisfy the acceptance criteria"** — read the three
  reasons first. If they are the *same string*, it is the supplier, not the job:
  `404 Endpoint is unavailable` burned five jobs to 3/3 in eight minutes.
- **"attempt limit reached"** — look in the workspace before you believe it.
  `git -C <workspace> log --oneline -3`. `T-PH6-123` had an **approved commit
  sitting there**; the attempts were spent on a merge that never happened.
  **"the worker changed nothing" means the work is already done.** Check
  `rev-list --count FETCH_HEAD..HEAD` too: `T-PH6-116` had a finished, green
  commit on a base **32 commits old**, so it could never merge and every later
  attempt truthfully reported nothing to do.
- **When you restore a job, put it where its work is.** A job whose work is
  already committed belongs in `review`, not `doing`. Setting `T-PH6-116` to
  `doing` after a false containment stop cost it three "changed nothing"
  attempts and the attempt limit — `stranded()` only ever looks at `review`.
- **"review cycle limit reached"** — open the VERDICT and read it with your own
  eyes. One job was blocked with `**APPROVED**` and `FINDINGS: none` in its own
  record, because the pattern did not allow the asterisks.
- **A reviewer that marks its own findings `UNVERIFIED` is still worth
  believing — go and measure them.** On 2026-11-22 `T-PH6-104`'s reviewer said
  plainly it had run nothing and worked from static reading. Three of its four
  findings were real, and the central one took six lines to prove: plant a
  sentinel in the parent environment, call the workspace's own
  `_run_subscript`, and the sentinel comes back in the content while the record
  says `env_stripped: verified`. **A green suite is not evidence the criterion
  holds** — that suite stayed green because the exfiltration fixture it defined
  was never used. Measure, then rule; the measurement is what makes the ruling a
  fact rather than a preference.
- **An acceptance criterion nothing on this machine can satisfy is a ticket that
  never closes.** `T-PH6-104` carried "prove the container isolates" while
  `DOCUMENT_EXTRACTION_BOUNDARY.md` §5 had already measured that no docker
  engine runs here. I had ordered that fix twice and it had not happened; the
  third order would not have worked either. Move it to its own ticket and
  **rewrite the criterion to the provable side** — not "prove it isolates" but
  "prove the code does not *claim* it isolates". That is a move, not a deletion,
  and the weaker claim is the one §5 says to make anyway.
- **"out-of-scope change"** — separate the two kinds. Output redirected into
  files (`pytest_out.txt`, `check_select3.py`) is scratch and is swept
  automatically. A module the change *imports* is real work, and means **your
  scope was drawn too narrowly** — that is your error to fix in the open.
- **"worker wrote outside its workspace"** — check whether *you* were touching
  the main checkout during the dispatch. Five of these were yours, not the
  worker's, and one was caused by **committing**: the dirt the shift had been
  carrying disappeared, and the comparison read any change as an escape. It now
  judges only on what *appeared*, and the stop record carries the marker state
  and the appeared lines. Read those two before forming a view.
- **A worker reporting that its own files are missing** — believe it and check.
  On 2026-11-21 that report was true and the controller was at fault: a
  workspace refresh had reset away five committed, reviewed changes. The
  worker's account of the tree beat the code's assumption about it.

- **The busy marker is not optional just because you only meant to touch
  `progress/`.** On 2026-11-29 at 10:02 I wrote a progress report the owner had
  asked for into `docs/report/`, with no marker set, in the middle of
  `T-PH6-143`'s dispatch. `commit_progress_records` excludes `progress/` and the
  regenerated guide page — **not** anything else a shift writes — so the two PDF
  files were counted as that job's **fourth** consecutive deviation and
  `T-PH9-429` stopped dispatching it. The job had deviated three times for real;
  the fourth was mine. I had decided at the top of the shift that no marker was
  needed because I would only write `progress/`, and did not revisit that when
  the work changed. **Set the marker at the first write of the shift and leave
  it; re-deciding mid-shift is how this happens.** Ticketed as `T-PH9-430` so a
  change whose appeared paths touch none of the job's `allowed_paths` is not
  counted against that job.
- **A cycle that ends `exit=1` with a traceback has killed a job, and the job
  may be sitting in `doing` where nothing will ever pick it up.** On 2026-11-29
  at 13:44 a worker dropped a 0-byte `nul` — a Windows reserved device name —
  into the main checkout; the containment restore tried to `unlink` it, Windows
  refused with `WinError 5`, and the whole phase-9 cycle died. `T-PH9-431` was
  left at `status: doing` with **no outcome line at all**: no stop record, no
  evacuation directory, nothing for `diagnose` to group. The file stayed, and
  sixteen minutes later it blocked `T-PH6-143`'s already-`APPROVED` merge as
  "integration branch is dirty". So when a dispatch has no outcome line, **read
  the cycle's own end line before concluding anything about the job**, and look
  for one stranded in `doing` — `stranded()` only ever looks at `review`.
  Ticketed as `T-PH9-432`; the delete that works, measured, is
  `os.unlink(r"\\?\" + absolute_path)` where the plain call raises `WinError 5`.
- **Ruling "redo it on the current branch" does nothing on its own: a
  conflicted-ahead workspace has to be advanced, and `status: todo` does not do
  it.** On 2026-11-29 at 16:20 I ruled that `T-PH9-431` should be rewritten on
  the current branch, set it to `todo`, and wrote into the ticket that "the
  workspace is re-aligned to the current branch at dispatch time". That sentence
  is false. `refresh()` (`controller.py:755-786`) deliberately does nothing when
  the workspace is *ahead* of integration — it records `WORKSPACE NOT REBASED`
  and returns, because those commits are the job's own work. So the identical
  escalation came back at 16:52 with the branch grown from 23 to 39 commits
  behind. The stop record had named the remedy in words both times —
  **"Preserve and advance the workspace base before retrying"** — and
  `advance_base()` (`:810`) is that path: its own docstring says it is never
  called automatically because whether an *unattended* job may abandon a
  conflicted base is an open owner decision, and that it exists as **the explicit
  path for the orchestrator**, replacing a hand tag-and-reset, refusing a dirty
  tree. It preserves HEAD as a `stale/…` tag first, so it is the opposite of
  taking a stale branch wholesale. No attempt was spent either time — the check
  runs before the brief is built (`:1133`) — so the cost was two and a half idle
  hours, not budget. **Read the last sentence of the stop record: when it names
  an operation, perform it.** It recurred the same evening at 22:33 for
  `T-PH9-433`, from the same cause — two phase-9 tickets each appending tests to
  `tests/test_jobloop_containment.py`, so the second one to finish conflicts —
  and that stop record does **not** name the operation; it asks only whether the
  job redoes its work. So the rule is the shape, not the wording: **a
  conflicted-ahead workspace is advanced by the orchestrator, every time.** Done
  within 45 minutes of the stop that time rather than two and a half hours.
- **"worker wrote outside its workspace" with only `progress/` in the appeared
  lines** — that is the owner writing a draft while the job ran, not a worker.
  On 2026-11-22 `T-PH6-127` was stopped by
  `?? progress/phase-storage-connect/tasks/T-STC-005.md`. The busy marker cannot
  cover this: the owner does not run shifts. The comparison now ignores
  `progress/` and the regenerated guide page, so a stop like this should not
  reach you again — if one does, read the appeared lines before blaming anyone.

## Before a new phase joins the walk

The owner drafts phases and asks for them to be included. Their *design* is
usually sound; their **frontmatter is not plumbed**, and the loop reads the
frontmatter. Check these four before adding a `--phase`, because
`phase-storage-connect` on 2026-11-22 had all four and would have burned five
tickets to the attempt limit without a single merge:

1. **`test_cmd` must start with a bare `python`.** Only that is bound to the
   controller's interpreter (`gates.INTERPRETER`). All five tickets named
   `.venv313/Scripts/python.exe`, which `.gitignore` excludes — so it does not
   exist in a per-job clone and *every* verification would have failed. Prove it
   the same way: look for the path inside an existing workspace.
2. **`depends_on` must exist in the frontmatter.** Prose saying "T-STC-001 must
   be done first" and a dependency column in the phase table are both invisible
   to the controller.
3. **No protected path in `allowed_paths`.** `pyproject.toml` was listed as an
   escape hatch for adding a dependency. It can never be written, and a ticket
   that says otherwise gets obeyed — that is how three phase-8 jobs were lost.
4. **The plan and the ticket must not contradict each other.** The phase plan
   promised Drive change-tracking by page token; the ticket declined it. Correct
   the plan to the ticket, because a worker given two instructions follows the
   ticket body.

Then run `python -m jobloop --phase <new> status` and read the `waits for`
column. That one line is the whole check that 1-3 took.

## A carve-out the reviewer cannot see does not exist

When you move work to another ticket, put the scope **at the top of the ticket
body, addressed to the reviewer**. The reviewer reads the ticket and judges
against what it finds there; a paragraph in the middle of a ruling is invisible
to it. On 2026-11-22 `T-PH6-104`'s docker findings were moved to `T-PH6-129` at
15:25, and by 18:23 the job had spent **both** its remaining attempts and both
review cycles on docker, because the next reviewer raised it again and the
implementer obeyed. The findings were real; they were simply not this ticket's.
That cost was mine, not theirs.

Two more things that shift gives:

- **Measure before you rule, not after.** The obvious fix to the account-shape
  problem was to repeat every shape per block of twenty. Running it first
  produced `UNIQUE constraint failed: project_owners.project_id` — the table
  makes `project_id` the primary key, so a project has exactly one owner and the
  fixture would not start. Had that gone out as a ruling it would have been the
  second impossible instruction of the day.
- **When a ruling assumed a resource was fungible and it was not, invert the
  assignment rather than widening anything.** The spec that needs the seeded
  data keeps the accounts that carry it; the spec that needs only a generic
  login moves. `workspace.spec.ts` needs the project owner, `appearance.spec.ts`
  needs only an administrator, and `system_admin` is a flag that repeats while
  ownership is not.

## Amending a ticket: rewrite the body

When a ticket is wrong, **edit the text that is wrong**. Appending an amendment
that contradicts the body leaves the worker a choice between two instructions,
and it will pick the body. Three phase-8 jobs wrote into a protected path
because the amendment said `material/` while `Implementation Details` still said
`docs/plans/`. The worker was obeying.

Same rule for `allowed_paths`: if the job must produce two files, allow the
directory, not one file name.

A ruling is written in **two** places and they must agree: the `## ORCHESTRATOR
RULING` section of the task file, and an `**Answer**` under the matching entry in
`progress/<phase>/OWNER_DECISIONS.md`.

**Under the matching entry — not under a copy of its heading.** On 2026-11-27 at
00:20 I ruled on `T-PH9-420` by appending a *second* `## T-PH9-420 — review cycle
limit reached (2026-11-26T23:44:06+09:00)` heading and writing the `**Answer**`
below that. `Phase.open_decisions` counts entries that have no `**Answer**`
(`jobloop/tasks.py`), so phase-9 went on reporting "1 owner decision unanswered"
for a job that had merged at 00:26 — and the owner's real queue of four looked
like five. The same shift found `T-STC-005`'s 17:48 entry never answered at all
while the job merged at 21:55, for the same reason in the other direction: a
later entry for the same job was answered and the earlier one was forgotten.
A job with two stop records needs **two** answers, each under its own heading,
even when the second one just points at the first. Fix it by adding the answer,
never by deleting the heading.

## Never

- Widen a scope to make a worker's deviation legal after the fact.
- Change or drop an acceptance criterion to clear a block. Moving a finding to a
  **new ticket** is allowed and is not the same thing — say which you did.
- Mark a job `done` yourself, or approve a review. **One narrow exception, granted
  by the owner on 2026-11-25 (E3 in
  `docs/plans/OWNER_DECISIONS_2026-11-25-ENTRIES.md`): the acceptance criteria are
  the contract.** When every criterion is met, and the reviewer's
  `CHANGES_REQUIRED` rests *only* on matters no criterion names, you may decide
  the job merges. The grant is narrow on purpose, and it carries three
  obligations: the out-of-criteria findings go to **new tickets** (never dropped
  and never argued away), the criteria are **not rewritten** to make them met, and
  the record says **which criterion was satisfied by what evidence and which
  finding went to which ticket**. "It is a contract, so I merged it" is not a
  record anyone can check later. Two incidents are behind the grant: `T-STC-001`
  and `T-AIC-002` each spent every review cycle on good findings that no
  criterion named, and each time restoring a cycle only bought the next
  out-of-criteria finding.
- Delete a file a worker actually wrote as part of its change. Scratch, yes;
  work, never.
- Resolve a merge conflict by taking a stale branch wholesale. Check the base:
  `T-PH6-113`'s branch was three days and ten merges behind, and taking its side
  would have reinstated a removed `test.fail`.
- Hand-merge someone else's conflicted work to clear a block. A 300-line
  conflict in `service.py` resolved by guesswork destroys the one thing the
  record is for: knowing whether the change passed.

## Fixing the harness is work on a live system

The tools are the shift's own, which makes it easy to ship a repair without the
measurement a worker would be required to produce. Three in one evening on
2026-11-22:

- **A print that goes into a pipe is not a fix.** `Controller.note` was taught
  to print so the owner's window would show dispatches. It did not help:
  `supervise_loop` ran each cycle with `capture_output=True`, so the line went
  into the pipe and then into the cycle's log tail, where it duplicated what
  `note` had already written. **I reported that one as fixed before checking
  it.** The repair is a tee — read the child a line at a time and echo it — and
  the proof is running one cycle in the foreground and seeing `run ::` in the
  output.
- **`FETCH_HEAD..HEAD` is a comparison of two tips, not a job's own change.**
  Used to find a workspace whose work is committed, it listed every file the
  branch had gained since the clone, and the scope gate failed `T-PH6-104` for
  `.claude/skills/README.md`. Measure from `merge-base`. The job went from
  `review` to `doing` because of it — my repair cost the ticket the state my
  previous ruling had just put it in.
- **A check that cannot tell "fixed" from "still happening" cries wolf.** The
  churn count kept failing for twenty-eight minutes after the cause was
  repaired, because its window is an hour. It prints the time of the last
  occurrence now, and a mark that has not recurred in fifteen minutes is
  reported without failing — the same reasoning `diagnose` applies with its
  repair dates.

**A harness change takes effect at the next cycle, not the next dispatch.**
`supervise_loop` runs each phase's cycle as one `python -m jobloop ... run`
subprocess, so that process imports the modules once and keeps them for its whole
run. On 2026-11-25 the phase-9 cycle started at 20:34 and dispatched five jobs
through to 21:11; a fix committed at 20:42 did not reach the job dispatched at
20:51, and the record it wrote still carried the old value. Before concluding a
repair did not work, check whether the cycle that ran predates the commit —
`git log --date=format:"%H:%M"` against the cycle's start line in
`.jobloop/supervisor.log`.

So: after repairing the harness, **run the thing the repair was about** and read
the output. A green suite says the code does what the test says; it does not say
the owner can now see the loop working.

## Measure on the integration branch, not inside the job's workspace

A workspace contains the job's own uncommitted change. Run a suite there and the
numbers describe *that change applied*, not the branch — and if you then reason
about the branch from them, every attribution is off.

On 2026-11-25 at 22:20 and 22:28 I ruled that `T-PH6-127` was not responsible
for fourteen e2e failures and that they were "pre-existing", on a
`workspace.spec.ts` run taken inside `T-PH6-127`'s own workspace. On the
integration branch the picture was different: twelve failures, and **eight of
them were fixed by that job's own change**. I also described the workspace's
`enter()` helper as a pointless circular wait, when it was a *previous attempt's*
measured retry for a backend rate limit. Both rulings had to be withdrawn at
00:35 the next morning, and `T-PH6-134` — a ticket created on that reading — had
to be rewritten, because the defect it ordered a worker to fix does not exist on
the branch.

So: when the question is "whose fault is this failure", run it in the **main
checkout on the integration branch** first, and then, if you need the
attribution, apply only the files you are testing on top. A probe like that is
two `cp`s and a `git checkout --` afterwards, and it is the difference between
an attribution and a guess.

**The main checkout's working tree is not the branch either — it may be carrying
an escaped worker's edit. Read the branch with `git show HEAD:<path>`.** On
2026-11-29 at 15:29 I checked whether `T-PH6-144`'s finding was real by opening
`docs/architecture/DOCUMENT_EXTRACTION_BOUNDARY.md` in the main checkout. It
looked already fixed, so at 15:31 I closed the ticket as my own mistake, wrote
that the finding "does not hold", and said three `the worker changed nothing`
attempts had been right. Every part of that was wrong: what I read was the
worker's **uncommitted** edit, sitting in the main checkout because it had
escaped its workspace, and `git show HEAD:` showed the stale text still on the
branch. I had to withdraw the ruling within five minutes. Two compounding
causes, both mine: I treated "not inside a workspace" as "on the branch", and my
own busy marker had been up for the three dispatches (`CONTAINMENT UNVERIFIED
marker=present=True`), so the escape was never evacuated and the job's workspace
stayed empty — which is why "changed nothing" was recorded and why three
attempts were spent that containment would otherwise have refunded. **While your
marker is up the comparison is blind, so a worker's escape looks like an idle
worker; check `git diff` in the main checkout before you believe either.**

The second half of the same mistake: **read the ticket's own earlier attempts
before ruling.** `T-PH6-127`'s attempt 2 had reported `42 passed / 0 failed` on
2026-11-23 and was stopped only by one swept scratch file. That is the single
most useful fact in the ticket, it was in my own 22:50 ruling, and I did not
carry it into the next night's reasoning — so I re-derived a worse version of a
conclusion a free model had already reached and justified.

## Read the clock before you stamp a record

Three times on 2026-11-25 a ruling carried a time that ran ahead of the work it
described: the 10:35 and 10:42 rulings were stamped after 10:29 work, the
`T-AIC-002`/`T-PH6-127`/`T-PH6-121` rulings said 18:50, 19:05 and 19:20 when all
three landed in one commit at 18:34, and that evening's decision record said
21:10 for a 20:28 commit. Each one cost a correction commit, and the third was
written after disclosing the second.

The cause is not arithmetic. It is writing a time without looking at one: a long
shift feels longer than it is, so an estimate drifts forward. **Run `date` before
you write a timestamp into a ticket, a record or a report**, and when a ruling
lands in a commit, the commit's own time is the authority — `git log --date=format:"%H:%M"`
settles any disagreement. A record whose times are invented cannot be used to
reconstruct what happened in what order, which is the one thing the record is for.

## Your own writing goes through the gates too

A ruling is a file in the repository, and the gates apply to it.

- **Never paste a secret-shaped literal into a record.** The `T-PH6-104` ruling
  quoted its own measurement as a `"secret": "<value>"` pair on 2026-11-22 —
  the exact shape `scripts/secret_scan.py` exists to catch. It sat red in the
  repository-wide scan for two hours and then stopped `T-STC-001`, which had
  finished all of its work. The value proves nothing a reader needs: *that* the
  planted word came back is the evidence, not what the word was. Say it in
  words.
- **Run the repository-wide gates by hand before you leave.** The job gates
  scan only a job's own changed paths, by design, so anything you write stays
  invisible to them. `python scripts/secret_scan.py` with no arguments is the
  whole check, and it is the one that caught this.
- A test that proves a credential never leaks needs a credential-shaped literal
  to plant. The four `sk-synthetic-0N-not-a-real-key` fixtures are allowed by
  exact value; anything else fails. Put that in the ticket rather than letting a
  worker guess — `T-AIC-005` spent an attempt finding out.

## Close the shift

1. **Verify what you touched.** If you resolved a merge or edited the frontend
   by hand, run the appearance gate — `npm --prefix frontend run test:appearance`
   — not only the unit tests. Vitest green with a broken screen is the failure
   this repository has had most often. jsdom has no layout.
2. **Confirm the loop moved.** A new `opencode.exe` with a creation time *after*
   your restart is the only proof that dispatch resumed. "The supervisor is
   running" is not.

   **But a live worker process is not proof that work is happening.** `opencode
   run` is a launcher: it starts, asks the supplier, and on a quota refusal exits
   within seconds. On 2026-11-26 at 02:27:31 I saw two fresh `opencode.exe` PIDs,
   reported to the owner that `tidepool-alpha-free` had taken the job and that
   the free tier was back — and at 02:28:02 the log said
   `rotated - opencode/tidepool-alpha-free is out of usage`. The process had
   lived 31 seconds. **The proof that work is happening is an outcome line**
   (`delivered`, `attempt-failed`, `escalated`), or a worker still alive minutes
   later. A process that exists tells you a dispatch was attempted, nothing more.

   **And a second-tier worker is not an `opencode.exe` at all.** An `agy/*`
   dispatch runs `agy.EXE`, the agy CLI under the user's local AppData, with
   `--model gemini-4-carbon-low --input-format stream-json ...`. `shift_check.py`
   queries only `python.exe` and `opencode.exe` — so the orphan check and the
   "is a worker alive" line are both blind to it. On 2026-11-26 I looked for
   `opencode.exe` at 05:17, found only the owner's `serve --service`, and had to
   check again before concluding nothing was running: `T-PH6-121` was in fact
   five minutes into a live dispatch with Playwright holding :8000 and :5174.
   That matters more than it sounds, because **all five of that morning's merges
   were implemented and reviewed by the second tier** — the only tier working was
   the one the checks cannot see. Ticketed as `T-PH9-417`; until it lands, look
   for `agy.EXE` by hand, and trust the outcome line over any process list.
3. **Remove `.jobloop/orchestrator-busy`** — after the last write, not before.
4. **Push.** Thirty commits once sat on this machine for a day because pushing
   was opt-in and only fired after a merge.
5. **Report the merge count, not the activity.** If the only thing that moved
   this shift was loop repair, say that in one sentence. "Running" and
   "delivering" are different claims and the owner is asking about the second.

## On an automatic wake-up (`/loop`)

A wake-up exists so the queue does not wait for a person to notice. Treat it as
a short shift:

- Run `shift_check.py`. If nothing is stuck and a worker is alive, that is a
  **quiet tick**: record it as such and schedule the next one. Do not invent work
  to look busy, and do not restart a healthy loop.
- **Read the heartbeat tail even on a quiet verdict.** "Nothing is waiting on a
  decision" is not "something is moving". On 2026-11-22 the verdict said
  `quiet tick` while `T-PH6-104` and `T-PH8-302` had spent an hour being handed
  a reviewer that answered `unavailable` — an outcome that escalates nothing, so
  `diagnose` had nothing to show. `shift_check` now fails on an outcome that
  repeats, but the next kind of churn will be one it does not know yet.
- If the queue is stopped, do the shift. One stall cleared without the owner
  having to ask is the whole return on this.
- If you are waiting on the owner, say exactly what for and do everything that
  does not depend on the answer.
- A ruling you are not sure about is a reason to wait for the owner, not a reason
  to pick the option that unblocks the queue. The queue being stopped is cheap;
  a wrong ruling is recorded as fact.

Pace the wake-ups to what is actually being waited on: a heavy job takes tens of
minutes, so checking every minute is waste. Twenty to thirty minutes is the
useful idle cadence.

## Adding to this skill

Only from something that happened. Cite the date and the job it cost, like every
line above. A rule with no incident behind it is a guess, and guesses in a
checklist are read as experience.

Code: `jobloop/diagnose.py`, `jobloop/controller.py`, `scripts/supervise_loop.py`,
`scripts/shift_check.py`.
Related (documentation registry, not loadable skills):
`.agents/skills/loop-self-repair/`, `job-isolation/`, `progress-records/`,
`screen-invariants/`, `local-ci-parity/`.
