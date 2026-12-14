# Use the Saved Links Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this
> plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Saved reels, links and repos get used, not only captured.

**Architecture:** The Monday report (`scripts/weekly_report.py`) is judged by Codex, Opus and Groq
(`scripts/weekly_judges.py`), writes its picks into the note the owner plans from, and renders an
email that a separate task sends.

**Tech Stack:** Python 3.12, Task Scheduler, the Gmail connector, Obsidian.

**Spec:** `docs/superpowers/specs/2026-12-13-weekly-reel-report-design.md`

## Global Constraints

- At most 5 actions, at most 2 from one area, at most 2 that only one judge picked, per judge.
- A judge that does not answer is named in the report and never replaced by a weaker model.
- The script never sends mail.

## Review Focus

- A marked block the owner edited is left untouched.
- A box ticked while the run is judging is still recorded.
- One judge answering alone supplies at most 2 picks.

---

### Task 1: Three judges, none dominant (done 2026-12-14)

- [x] Judges module, Groq list split to fit its limit, neutral ties, solo cap, self-tests.

### Task 2: Picks where the owner works (done 2026-12-14)

- [x] Marked block in `10-Command Centers/Current Priorities.md`; a tick there retires the reel.
- [x] Repo section names the project and a first step; repos with no use are dropped.
- [x] Ticked count of the previous report printed first.
- [x] Agent Inbox note links added to the pasted-link check.

### Task 3: Delivery (owner steps)

- [ ] Merge the pull request, then update the main checkout (the Monday task runs from it).
- [ ] On the `reel-weekly-report-send` task page, pick a folder that allows Gmail.

### Task 4: Review on 2027-01-11

- [ ] Read four reports' ticked counts. None ticked: set `MAX_PICKS = 1`. Report which judges
  picked the ticked actions; the three judges stay unless John changes them.
