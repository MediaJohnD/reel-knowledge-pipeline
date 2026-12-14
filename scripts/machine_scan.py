"""Inventory one machine: links John typed to agents, repos cloned, tools installed.

Prints JSON. Only URLs on share/repo hosts leave this script (query strings stripped),
never message text.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

HOME = Path.home()
SINCE = time.time() - 90 * 86400
SINCE_ISO = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(SINCE))
URL = re.compile(r"https?://[^\s\"'<>)\]}|`\\]+")
HOSTS = re.compile(
    r"^https?://(?:www\.|m\.)?(instagram\.com/(?:reel|reels|p|tv)/|github\.com/[\w.-]+/[\w.-]+"
    r"|youtube\.com/(?:watch|shorts)|youtu\.be/|tiktok\.com/|threads\.(?:net|com)/|x\.com/\w+/status/"
    r"|linkedin\.com/(?:posts|feed)/|facebook\.com/(?:reel|share)/)",
    re.I,
)


def clean(u):
    u = u.rstrip(".,;:!*_")
    if "youtube.com/watch" in u:
        m = re.search(r"[?&]v=([\w-]{6,})", u)
        return f"https://www.youtube.com/watch?v={m.group(1)}" if m else ""
    return u.split("?")[0].split("#")[0].rstrip("/")


def typed_text(rec):
    """Text a human typed, from a Claude Code or Codex transcript record."""
    if rec.get("isSidechain") or rec.get("isMeta"):
        return ""
    if rec.get("type") == "user":
        c = rec.get("message", {}).get("content")
    else:
        p = rec.get("payload") or {}
        if p.get("type") != "user_message":
            return ""
        c = p.get("message")
    if isinstance(c, list):
        c = "\n".join(
            b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"
        )
    if not isinstance(c, str):
        return ""
    # machine-written prompts (tasks, hooks, long briefs) are not John sharing a link
    if c.lstrip().startswith("<") or "<scheduled-task" in c or len(c) > 3000:
        return ""
    return c


def links():
    found = {}
    for root in (HOME / ".claude/projects", HOME / ".codex/sessions"):
        for f in root.rglob("*.jsonl") if root.is_dir() else []:
            try:
                if f.stat().st_mtime < SINCE or "subagents" in f.parts:
                    continue
                with f.open(encoding="utf-8", errors="ignore") as fh:
                    for line in fh:
                        if "http" not in line:
                            continue
                        try:
                            rec = json.loads(line)
                            text = typed_text(rec)
                        except (ValueError, AttributeError):
                            continue
                        # a resumed session keeps old messages in a recently changed file
                        if str(rec.get("timestamp") or SINCE_ISO) < SINCE_ISO:
                            continue
                        for u in URL.findall(text):
                            u = clean(u)
                            if u and HOSTS.match(u):
                                found[u] = found.get(u, 0) + 1
            except OSError:
                continue
    return found


def run(*argv):
    exe = shutil.which(argv[0])
    if not exe:
        return []
    try:
        r = subprocess.run(
            [exe, *argv[1:]], capture_output=True, text=True, timeout=60, errors="ignore"
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [x.strip() for x in r.stdout.splitlines() if x.strip()]


def repos():
    out = set()
    skip = {"AppData", "node_modules", ".cache", "Library"}
    for base, dirs, _ in os.walk(HOME):
        depth = len(Path(base).relative_to(HOME).parts)
        if ".git" in dirs:
            try:
                cfg = (Path(base) / ".git/config").read_text("utf-8", "ignore")
                for m in re.finditer(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?\s*$", cfg, re.M):
                    out.add(m.group(1).lower())
            except OSError:
                pass
        dirs[:] = [] if depth >= 4 else [d for d in dirs if d not in skip and d != ".git"]
    return sorted(out)


def names(p):
    return sorted(x.name for x in p.iterdir()) if p.is_dir() else []


def plugins():
    try:
        data = json.loads((HOME / ".claude/plugins/installed_plugins.json").read_text("utf-8"))
        return sorted(data.get("plugins", {}))
    except (OSError, ValueError):
        return []


print(
    json.dumps(
        {
            "host": socket.gethostname(),
            "links": links(),
            "repos": repos(),
            "skills": sorted(set(names(HOME / ".claude/skills") + names(HOME / ".codex/skills"))),
            "plugins": plugins(),
            "uv_tools": run("uv", "tool", "list"),
            "npm_global": run("npm", "ls", "-g", "--depth=0", "--parseable"),
            "docker_images": run("docker", "images", "--format", "{{.Repository}}"),
        }
    )
)
