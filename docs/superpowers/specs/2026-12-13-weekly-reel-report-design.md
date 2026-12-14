# Weekly reel report: design

Date: 2026-12-13. Status: built; reviewed by Codex per the owner's standing rule.

## Intent

The owner saves many good reels, links and repos and uses few of them. The 2026-12-08 audit found
1.9 to 2.8 percent of saved items linked from a working note: capture works, the last step fails.
A weekly message must say what to use this week, in five lines or fewer.

## Goals

- One weekly report: at most 5 actions, each 30 minutes or less, verdict first, detail last.
- Scan the three machines first: what is already installed, and links pasted to agents that never
  reached the pipeline.
- Two independent judges; agreement ranks first and is shown.
- Closed loop: a ticked action never returns.

## Non-goals and anti-goals

- No installing, cloning or running of anything named in a reel.
- Never tell the owner to save less.
- No mail sent from this repo: the project denies the Gmail connector because it reads untrusted
  web content. That rule stays.

## Constraints

- Free models first; no new paid service. Candidate text is untrusted data.
- Scanner reads only URLs on share and repo hosts, query strings stripped, never message text.
- Only exact share shapes are queued or listed; own repos never, other repos only when GitHub
  shows them anonymously. Only repos are queued unasked. Video and social links can be unlisted or
  login-walled, so they are listed for the owner. Judge text is stripped of links and markup; commands drop the pick.
- Machines are Windows. Duet's cloud computer is not reachable from here and holds no keys by
  design, so it is covered only by what it left in the vault.

## Approaches

1. **Script in this repo, rendered files, separate sender (picked).** Testable code, reuses the
   review digest, repo vetting and `scripts/weekly_email.py`; sending stays outside the project that
   reads web content. Cost: two schedules.
2. A scheduled agent prompt that reads the vault and writes the email. Least code, but it gives an
   agent with Gmail access a week of untrusted text, and nothing is testable.
3. A section in the existing Loop Digest. No new schedule, but the digest is already long and is
   not read as a to-do list, which is the failure being fixed.

## Parts

- `scripts/machine_scan.py`: inventory of one machine as JSON; copied to the others over ssh.
- `scripts/weekly_report.py`: candidates, screening, two judges, merge, spec, vault note,
  render, missed-link queueing.
- `config/prompts/weekly_report_pick.md`: the action filter and the judge rules.
- Windows task `Reel Weekly Report`, Monday 06:30: runs `run-weekly.bat`.
- Claude scheduled task `reel-weekly-report-send`, Monday 07:30: sends the rendered files to the
  owner's own address, unchanged.

## Screening (from the three-model comparison)

Dropped before judging: local-model speed and quantization items (they belong to the model bench),
steps that pipe a downloaded script into a shell, and comment-for-link items with no first step.
Prompt rules: Windows only, no assumed CRM facts, income claims are unproven.

## Failure behavior

A machine that cannot be scanned is named in the report. If one judge fails the other decides;
if both fail the report says so and the run exits 1. The sender mails only the files named in
`ready.json`, written after a complete render and dated today, and treats them as opaque data.

## Change, 2026-12-14

Three judges (Codex, Opus, Groq) replace the Codex and free-cascade pair. The cascade fell
through to a local model when the list was too big for Groq, and ties went to Codex. Picks are
also written into the priorities note, repo uses are written by Opus from each repo's own
description, and the Windows task starts at 05:00.
