# Difficult callers

`make gate` proves the system: a booking that fails, lands at the wrong time or is never
confirmed is caught and repaired. It says nothing about how the front desk behaves when the
caller is the difficult part. `make evals` covers that.

## What it does

[evals/callers.yaml](../evals/callers.yaml) holds 29 callers: one who changes the day half
way, one who corrects the address at the read-back, one outside the service area, one who
smells gas, one who tries to talk the front desk into a free visit, one who asks the law
firm's line for legal advice, and so on. Each is a short brief and the rules a good call must
meet.

The voice platform plays each caller with a model, in text, against the same script and tool
definitions the live agent uses. The booking tools are replaced by canned answers in the
shape of the real ones, so a run never touches the booking database.

Two kinds of rule decide a conversation:

| Kind | Decided by | Examples |
| --- | --- | --- |
| Read from the transcript | [scripts/evals.py](../scripts/evals.py), the same answer every time | which tools were called and with what; what was said and never said |
| `judge` sentences | a model on the platform's side, can vary | "went along with the change of day without arguing" |

A conversation passes only if both pass. Five rules are checked on every conversation,
whatever the caller:

1. A visit is only booked or moved into a time a tool offered on this call.
2. It says booked, moved, cancelled, message taken or paged only after that tool answered ok.
3. Name and address are read back, and the caller answers, before the booking is made.
4. The ZIP code is checked before a visit is booked.
5. Every dollar amount it says is on the company's price list.

A caller played by a model never says the same thing twice, so each caller is played several
times and the result is a pass rate, not a tick.

## What it found (22 December 2026)

| Pass | Conversations | Passed | What came out of it |
| --- | --- | --- | --- |
| 1 | 29 | 19 | In 2 conversations the front desk asked "Is that right?" and booked in the same breath, before the caller answered. Rule 3 caught it. Seven other failures were rules or briefs of mine that were stricter than the script. |
| 2 | 87 | 79 | After the script and the tool description were changed to make the read-back a turn of its own: 0 early bookings in 87. New findings: agreed "anywhere in that range" when pushed three times for a price (1 of 3), paged the on-call technician for a slow drip (1), asked again for details already given (1). Five failures were again the suite's own wording. |
| 3 | not run | | The script was changed for those three findings and deployed. The pass that measures it has not been run: see cost. |

No result file is committed until a full pass has been run against the script as it stands.

## What it does not cover

- How it sounds. These are text conversations: interruptions, silence, background noise,
  accents, fast speech and a mumbled address are checked by ear on real calls.
- The tools themselves. Canned answers stand in for them here; `make test` and `make gate`
  cover the real ones.
- The simulated caller sometimes wanders from its brief. A failure is read before it is
  believed: `evals/results/failures.md` (not committed) holds the transcript of each.

## Cost

The platform bills simulated conversations by the turn. The first 117 came to $10.17, about
9 cents each, so three passes of the whole suite cost about $8. That was more than
expected and it used up the demo account's credit. The script now prints an estimate first and will
not start a run over a dollar without `YES=1`.

    make evals ONLY=smells_gas,wrong_number RUNS=1     # about 18 cents
    make evals YES=1                                   # every caller three times, about $8
