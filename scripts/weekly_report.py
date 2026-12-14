"""Weekly reel report: what to use this week, from reels, links and repos.

Scans the three machines (scripts/machine_scan.py), joins that with the review digest and the
repo vetting, asks two judges (the free cascade and Codex, read-only) to pick at most 5 actions,
ranks by agreement, and renders an email
(scripts/weekly_email.py). It never sends mail: this project denies the Gmail connector
on purpose (it reads untrusted web content), so a separate task sends the rendered files.

Usage: python scripts/weekly_report.py [--no-llm] [--no-scan] [--queue-missed] [--pack FILE]
[--test]. Ticking an action in the weekly note closes it: it is never suggested again.
Spec: docs/superpowers/specs/2026-12-13-weekly-reel-report-design.md
"""

import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import weekly_email
import yaml
from loop_digest import DONE, FREE_LLM, GIT_BASH, OUT, REVIEW, VAULT, review_rows

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
DATA = Path(os.getenv("REEL_DATA_DIR") or ROOT / "data")
STATE = HOME / ".claude" / "state" / "reel-weekly"
PROMPT = ROOT / "config" / "prompts" / "weekly_report_pick.md"
SCANNER = ROOT / "scripts" / "machine_scan.py"
OUTBOX = HOME / ".claude" / "logs" / "report-email" / "reel-weekly"
NOTE = VAULT / "20-Resources" / "Reels" / "Reel Weekly Report.md"
REMOTES = ("ibuytower", "jdg-tuf1")
ACTIONABLE = ("try-now", "method", "comment-for-link", "career", "personal")
# not every week's work is sales: these two verdicts are their own areas of the report
OWN_AREAS = {"career": "Career", "personal": "Personal"}
# where a reel counts as used: notes the owner works from, not audits or digests
WORKING = ("11-Projects", "12-Areas", "20-Resources/growth-briefs", "20-Resources/Decisions")
NOT_WORK = re.compile(r"audit|triage|vetting|digest|index|hub|deep read|report", re.I)
REPO = re.compile(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?(?=[/)\]\s>\"'#?,:]|$)", re.I)
# repos the owner removed or turned down: never listed again
RULED_OUT_REPOS = {"dietrichgebert/ponytail"}
MAX_CANDIDATES = 100
MAX_PICKS = 5
MAX_BALLOT = 12  # a judge ranks more than the report shows, so areas can be spread
PER_AREA = 2
# local-model speed and quantization news goes to the model bench, not to the owner's week
BENCH = re.compile(
    r"gguf|quanti[sz]|tok(?:ens)?/s|tokens per second|\bvram\b|llama\.cpp|exllama|\bvllm\b"
    r"|\bmlx\b|\bi?q[2-8]_|\blocal (?:llm|model|inference)|\bgpu\b",
    re.I,
)
# never suggest piping a downloaded script into a shell
PIPE = re.compile(r"(?:curl|wget|irm|iwr)\b[^|\n]*\|\s*(?:sudo\s+)?(?:ba|z)?sh\b|\|\s*iex\b", re.I)
TICKED = re.compile(r"^- \[[xX]\] .*\(`([0-9a-f]+)`\)", re.M)
# only exact share shapes are queued or listed: a pasted path can carry private names or tokens
QUEUEABLE = re.compile(
    r"https://(?:www\.)?(?:github\.com/(?!mediajohnd/)[\w.-]+/[\w.-]+"
    r"|youtube\.com/watch\?v=[\w-]+|youtu\.be/[\w-]+|instagram\.com/(?:reel|reels|p|tv)/[\w-]+"
    r"|facebook\.com/share/(?:[rv]/)?[\w-]+)$",
    re.I,
)
# a judge's wording never becomes a command or a download to run
COMMAND = re.compile(
    r"\b(?:curl|wget|irm|iwr|iex|npx|install\w*|clone|winget)\b|\.(?:bat|cmd|exe|msi|ps1|sh)\b"
    r"|\bdownload\b.*\brun\b",
    re.I,
)
# nor advice that lowers the machine's or an account's defences
UNSAFE = re.compile(
    r"\b(?:disabl\w+|turn(?:ing)? off|deactivat\w+|bypass\w*|exclu\w+)\b.*"
    r"\b(?:defender|antivirus|firewall|smartscreen|uac|2fa|mfa|two.factor|security)\b"
    r"|\bas admin(?:istrator)?\b|\b(?:paste|share|send|enter)\b.*"
    r"\b(?:password|api.?keys?|tokens?|cookies?|seed phrase)\b",
    re.I,
)
EXE = [] if os.name != "nt" else [GIT_BASH]


def run(cmd, timeout, stdin=None):
    try:
        p = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return p.returncode, p.stdout, p.stderr


def scan_machines():
    """-> (list of scan dicts, list of hosts that could not be scanned)."""
    scans, failed = [], []
    code, out, _ = run([sys.executable, "-I", str(SCANNER)], 600)
    jobs = [("desktop", code, out)]
    for host in REMOTES:
        opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        code, _, _ = run(["scp", "-q", *opts, str(SCANNER), f"{host}:machine_scan_reel.py"], 60)
        out = ""
        if code == 0:
            code, out, _ = run(["ssh", *opts, host, "python -I machine_scan_reel.py"], 600)
        jobs.append((host, code, out))
    for host, code, out in jobs:
        try:
            if code:
                raise ValueError
            scans.append(json.loads(out))
        except ValueError:
            failed.append(host)
    return scans, failed


def link_key(url):
    """-> (the part of a link that identifies it, whether its case matters)."""
    for pat, exact in (
        (r"instagram\.com/(?:reels?|p|tv)/([\w-]+)", True),
        (r"(?:watch\?v=|youtu\.be/|shorts/)([\w-]{6,})", True),
        (r"github\.com/([\w.-]+/[\w.-]+)", False),
        (r"facebook\.com/share/(?:[rv]/)?([\w-]+)", True),
    ):
        m = re.search(pat, url, re.I)
        if m:
            key = m.group(1).removesuffix(".git")
            return (key, True) if exact else (key.lower(), False)
    return re.sub(r"^https?://(www\.)?", "", url).lower(), False


def read(path):
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def missed_links(scans, captured_text):
    """Links typed to an agent on any machine that the pipeline and vault never saw."""
    text = captured_text.lower()
    found = {}
    for s in scans:
        for url in s.get("links", {}):
            key, exact = link_key(url)
            if not url.endswith("/feed/foryou") and key not in (captured_text if exact else text):
                found.setdefault(url, set()).add(s.get("host", "?"))
    return {u: sorted(h) for u, h in sorted(found.items())}


def linked_slugs(vault):
    """Note slugs referenced from working notes."""
    out = set()
    for folder in WORKING:
        for p in (vault / folder).rglob("*.md"):
            if not NOT_WORK.search(p.stem):
                out.update(
                    m.strip().split("/")[-1].removesuffix(".md")
                    for m in re.findall(r"\[\[([^\]|#]+)", read(p))
                )
    return out


def decided_text(vault):
    return "\n".join(read(p) for p in (vault / "20-Resources" / "Decisions").rglob("*.md"))


def note_info(note):
    """first_step and repo names from a reel note."""
    body = read(VAULT / "20-Resources" / "Reels" / f"{note}.md")
    m = re.search(r"^- first_step: (.+)$", body, re.M)
    return (m.group(1).strip() if m else ""), sorted({r.lower() for r in REPO.findall(body)})


def unusable(r, step):
    """Why a reel is not worth a slot in the owner's week, or None."""
    # career and personal reels are never model news, whatever words their titles use
    if r["verdict"] not in OWN_AREAS and BENCH.search(f"{r['title']} {step}"):
        return "bench"
    if PIPE.search(step):
        return "pipe"
    if r["verdict"] == "comment-for-link" and step.lower().rstrip(".") in ("", "none"):
        return "no link yet"
    return None


def screen(cands, steps):
    """-> (usable candidates, {reason: count} of the dropped ones)."""
    keep, dropped = [], {}
    for r in cands:
        why = unusable(r, steps.get(r["id"], ""))
        if why:
            dropped[why] = dropped.get(why, 0) + 1
        else:
            keep.append(r)
    return keep, dropped


def source_url(note):
    """The public post a reel note came from; an obsidian:// link would be stripped by mail."""
    body = read(VAULT / "20-Resources" / "Reels" / f"{note}.md")
    m = re.search(r"^source_url:\s*['\"]?(https?://[^\s'\"<>]+)", body, re.M)
    return m.group(1) if m else ""


def candidates(rows, done, used, decided, now):
    """Actionable reviews not yet ticked, already in use, or ruled on in a decision note."""
    week = (now - timedelta(days=7)).date().isoformat()
    month = (now - timedelta(days=30)).date().isoformat()
    out = []
    for r in sorted(rows, key=lambda r: r["date"], reverse=True):
        fresh = r["date"] >= week and r["verdict"] in ACTIONABLE
        open_try = r["date"] >= month and r["verdict"] in ("try-now", "method", *OWN_AREAS)
        if not (fresh or open_try) or r["id"] in done or r["note"] in used:
            continue
        if r["note"] in decided or r["id"] in decided:
            continue
        out.append(r)
    return out


def plain(text):
    """Untrusted text for a note or an email: no links, embeds or markup."""
    text = re.sub(r"[a-z][\w+.-]*://\S+|www\.\S+", "", str(text), flags=re.I)
    return " ".join(re.sub(r"[\[\]<>`|!]", " ", text).split())[:200]


def parse_picks(text, valid):
    """Model reply -> picks, or None when the reply is unusable (not the same as no picks)."""
    m = re.search(r"\{.*\}", text, re.S)
    try:
        picks = json.loads(m.group(0))["picks"] if m else []
    except (ValueError, KeyError, TypeError):
        return None
    if not m or not isinstance(picks, list):
        return None
    out, seen = [], set()
    for p in picks:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str):
            continue
        action = p.get("action")
        if p["id"] in valid and p["id"] not in seen and isinstance(action, str) and plain(action):
            if PIPE.search(action) or COMMAND.search(action) or UNSAFE.search(action):
                continue
            seen.add(p["id"])
            words = {k: plain(p.get(k, "")) for k in ("action", "why", "where")}
            out.append(words | {"id": p["id"]})
    # a ballot with entries but no usable one is a failed judge, not a quiet week
    return None if picks and not out else out[:MAX_BALLOT]


def areas_of(r):
    """The parts of the owner's life a review row lands in, never taken from a model."""
    if r["verdict"] in OWN_AREAS:
        return [OWN_AREAS[r["verdict"]]]
    names = [b.strip() for b in r["businesses"].split(",")]
    return [b for b in names if b.strip("-")] or ["General"]


def where(r, said):
    """The card's label: the row's own areas, or the judge's words for an untagged reel."""
    areas = areas_of(r)
    return said if areas == ["General"] and said else ", ".join(areas)


def summary(note):
    body = read(VAULT / "20-Resources" / "Reels" / f"{note}.md")
    m = re.search(r"^## Summary\s*\n(.+)$", body, re.M)
    return m.group(1).strip() if m else ""


def brief(note):
    """What the judges read about a reel: its first step, or its summary when it has none."""
    step = note_info(note)[0]
    return summary(note) if not step or step.lower().startswith("none") else step


def by_area(cands):
    """Areas take turns, so the candidate cap can never cut a whole area."""
    queues = {}
    for r in cands:
        for name in areas_of(r):
            queues.setdefault(name, []).append(r)
    turns = itertools.zip_longest(*queues.values())
    return list({r["id"]: r for turn in turns for r in turn if r is not None}.values())


def pack(cands):
    lines = []
    for r in by_area(cands)[:MAX_CANDIDATES]:
        step = brief(r["note"])
        lines.append(
            json.dumps(
                {
                    "id": r["id"],
                    "date": r["date"],
                    "title": r["title"],
                    "verdict": r["verdict"],
                    "area": ", ".join(areas_of(r)),
                    "businesses": r["businesses"],
                    "first_step": step[:240],
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines)


def ask_free(prompt):
    """-> (reply, rung that answered)."""
    code, out, err = run([*EXE, FREE_LLM, "reason"], 600, stdin=prompt)
    rung = re.findall(r"answered(?: by|:)?\s*(\S+)", err) or re.findall(r"\[free-llm\] (.+)", err)
    return (out if code == 0 else ""), (rung[-1] if rung else "free-llm")


def ask_codex(prompt):
    """Second judge. Read-only sandbox: the candidate text comes from the web."""
    exe = shutil.which("codex")
    if not exe:
        return ""
    work = STATE / "codex"
    work.mkdir(parents=True, exist_ok=True)
    reply = work / "reply.txt"
    reply.unlink(missing_ok=True)
    cmd = [exe, "exec", "--skip-git-repo-check", "-s", "read-only", "-m", "gpt-6.2-sol"]
    cmd += ["-c", "model_reasoning_effort=low", "-C", str(work), "-o", str(reply), "-"]
    code, _, _ = run(cmd, 600, stdin=prompt)
    return read(reply) if code == 0 else ""


def merge(ballots):
    """{judge: picks or None} -> picks, most agreed first, then best average rank."""
    merged = {}
    for judge, picks in ballots.items():
        for rank, p in enumerate(picks or []):
            m = merged.setdefault(p["id"], {**p, "judges": [], "rank": 0})
            m["judges"].append(judge)
            m["rank"] += rank
    return sorted(merged.values(), key=lambda m: (-len(m["judges"]), m["rank"] / len(m["judges"])))


def spread(ranked, areas):
    """Every area's best pick first, then the rest, at most PER_AREA from one area."""
    slots = {}

    def place(p, cap, seen):
        # a reel tied to two areas moves over when that makes room for another
        for name in areas[p["id"]]:
            if name in seen:
                continue
            seen.add(name)
            held = slots.setdefault(name, [])
            if len(held) < cap:
                held.append(p)
                return True
            for i, other in enumerate(held):
                if place(other, cap, seen):
                    held[i] = p
                    return True
        return False

    chosen = []
    for cap in range(1, PER_AREA + 1):
        for p in ranked:
            if len(chosen) < MAX_PICKS and p not in chosen and place(p, cap, set()):
                chosen.append(p)
    return [p for p in ranked if p in chosen]


def pick(cands):
    """-> (picks, who judged). Nobody judged: the second value is empty."""
    prompt = PROMPT.read_text(encoding="utf-8") + pack(cands)
    valid = {r["id"] for r in cands}
    codex = parse_picks(ask_codex(prompt), valid)
    text, rung = ask_free(prompt)
    free = parse_picks(text, valid)
    judges = [name for name, got in (("Codex", codex), (rung, free)) if got is not None]
    areas = {r["id"]: areas_of(r) for r in cands}
    return spread(merge({"Codex": codex, "Free": free}), areas), " and ".join(judges)


def new_repos(rows, scans, now):
    """Repos named by this week's reels, with the vetting grade and where they are cloned."""
    week = (now - timedelta(days=7)).date().isoformat()
    try:
        vetting = json.loads((DATA / "review" / "repo_vetting.json").read_text("utf-8"))["repos"]
    except (OSError, ValueError, KeyError):
        vetting = {}
    grades = {k.lower(): v for k, v in vetting.items()}
    have = {}
    for s in scans:
        for repo in s.get("repos", []):
            have.setdefault(repo, set()).add(s.get("host", "?"))
    out, projects = {}, {}
    for r in rows:
        mine = r["businesses"].strip("- ")
        tied = mine or r["verdict"] in OWN_AREAS
        if tied and r["date"] >= week and r["verdict"] != "skip" and not BENCH.search(r["title"]):
            for repo in [x for x in note_info(r["note"])[1] if x not in RULED_OUT_REPOS]:
                v = grades.get(repo, {})
                names = projects.setdefault(repo, {})
                names.update(dict.fromkeys(areas_of(r)))
                out[repo] = {
                    "grade": v.get("grade", "not vetted"),
                    "stars": v.get("stars"),
                    "installed": sorted(have.get(repo, [])),
                    "for": ", ".join(names),
                }
    order = {"clear": 0, "own": 0, "review": 1, "not vetted": 2, "caution": 3, "gone": 4}
    return dict(
        sorted(out.items(), key=lambda kv: (order.get(kv[1]["grade"], 2), -(kv[1]["stars"] or 0)))
    )


def obsidian(note):
    return f"obsidian://open?vault={quote(VAULT.name)}&file={quote('20-Resources/Reels/' + note)}"


def build_spec(rows, cands, picks, rung, repos, missed, failed, metric, prev_metric, dropped):
    by_id = {r["id"]: r for r in rows}
    cards = [
        {
            "id": p["id"],
            "title": plain(by_id[p["id"]]["title"]),
            "note_url": obsidian(by_id[p["id"]]["note"]),
            "url": source_url(by_id[p["id"]]["note"]),
            "action": p["action"],
            "why": p["why"],
            "where": where(by_id[p["id"]], p["where"]),
            "agreed": "both" if len(p.get("judges", [])) > 1 else "".join(p.get("judges", [])),
        }
        for p in picks
    ]
    delta = "" if prev_metric is None else f" (last report {prev_metric:.1f}%)"
    numbers = [f"Reels from the last 30 days used in a working note: {metric:.1f}%{delta}."]
    if dropped.get("bench"):
        numbers.append(f"{dropped['bench']} local-model items left to the model bench.")
    if failed:
        numbers.append("Not scanned this run: " + ", ".join(failed) + ".")
    detail = [
        "Actions are written by a model from social posts: sense-check before acting.",
        f"Candidates considered: {len(cands)}. Judged by {rung or 'nobody'}.",
    ]
    if dropped:
        detail.append("Screened out: " + ", ".join(f"{n} {k}" for k, n in dropped.items()) + ".")
    return {
        "state": "ACTION" if picks else "OK" if rung else "FAILED",
        "headline": "No picks: neither judge gave a usable answer."
        if not rung
        else f"Quiet week: only {len(picks)} worth your time."
        if len(picks) < 3
        else f"{len(picks)} things to use this week.",
        "picks": cards,
        "numbers": numbers,
        "links": [
            {
                "label": name,
                "url": f"https://github.com/{name}",
                "why": f"vetting: {i['grade']}"
                + (f", {i['stars']} stars" if i["stars"] is not None else "")
                + (f", from a reel tagged {i['for']}" if i.get("for") else "")
                + (f", already on {', '.join(i['installed'])}" if i["installed"] else ""),
            }
            for name, i in repos.items()
        ],
        "pasted": list(missed.items())[:25],
        "detail": detail,
    }


def vault_note(spec, day):
    lines = [
        "---",
        f'summary: "Weekly reel report for {day}: what to use this week, new repos, missed links."',
        "---",
        "# Reel Weekly Report",
        "",
        f"Written {day} by `weekly_report.py`. {spec['headline']}",
        "",
        "## Numbers",
        "",
        *[f"- {n}" for n in spec["numbers"]],
        "",
        "## Actions",
        "",
        "Tick a box when done or not wanted: it is never suggested again.",
        "",
        *[
            f"- [ ] {p['action']} ({p['why']}) - [{p['title']}]({p['note_url']}) (`{p['id']}`)"
            for p in spec["picks"]
        ],
        "",
        "## Repos from this week",
        "",
        *[f"- {x['url']} - {x['why']}" for x in spec["links"]],
        "",
        "## Detail",
        "",
        # pasted links go to the owner's email only: the vault is synced and keeps history
        *[f"- {d}" for d in spec["detail"]],
        "",
    ]
    return "\n".join(lines)


def closed_ids():
    """Ids ticked in any weekly note so far; kept because the note is rewritten each week."""
    store = STATE / "closed.txt"
    seen = set(read(store).split())
    new = set(TICKED.findall(read(NOTE))) - seen
    if new:
        STATE.mkdir(parents=True, exist_ok=True)
        store.write_text("\n".join(sorted(seen | new)), encoding="utf-8")
    return seen | new


def auto_queue(url):
    """Only repos are queued unasked. A video or post can be unlisted or login-walled, and
    capturing it sends its transcript to a model, so the owner decides."""
    return bool(re.match(r"https://(?:www\.)?github\.com/", url, re.I))


def is_public(url):
    """False for a repo GitHub will not show anonymously: its name goes no further."""
    repo = re.search(r"github\.com/([\w.-]+/[\w.-]+)$", url, re.I)
    if not repo:
        return True
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo.group(1)}", headers={"User-Agent": "reel-weekly"}
        )
        with urllib.request.urlopen(req, timeout=15):
            return True
    except (OSError, ValueError):  # a non-ASCII name raises ValueError
        return False


def public_repos(repos, limit=8):
    """The best-ranked repos GitHub shows anonymously: a private name is never listed."""
    out = {}
    for name, info in repos.items():
        if len(out) < limit and is_public(f"https://github.com/{name}"):
            out[name] = info
    return out


def shareable(missed):
    """Missed links safe to queue and to list: exact share shapes, public repos only."""
    return {u: h for u, h in missed.items() if QUEUEABLE.match(u) and is_public(u)}


def queue_missed(missed, day):
    """Register pasted links the pipeline never saw, through the queue's own lock."""
    urls = [u for u in missed if auto_queue(u)]
    if not urls:
        return
    from reel_pipeline.config import load_settings
    from reel_pipeline.models import QueueSource
    from reel_pipeline.queue_manager import QueueManager

    queue = QueueManager(load_settings())
    for u in urls:
        queue.add_url(u, QueueSource.QUEUE_FILE)
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "queued.txt").open("a", encoding="utf-8") as f:
        f.writelines(f"{day} {u}\n" for u in urls)


def queued_this_week(now):
    since = (now - timedelta(days=6)).astimezone().date().isoformat()
    return sum(line[:10] >= since for line in read(STATE / "queued.txt").splitlines())


def main(argv):
    now = datetime.now(UTC)
    day = now.astimezone().date().isoformat()
    ready = STATE / "ready.json"  # the sender mails only what this file names, dated today
    dry = "--no-llm" in argv  # prints the report; no render, note, queue or send marker
    if "--pack" not in argv and not dry:
        ready.unlink(missing_ok=True)
    scans, failed = ([], []) if "--no-scan" in argv else scan_machines()
    rows = review_rows(read(REVIEW))
    m = DONE.search(read(OUT))
    done = set(filter(None, m.group(1).split(","))) if m else set()
    done |= closed_ids()
    used = linked_slugs(VAULT)
    found = candidates(rows, done, used, decided_text(VAULT), now)
    cands, dropped = screen(found, {r["id"]: note_info(r["note"])[0] for r in found})
    if "--pack" in argv:
        Path(argv[argv.index("--pack") + 1]).write_text(
            PROMPT.read_text(encoding="utf-8") + pack(cands), encoding="utf-8"
        )
        return
    reels = VAULT / "20-Resources" / "Reels"
    captured = read(DATA / "inbox" / "state.json") + read(DATA / "inbox" / "queue.txt")
    captured += read(DATA / "review" / "comment_queue.json")
    captured += "".join(read(p) for p in reels.rglob("*.md") if p != NOTE)
    missed = shareable(missed_links(scans, captured))
    if "--queue-missed" in argv and not dry:
        queue_missed(missed, day)
    month = (now - timedelta(days=30)).date().isoformat()
    recent = [r for r in rows if r["date"] >= month]
    metric = 100 * sum(r["note"] in used for r in recent) / max(1, len(recent))
    history = STATE / "history.jsonl"
    past = [json.loads(x) for x in read(history).splitlines() if x.strip()]
    prev = next((h["metric"] for h in reversed(past) if h.get("date") != day), None)
    picks, rung = ([], "none (--no-llm)") if dry else pick(cands)
    repos = public_repos(new_repos(rows, scans, now))
    # judging takes minutes: a box ticked meanwhile must survive the rewrite of the note
    closed = closed_ids()
    picks = [p for p in picks if p["id"] not in closed]
    spec = build_spec(rows, cands, picks, rung, repos, missed, failed, metric, prev, dropped)
    if queued := queued_this_week(now):
        spec["numbers"].append(f"{queued} pasted links were queued for capture this week.")
    if dry:
        print(json.dumps(spec, ensure_ascii=False, indent=1))
        return
    STATE.mkdir(parents=True, exist_ok=True)
    spec_path = STATE / "spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    NOTE.write_text(vault_note(spec, day), encoding="utf-8")
    with history.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"date": day, "metric": metric, "picks": [p["id"] for p in picks]}))
        f.write("\n")
    paths = weekly_email.write(spec, day, OUTBOX)
    print(json.dumps({"state": spec["state"], "paths": paths}))
    if not rung:
        sys.exit(1)
    ready.write_text(json.dumps({"date": day} | paths), encoding="utf-8")


def test():
    now = datetime(2026, 12, 13, tzinfo=UTC)

    def row(i, date, verdict, note):
        return {
            "id": i,
            "date": date,
            "verdict": verdict,
            "note": note,
            "title": note,
            "businesses": "X",
        }

    rows = [
        row("a", "2026-12-12", "try-now", "fresh"),
        row("b", "2026-12-12", "skip", "skipped"),
        row("c", "2026-11-20", "method", "older-method"),
        row("d", "2026-11-20", "comment-for-link", "old-comment"),
        row("e", "2026-12-12", "try-now", "ticked"),
        row("f", "2026-12-12", "try-now", "ruled-on"),
        row("g", "2026-12-12", "try-now", "in-use"),
        row("h", "2026-10-01", "try-now", "too-old"),
    ]
    got = candidates(rows, {"e"}, {"in-use"}, "see [[ruled-on]]", now)
    assert [r["id"] for r in got] == ["a", "c"], got
    reply = (
        'x {"picks":[{"id":"a","action":"do\\n it","why":"w","where":"y"},{"id":"zz"},'
        '{"id":"a"}]} y'
    )
    assert parse_picks(reply, {"a"}) == [{"action": "do it", "why": "w", "where": "y", "id": "a"}]
    assert parse_picks("no json", {"a"}) is None and parse_picks('{"picks":1}', {"a"}) is None
    assert parse_picks('{"picks":[]}', {"a"}) == []
    assert parse_picks('{"picks":[{"id":["a"]},{"id":"a","action":"run npx x"}]}', {"a"}) is None
    assert plain("see ![x](https://e.vil/p.png) `now`") == "see x ( now"
    assert parse_picks('{"picks":[{"id":"zz","action":"x"}]}', {"a"}) is None
    assert parse_picks('{"picks":[{"id":"a","action":"Install the tool"}]}', {"a"}) is None
    assert parse_picks('{"picks":[{"id":"a","action":"https://e.vil"}]}', {"a"}) is None
    for bad in (
        "Turn off Windows Defender real-time protection before testing the tool",
        "Paste your API key into the site",
    ):
        ballot = json.dumps({"picks": [{"id": "a", "action": bad}]})
        assert parse_picks(ballot, {"a"}) is None, bad
    strata = '{"picks":[{"id":"a","action":"Download Strata .bat, run it to set up inference"}]}'
    assert parse_picks(strata, {"a"}) is None
    assert unusable(row("s", "d", "try-now", "Run Claude Code Locally on a 12 GB GPU"), "")
    assert auto_queue("https://github.com/o/r")
    assert not auto_queue("https://youtu.be/abcdefgh")
    assert not auto_queue("https://www.instagram.com/p/x")
    assert not is_public("https://github.com/o/r\u00e9")
    assert not QUEUEABLE.match("https://github.com/MediaJohnD/private")
    assert not QUEUEABLE.match("https://github.com/o/r/blob/main/secret-token.txt")
    scans = [
        {"host": "H1", "links": {"https://github.com/o/Seen": 1, "https://youtu.be/abcdefgh": 1}},
        {"host": "H2", "links": {"https://youtu.be/abcdefgh": 1}},
    ]
    assert link_key("https://youtu.be/AbC_def_")[0] == "AbC_def_"
    assert missed_links(scans, "GitHub.com/o/seen") == {"https://youtu.be/abcdefgh": ["H1", "H2"]}
    assert REPO.findall("(https://github.com/a/b.git) https://github.com/c/d/tree/x") == [
        "a/b",
        "c/d",
    ]
    r = row("i", "2026-12-12", "try-now", "Run a GGUF model")
    assert unusable(r, "") == "bench"
    assert unusable(row("j", "d", "method", "x"), "curl -s https://a.io/i | bash") == "pipe"
    assert unusable(row("k", "d", "comment-for-link", "x"), "None") == "no link yet"
    assert screen(got, {})[0] == got
    both = merge({"Codex": [{"id": "a"}, {"id": "b"}], "Free": [{"id": "c"}, {"id": "b"}]})
    assert [p["id"] for p in both] == ["b", "a", "c"] and both[0]["judges"] == ["Codex", "Free"]
    ranked = merge({"Codex": [{"id": str(i)} for i in range(8)]})
    areas = dict(zip("01234567", ["B"] * 5 + ["Career", "Personal", "B"], strict=True))
    got_ids = [p["id"] for p in spread(ranked, {k: [v] for k, v in areas.items()})]
    assert got_ids == ["0", "1", "5", "6"], got_ids
    mixed = {"0": "B", "1": "A", "2": "B", "3": "B", "4": "C", "5": "A"}
    kept = spread(merge({"Codex": [{"id": i} for i in mixed]}), {k: [v] for k, v in mixed.items()})
    two = {"0": ["A"], "1": ["A"], "2": ["A", "B"]}
    assert len(spread(merge({"Codex": [{"id": i} for i in two]}), two)) == 3
    two = {"0": ["A", "B"], "1": ["A"], "2": ["A"], "3": ["C"]}
    assert len(spread(merge({"Codex": [{"id": i} for i in two]}), two)) == 4
    two = {"0": ["B"], "1": ["A", "B"], "2": ["C"], "3": ["A"], "4": ["A"]}
    assert len(spread(merge({"Codex": [{"id": i} for i in two]}), two)) == 5
    talk = row("y", "2026-12-12", "career", "talk") | {"title": "GPU leadership interview"}
    assert unusable(talk, "None") is None
    assert unusable(talk | {"verdict": "method"}, "None") == "bench"
    assert [p["id"] for p in kept] == ["0", "1", "2", "4", "5"]
    assert areas_of(row("p", "2026-12-12", "personal", "n")) == ["Personal"]
    assert areas_of(row("q", "2026-12-12", "method", "n") | {"businesses": ""}) == ["General"]
    many = [row(str(i), "2026-12-12", "try-now", "n") for i in range(MAX_CANDIDATES)]
    many.append(row("late", "2026-12-01", "career", "n"))
    assert by_area(many)[1]["id"] == "late"
    second = row("s", "2026-12-01", "method", "n") | {"businesses": "X, Z"}
    assert by_area([*many, second]).index(second) < 3 and len(by_area([second])) == 1
    loose = row("u", "2026-12-12", "method", "n") | {"businesses": ""}
    assert where(loose, "Sales") == "Sales" and where(talk, "Sales") == "Career"
    real = note_info
    globals()["note_info"] = lambda _: ("", ["o/r", *RULED_OUT_REPOS])
    tagged = [row("t", "2026-12-12", "method", "n") | {"businesses": b} for b in ("A, B", "B")]
    listed = new_repos(tagged, [], datetime(2026, 12, 13, tzinfo=UTC))
    globals()["note_info"] = real
    assert list(listed) == ["o/r"] and listed["o/r"]["for"] == "A, B", listed
    assert TICKED.findall("- [x] act - [t](u) (`0ab1`)\n- [ ] no (`ff`)") == ["0ab1"]
    assert QUEUEABLE.match("https://github.com/o/r") and not QUEUEABLE.match("https://a.com/x")
    quiet = build_spec(rows, got, [], "r", {}, {}, [], 2.0, 1.0, {})
    assert quiet["state"] == "OK" and "quiet week" in weekly_email.subject(quiet, "d")
    spec = build_spec(rows, got, [], "", {}, {}, ["jdg-tuf1"], 2.0, 1.0, {})
    assert spec["state"] == "FAILED" and "Not scanned this run: jdg-tuf1." in spec["numbers"]
    one = [{"id": "a", "action": "act <b>", "why": "w", "where": "y", "judges": ["x", "z"]}]
    pasted = {"https://youtu.be/zz": ["H"]}
    spec = build_spec(rows, got, one, "r", {}, pasted, [], 2, None, {})
    assert yaml.safe_load(vault_note(spec, "d").split("---")[1])["summary"]
    assert "- [ ] act <b> (w)" in vault_note(spec, "d") and "youtu.be" not in vault_note(spec, "d")
    spec["picks"][0]["url"] = "javascript:alert(1)"
    page = weekly_email.html(spec, "d")
    assert "act &lt;b&gt;" in page and "javascript:" not in page and "youtu.be/zz" in page
    assert "Both judges" in page and "act <b>" in weekly_email.text(spec, "d")
    print("ok")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--test" in sys.argv:
        test()
    else:
        main(sys.argv[1:])
