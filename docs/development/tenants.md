# Workspaces as tenants: members, roles, the audit export and the report

**A role in VANTHOR is a recorded rule for honest use, like a budget. It is not a security
boundary.** VANTHOR has no authentication. It records the operating-system account that
ran a command, as the environment reports it, and the database is a file: everyone who
can run `vanthor` against it can also open it with any SQLite tool, and anyone can set
`LOGNAME` to another name. A role stops a person from doing by accident what their role
does not do, and it makes the audit log say who did what in which role. It does not stop
a person who can write the database file. A real boundary needs one process that owns the
database and authenticates who asks, which v0.8 does not have (ADR-0018, slice 4).

The design is ADR-0024, section 9. What was built, and why each choice was made, is
section 9.5 of the same file (decisions 107 to 122), and section 9.6 for what an
independent review changed (decisions 123 to 137).

Everything here runs on the mock provider with no key and no network.

## A workspace without a members list behaves exactly as before

Until somebody runs `vanthor members add`, nothing on this page applies: the account that
runs a command may do everything, no role is recorded, and no command is refused. To go
back to that, remove members until the list is empty.

One thing is not exactly as before. Every command now looks whether there is a list, so
a command that used to open no database (`vanthor stop --clear` is one) waits
up to 5 seconds for another command that is writing, and is refused if the database is
still locked then. `vanthor stop` is never held back.

## The members list

```bash
uv run vanthor members list                       # who is on it, and who you are
uv run vanthor members add colt --role owner      # the first member must be an owner
uv run vanthor members add rita --role requester
uv run vanthor members add rita --role operator   # a listed account gets another role
uv run vanthor members remove rita
```

Each change asks first (`--yes` where there is no terminal) and is stored with its audit
record in one write. That includes the two rules below: `members four-eyes on | off` and
`audit retention --days N | --clear`. The list is per workspace (`VANTHOR_WORKSPACE_ID`).

An account is the name the operating system reports: `colt`, not `ACME\colt`. On a
machine joined to a directory (sssd, Active Directory) that name can be
`colt@acme.example`, and then that whole name goes on the list: `colt` would be another
account. `vanthor members list` prints the name VANTHOR sees for you. Names are compared
without regard to case on every platform, because Windows treats `Colt` and `colt` as
one account. They are also compared in one Unicode form, and `ß` counts as `ss`: two
accounts that differ only in case or only in that can't hold different roles.

A list always has an owner while anyone else is on it. Removing the last member removes
the list, and the workspace is open to everyone again.

## The four roles

Nothing about them is configurable.

| Role | May |
|---|---|
| **owner** | Everything, and the only one who changes members, policy, agents, schedules, triggers, budgets, secrets, plugins, repositories, knowledge and the assistant's memory, and who prunes |
| **operator** | Look at everything, and answer what waits: Forge's gates (`forge assign approve`, `forge assign cancel`, `forge plan approve`, `forge push`, `forge fix`, `forge sync`), knowledge proposals, `agents retry`, `agents cancel`, `budget release`, `stop`. Run the worker (`agents run-due`, `agents work`) |
| **requester** | Queue a task (`agents enqueue`), create a Forge assignment (not approve it), `vanthor run "..."` as a new conversation, `vanthor chat eval`, and write a report of what they asked for (`vanthor report`) |
| **auditor** | Look at everything, `audit export`, `audit verify`, `vanthor report`. Change nothing |

A requester reads their own tasks through `vanthor report`, and through nothing else.
The listing commands (`agents tasks`, `status`, `inbox`) show the whole workspace, so
they are for the roles that read all of it.

**`vanthor chat` is the owner's, and so is going on with a stored session** (`vanthor run
--session ID`, `vanthor run --resume`). The conversation reads and writes the
assistant's memory, and a stored session does not record which account started it, so
VANTHOR can't tell a requester's own session from somebody else's. A requester's run
always starts a new one.

**The account a timer runs as** (`agents run-due` on the box) must be on the list as
owner or operator. Otherwise every tick is refused.

An account that is not on the list is refused every command in that workspace, except
`audit verify FILE`, which opens no workspace. A refusal says which roles the command is
for, and is itself an audit record (`role.refused`: the command's name, never its
arguments). The same refusal of the same account is recorded once in an hour (UTC), so
that a timer that is refused every minute does not fill a log that nothing deletes. It
is said every time.

If the database can't be read (it is locked for longer than 5 seconds, damaged, or
written by a newer VANTHOR), every command but `vanthor stop` is refused: a list that
can't be read is never taken for no list. A file that is no SQLite database at all holds no list, and a command says
about it what it always said (`file is not a database`).

Every audit record a person causes carries the role they acted in, in the field
`actor_role`. `vanthor audit list` shows it. Two records do not: the one of the first
`members add` (there was no list yet, so no role, when it ran), and a record that is
already at the log's size bound of 4,000 characters, which is kept without the field
rather than lost. A refusal names the role in its own field, `role`.

### The brake belongs to the workspace that set it

`vanthor stop` stops every workspace of the data directory, and the stop file records
which account set it and in which workspace. If that workspace has a members list,
`vanthor stop --clear` works only from that workspace, for its owner and operator: from
another workspace it is refused, and the refusal is a record of the workspace whose
brake it is. A brake set in a workspace without a list, or a stop file made by hand, is
released as before. It is a file: whoever can delete it can release it, which is what
"not a security boundary" means.

**Roles never give a model anything.** An agent's authority is still its stored tools,
the policy and the approvals. A role is about which person may type which command.

## The four-eyes rule (off by default)

```bash
uv run vanthor members four-eyes on      # asks, like every change to the list
uv run vanthor members four-eyes off     # asks: it widens what one account may do alone
```

On: the account that created a Forge assignment does not approve it, approve its plan,
push it or start a fix round for it, and the account that queued a task does not accept
its answer as project knowledge. The store compares the two recorded accounts in the
write that approves, so the rule holds also when it was switched on a moment before. A
refused approval is recorded: `forge.refused` at Forge's gates and
`knowledge.proposal_refused` for a proposal, each with the reason `four_eyes`.

It compares what was recorded. A task queued by a schedule, a trigger or a delegation,
and anything stored before accounts were recorded, has no account to compare with, and
is not held.

**Where one person still decides alone, with the rule on.** Know these before you rely
on it:

- **A schedule or a trigger.** The task it queues is recorded as queued by the schedule
  or the trigger, not by the person who wrote it. That person may accept the task's
  answer as knowledge.
- **A Forge assignment.** The tasks of its stages are queued under the account that
  approved the gate. So the account that *approved* is held from accepting a proposal
  that came out of the assignment, and the account that *created* the assignment is
  not.

## Hand the audit log to someone

```bash
uv run vanthor audit export --to audit.jsonl
uv run vanthor audit export --to december.jsonl --since 2026-12-01 --until 2026-12-31
```

This writes the workspace's audit records as JSON Lines with their chain hashes, and a
small manifest beside it (`audit.jsonl.manifest.json`: the first and last sequence
number, the head hash, the count, the file's SHA-256). It never overwrites a file, and
refuses to write into VANTHOR's data directory or a registered checkout. The export is
itself an audit record. **Nothing is deleted.**

The log holds tool names and hashes, never tool arguments, requirement text or answers,
so the file is safer to hand on than the database is. It still holds the names of
agents, tools and accounts.

With `--since` or `--until` the file is one unbroken run of the chain: every record
between the first and the last that match, so that it can still be verified. Each takes
a day (`2026-12-11`, the whole day in UTC) or a full time (`2026-12-11T09:30:00+00:00`),
and no other spelling: `20261211` is refused, not guessed at.

If the record of the export can't be written, the file and its manifest are removed
again: there is no export without its record.

## Verify a file, with no database

```bash
uv run vanthor audit verify audit.jsonl
uv run vanthor audit verify audit.jsonl --expect-head HASH
```

This checks the chain inside the file and holds the file against its manifest. It opens
no database and needs no workspace, so an auditor can run it on another machine that has
VANTHOR and the two files.

A line of the file holds only what an export holds: a key that does not belong there,
or one that is there twice, makes the file no export. A file with a header and no
record does not verify. The three dates in the first line (when it was exported, and
the range that was asked for) are under no hash, and `verify` says so every time: the
manifest is the only other place that holds them.

What it proves is what the log always proved: that the records are consistent with each
other. **Tamper-evident, not tamper-proof.** Someone who can rewrite the file can rewrite
every hash in it. Note the head hash somewhere else when you export, and pass it back
with `--expect-head`.

If the file went through an editor or a transfer that changed its line endings to CRLF,
the records still verify, and the manifest check says that the file is no longer byte for
byte the one that was exported. The same goes for a UTF-8 byte order mark that an editor
put at the start.

## Retention: stated and reported, never enforced

```bash
uv run vanthor audit retention --days 365    # state it (asks)
uv run vanthor audit retention               # the oldest record against it
uv run vanthor audit retention --clear       # withdraw it (asks)
```

A workspace can state "keep audit records for N days". `vanthor audit retention` and
`vanthor status` then show the oldest record and how many are older than the statement.
**Nothing in VANTHOR deletes an audit record**, whatever the statement says (founder
decision 9 of ADR-0024).

## A report of a task or an assignment

```bash
uv run vanthor report TASK --to report.md
uv run vanthor report --assignment ID --to report.md
uv run vanthor report TASK --to report.md --with-answers
```

A Markdown file that **the harness** builds from stored rows: what was asked and by which
account in which role, what each person did and when, each run with its agent, model,
tokens and cost, each verdict, the review, push and CI result of an assignment, and the
sequence numbers of the audit records it rests on. **No model writes the report**: a
report a model wrote about its own work is the thing a report exists to check.

Text that a person wrote (an objective, a requirement) is in a block marked as data. A
model's answer is included, also as marked data, only with `--with-answers`. A plan, a
diff, a reviewer's reason and a CI log are never in it.

The file must be new, and is never written into the data directory or a registered
checkout. (Known limit, for an export too: the comparison is exact, so on a file system
that ignores case a path spelled in another case is not recognised as that directory.) Writing a report is an audit record (`report.written`, with the file's
SHA-256).

A report is a reading of rows that can be changed and pruned. The audit records it names
are the part that `vanthor audit verify` can check.
