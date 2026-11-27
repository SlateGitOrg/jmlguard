# jmlguard

[![CI](https://github.com/SlateGitOrg/jmlguard/actions/workflows/ci.yml/badge.svg)](https://github.com/SlateGitOrg/jmlguard/actions/workflows/ci.yml)

![jmlguard](assets/hero.png)

jmlguard keeps a SCIM 2.0 identity directory in step with a nightly HR export. It reads the export and the directory, plans the joiner, mover and leaver changes as an ordered list of actions, and refuses to apply the plan if a circuit breaker says the input looks wrong, for example an export that was cut off part way. Every write is recorded in a JSON Lines audit log, and a report built from that log shows whether each leaver was deactivated within the agreed number of business days.

## The problem

IT operations at a 450-person company keep the directory in step with the HR system through a nightly CSV export, and the hand-written scripts that do it fail in four ways:

- They match people on email. When someone's email changes the script creates a second account.
- Leavers stay active for weeks, and auditors ask for proof that each one was disabled within a business day.
- Department moves are missed, so people keep the access of a team they left.
- One night the HR job died at row 212, the script treated every missing row as a leaver, and half the company was disabled.

jmlguard addresses each of these. Accounts are matched on `externalId` (the employee id), the plan covers group membership as well as attributes, every deactivation is audited with its effective date, and the circuit breakers stop a plan before the first write when the export is the thing that is wrong.

## How it works

```mermaid
flowchart LR
    HR[HR export CSV] --> V[Validate<br/>ids, emails, managers]
    SNAP[(Last accepted<br/>snapshot)] --> G
    V --> D[Desired state<br/>mapping YAML]
    DIR[SCIM directory] --> C[Current state<br/>paged read]
    D --> P[Diff by externalId<br/>ordered plan]
    C --> P
    P --> G{Circuit breakers}
    G -- tripped, no reason --> R[Refused<br/>0 writes]
    G -- clear or accepted --> A[Apply<br/>re-read, PATCH, If-Match]
    A --> L[(Audit log<br/>JSON Lines)]
    A --> SNAP
    L --> S[Leaver SLA report]
```

The pipeline is a set of small modules in `src/jmlguard/`:

- `hr` loads the export and rejects duplicate ids or emails, unknown managers and manager cycles. It also keeps accepted exports in SQLite so the next night's row count can be compared with them.
- `desired` reads the mapping YAML (attribute templates, userName derivation, group rules, protected accounts, breaker limits, SLA holidays) and turns an export into the state the directory should reach.
- `scim` is the client: Users and Groups, `startIndex`/`count` paging, `externalId eq "..."` filters, PATCH with replace, add and remove, `If-Match` ETags, and retries on 429 and 5xx that honour `Retry-After` through an injected sleeper.
- `plan` compares desired and current and emits `CREATE`, `UPDATE`, `RENAME`, `DEACTIVATE`, `REACTIVATE`, `GROUP_ADD`, `GROUP_REMOVE`, `SET_MANAGER`, and the report-only `ORPHAN` and `CONFLICT`, in execution order: creates (managers first), reactivations, renames, updates, manager links, group changes, deactivations last.
- `guards` holds the breakers `MASS_DEACTIVATION`, `ROW_DROP` and `MASS_ATTRIBUTE_CHANGE`.
- `apply` runs the plan and writes one audit record per action with the state before and after.
- `sla` computes business days between a termination date and the deactivation, with a holiday list.
- `fakescim` is an in-process SCIM service behind an `httpx.MockTransport` with a request log and fault injection; `synth` generates the seeded HR export and directory.

## Quick start

Python 3.12 or newer.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

jmlguard demo          # the whole flow against the in-process fake service
pytest -q              # the test suite, offline
```

Against a real SCIM endpoint:

```bash
export SCIM_TOKEN=...   # bearer token
jmlguard plan hr.csv --config examples/mapping.yaml --scim-url https://scim.example.com/scim/v2
jmlguard apply hr.csv --config examples/mapping.yaml --scim-url https://scim.example.com/scim/v2 \
    --audit-log audit.jsonl
jmlguard sla-report audit.jsonl --config examples/mapping.yaml
```

`plan` and `apply` exit with 2 for an invalid export or mapping, 3 when a breaker is tripped, and 4 when a write failed or the directory could not be reached (rerun to continue; the other writes were still attempted). `apply --accept-risk "reason"` applies a tripped plan and writes the reason, with the breakers it overrode, to the audit log before the first write. `sla-report` exits 3 when a leaver was late. `--as-of YYYY-MM-DD` fixes the evaluation date; without it the current UTC date is used.

The HR export columns are `employee_id, email, given_name, family_name, department, title, location, manager_id, status, start_date, end_date`. Dates decide who is active: a person is active from `start_date` until `end_date`, so a future end date does nothing yet.

## Example output

The data is synthetic. `jmlguard demo` seeds a directory of 455 users (450 employees from the previous day plus 3 service accounts and 2 break-glass admins), then plans a day with 6 joiners, 9 leavers (8 effective, 1 future-dated), 5 department movers, 2 email and name changes, 1 rehire and 1 account missing from HR. This is the real output, rendered at 100 columns:

```text
Directory: 455 users.
HR export for 2026-11-23: 455 rows; last accepted snapshot: 2026-11-22 (450 rows).
  Plan for 2026-11-23   
┏━━━━━━━━━━━━━━┳━━━━━━━┓
┃ action       ┃ count ┃
┡━━━━━━━━━━━━━━╇━━━━━━━┩
│ CREATE       │     6 │
│ REACTIVATE   │     1 │
│ RENAME       │     2 │
│ UPDATE       │     5 │
│ SET_MANAGER  │     6 │
│ GROUP_ADD    │    18 │
│ GROUP_REMOVE │     5 │
│ DEACTIVATE   │     8 │
│ ORPHAN       │     1 │
└──────────────┴───────┘
Breakers tripped: none

A second export of the same day, truncated at row 212 of 455:
                                      Circuit breakers tripped                                      
┏━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┃ breaker           ┃ why                                                                          ┃
┡━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┩
│ MASS_DEACTIVATION │ 245 accounts would be deactivated or are missing from HR (3 deactivations,   │
│                   │ 242 absent); limit is 13.1 (max of 5 and 3% of 437 active users)             │
│ ROW_DROP          │ export has 212 rows, 52.9% fewer than the 450 rows accepted on 2026-11-22    │
│                   │ (limit 10%)                                                                  │
└───────────────────┴──────────────────────────────────────────────────────────────────────────────┘
Refused: 0 writes sent to the directory.

Applied the real export: 51 changes written, 0 skipped. Re-plan: 0 changes, 1 orphan reported.

               Leaver SLA (limit 1 business day)                
┏━━━━━━━━━━┳━━━━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┳━━━━━━━━┓
┃ employee ┃ effective  ┃ deactivated ┃ business days ┃ status ┃
┡━━━━━━━━━━╇━━━━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━╇━━━━━━━━┩
│ E0164    │ 2026-11-18 │ 2026-11-23  │ 3             │ LATE   │
│ E0224    │ 2026-11-20 │ 2026-11-23  │ 1             │ OK     │
│ E0246    │ 2026-11-20 │ 2026-11-23  │ 1             │ OK     │
│ E0320    │ 2026-11-20 │ 2026-11-23  │ 1             │ OK     │
│ E0417    │ 2026-11-20 │ 2026-11-23  │ 1             │ OK     │
│ E0442    │ 2026-11-22 │ 2026-11-23  │ 1             │ OK     │
│ E0132    │ 2026-11-23 │ 2026-11-23  │ 0             │ OK     │
│ E0238    │ 2026-11-23 │ 2026-11-23  │ 0             │ OK     │
└──────────┴────────────┴─────────────┴───────────────┴────────┘
```

The truncated run is the one that matters: 242 directory accounts are absent from the cut-off export, which would look like a mass departure, and the breakers refuse the plan before any POST, PUT or PATCH is sent. The first leaver in the SLA table had a termination date three business days before the run, so it is flagged LATE: the report measures the termination date against the deactivation, not the time since HR first listed it.

## Design decisions

- **Identity is the externalId, never the email.** Accounts are matched on `externalId = employee_id`. A changed email becomes a `RENAME` on the same SCIM id, so there is no duplicate account. The cost is that an account created by hand without an externalId is never adopted; it shows up as an `ORPHAN` and a joiner whose userName is already held by another account (a rehire under a new id, a recycled name) is not merged silently: that one joiner is held back and reported as a `CONFLICT`, and everyone else's changes still run.
- **Deactivate, never delete; orphans are report-only.** A leaver gets `active=false`, which keeps history and can be reversed by a `REACTIVATE` when someone is rehired. An account that HR does not list at all is reported as `ORPHAN` and not touched, because absence is exactly what a damaged export looks like. Group memberships are left in place on deactivation. A downstream system that derives access from group membership therefore still sees a leaver in their groups until someone removes them; there is no opt-in `GROUP_REMOVE` on deactivation yet.
- **Absent accounts count towards `MASS_DEACTIVATION`.** A truncated export produces missing rows, not termination rows, so the breaker counts deactivations plus orphans against `max(5, 3% of active users)`. On the planted day that is 9 against a limit of 13.1; on the truncated export it is 245.
- **The plan is recomputed from the directory every run, and apply is idempotent.** There is no resume journal. Before each write `apply` re-reads the target, skips it if it already has the wanted value, and sends `If-Match` with the ETag it just read (one retry on a 412). A write that fails after its retries (a 5xx, or a timeout or connection error, which the client retries and then raises as a `ScimTransportError`) is audited as `failed` and the run carries on with the remaining actions, so one stuck CREATE or GROUP_ADD cannot hold back a leaver's deactivation. Only three outage-like failures in a row (status 0 or 5xx) stop the run early. The run then exits 4 and rerunning plans only what is left. A create whose response was lost is adopted on the retry by looking the account up by externalId.
- **The baseline only moves on a trustworthy export.** A successful `apply` records its export as the snapshot the next run's drift checks compare against. When a run was forced through a `ROW_DROP` trip with `--accept-risk`, that export is known to be truncated, so the previous snapshot stays as the baseline. `plan` never writes: it opens the snapshot store read-only and does not create it.
- **Execution order is fixed by stage.** Creates run first and a joiner is created after a joiner manager, then reactivations, renames, updates, manager links, group changes and finally deactivations, so a failure part way through leaves people with more access rather than less. The cost is that deactivations wait behind every other write, so a slow or failing night delays them; that is why a failed write does not stop the run, and why `apply` writes a `leavers_planned` audit event before its first request. `SET_MANAGER` names the manager by externalId and is resolved to the manager's new SCIM id at apply time.
- **A plan with no writes is empty even if it reports orphans or conflicts.** `Plan.is_empty` ignores `ORPHAN` and `CONFLICT`, which never change anything; a held-back joiner is reported on every run until someone resolves the clash. Time and sleeping are injected (`sleeper`, `clock`), so the suite never sleeps and audit timestamps are deterministic. SLA dates are taken from the audit timestamp as recorded, in UTC.
- **The SLA report lists every planned leaver, not only the ones that were attempted.** Each `apply` (also a refused or aborted one) first appends a `leavers_planned` event with the externalId and effective date of every `DEACTIVATE` in the plan. A leaver with no applied deactivation is `PENDING` until the limit passes and then `OVERDUE`; one found already deactivated at apply time is measured to the day jmlguard saw it (an upper bound); an applied `REACTIVATE` withdraws a leaver who was never deactivated.

## Testing

```bash
pytest -q
```

108 tests, about 15 seconds, no network. They cover the planted day (6 `CREATE`, 8 `DEACTIVATE`, 2 `RENAME`, 1 `REACTIVATE`, 5 department `UPDATE`s each with one `GROUP_REMOVE` and one `GROUP_ADD`, 1 `ORPHAN`, nothing on the protected accounts); convergence after apply and a 500 injected at every single write, both before and after the server committed; the truncated export tripping `ROW_DROP` and `MASS_DEACTIVATION` with an empty write log, and applying with `--accept-risk`; a failed write or a timeout not stopping the leavers' deactivations; a userName clash holding back only the one joiner; the SLA report listing leavers that were refused or never attempted; the manager-before-report ordering; a 429 with `Retry-After: 2` sleeping 2 seconds once; paging 455 users in 5 requests; the SLA arithmetic with weekends and a holiday; and a Hypothesis property over 100 random HR and directory states (including manager cycles, managers missing from the export and an interrupted first apply) that must converge after one apply and then re-plan empty; `plan` leaving the snapshot store untouched; and `apply --accept-risk` over a `ROW_DROP` keeping the previous baseline.

## Project layout

```text
src/jmlguard/
  hr.py          export loader, validation, SQLite snapshot store
  desired.py     mapping YAML, attribute and group derivation, desired state
  scim.py        SCIM 2.0 client (paging, filters, PATCH, ETag, retries)
  fakescim.py    in-process SCIM service with request log and fault injection
  plan.py        diff and ordered plan
  guards.py      circuit breakers
  apply.py       plan execution and JSONL audit log
  sla.py         leaver SLA report
  synth.py       seeded HR export and directory generator
  pipeline.py    prepare and apply steps shared by the commands
  cli.py         plan, apply, sla-report, demo
examples/mapping.yaml
tests/
```

## License

MIT. See [LICENSE](LICENSE).
