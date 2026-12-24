"""The weekly report as an email: subject, plain text and HTML.

Direction: a one-page shift card. Read the number, do card 1, stop. Swiss minimal, one blue
accent, system fonts (mail clients drop web fonts), table layout with inline styles, one column so
it reads the same on a phone. Colors pass WCAG AA in light and dark.
"""

from html import escape

SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
INK, MUTED, BLUE, LINE, PAGE, CARD = (
    "#0F172A",
    "#475569",
    "#1D4ED8",
    "#D8DEEA",
    "#F3F5F9",
    "#FFFFFF",
)
# chip background and text
AGREED, SINGLE = ("#DBE6FF", "#1E3A8A"), ("#EEF1F6", "#334155")

DARK = """
@media (prefers-color-scheme: dark) {
  .page { background:#0B1020 !important; }
  .card { background:#151C2E !important; border-color:#2C3854 !important; }
  .ink { color:#EEF2FA !important; }
  .muted { color:#B4BFD4 !important; }
  .link { color:#9DB8FF !important; }
  .btn { background:#1D4ED8 !important; color:#FFFFFF !important; }
  .agreed { background:#22356E !important; color:#DCE6FF !important; }
  .single { background:#252F47 !important; color:#C9D3E8 !important; }
  .rule { border-color:#2C3854 !important; }
}
@media (max-width:480px) {
  .pad { padding-left:16px !important; padding-right:16px !important; }
  .btn { display:block !important; text-align:center !important; }
}
"""


def web(url):
    """Only web links become links; mail clients strip other schemes anyway."""
    return url if str(url).startswith(("https://", "http://")) else ""


def _p(text, cls="muted", size=14, color=MUTED, extra=""):
    style = f"margin:0;font:400 {size}px/1.55 {SANS};color:{color};{extra}"
    return f'<p class="{cls}" style="{style}">{text}</p>'


def _h2(text):
    style = f"margin:28px 0 10px;font:700 16px/1.3 {SANS};color:{INK}"
    return f'<h2 class="ink" style="{style}">{escape(text)}</h2>'


def _link(url, label):
    style = f"color:{BLUE};text-decoration:underline"
    return f'<a class="link" href="{escape(url)}" style="{style}">{escape(label)}</a>'


def _card(inner):
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="margin:0 0 12px"><tr>'
        f'<td class="card" style="background:{CARD};border:1px solid {LINE};border-radius:10px;'
        f'padding:16px 18px">{inner}</td></tr></table>'
    )


def judged_by(judges):
    if len(judges) > 2:
        return "All three judges"
    return " and ".join(judges) if len(judges) > 1 else "".join(judges) + " only"


def _pick(number, total, p):
    both = len(p["judges"]) > 1
    cls, (bg, fg) = ("agreed", AGREED) if both else ("single", SINGLE)
    who = judged_by(p["judges"])
    chip = (
        f'<span class="{cls}" style="display:inline-block;padding:2px 8px;border-radius:999px;'
        f'background:{bg};color:{fg};font:600 12px/1.6 {SANS}">{who}</span>'
    )
    parts = [
        _p(f"{number} of {total} &nbsp;{chip}", size=13),
        f'<h3 class="ink" style="margin:8px 0 6px;font:600 17px/1.4 {SANS};color:{INK}">'
        f"{escape(p['action'])}</h3>",
        _p(escape(p["why"])),
        _p(
            f"From the reel: {escape(p['title'])}"
            + (f" &middot; {escape(p['where'])}" if p["where"] else ""),
            size=13,
            extra="margin-top:8px",
        ),
    ]
    if url := web(p.get("url")):
        parts.append(
            f'<p style="margin:12px 0 0"><a class="btn" href="{escape(url)}" '
            f'style="display:inline-block;background:{BLUE};color:#FFFFFF;border-radius:8px;'
            f'padding:13px 18px;font:600 14px/1.3 {SANS};text-decoration:none">'
            f"Open reel {number}</a></p>"
        )
    return _card("".join(parts))


def subject(spec, day):
    tail = {"FAILED": "run failed", "OK": "quiet week"}.get(spec["state"])
    return f"[Reel Weekly] {day} - {tail or str(len(spec['picks'])) + ' to use'}"


def text(spec, day):
    out = [subject(spec, day), "", spec["headline"], ""]
    for i, p in enumerate(spec["picks"], 1):
        judges = judged_by(p["judges"])
        out += [f"{i}. {p['action']}", f"   Why: {p['why']}", f"   Reel: {p['title']} ({judges})"]
        if url := web(p.get("url")):
            out.append(f"   {url}")
        out.append("")
    out += ["NUMBERS", *[f"- {n}" for n in spec["numbers"]], ""]
    if spec["links"]:
        out += ["REPOS FROM THIS WEEK'S REELS"]
        out += [f"- {x['label']}: {x['why']} {x['url']}" for x in spec["links"]]
        out.append("")
    if spec["pasted"]:
        out += ["LINKS YOU PASTED THAT WERE NEVER SAVED (share any you want kept)"]
        out += [f"- {u} ({', '.join(h)})" for u, h in spec["pasted"]]
        out.append("")
    out += [*spec["detail"], "Agents apply these to the project notes. Nothing for you to do."]
    return "\n".join(out) + "\n"


def html(spec, day):
    picks = spec["picks"]
    body = [
        _p(f"Reel Weekly &middot; {escape(day)}", size=13),
        f'<h1 class="ink" style="margin:6px 0 4px;font:700 24px/1.25 {SANS};color:{INK}">'
        f"{escape(spec['headline'])}</h1>",
        _p(
            "Start with card 1. Each is meant to take 30 minutes or less." if picks else "",
            extra="margin-bottom:18px",
        ),
        _h2("Use this week") if picks else "",
        *[_pick(i, len(picks), p) for i, p in enumerate(picks, 1)],
        _h2("Numbers"),
        _card("".join(_p(escape(n), "ink", 14, INK) for n in spec["numbers"])),
    ]
    if spec["links"]:
        rows = [
            _p(f"{_link(x['url'], x['label'])} &middot; {escape(x['why'])}", extra="margin:0 0 8px")
            for x in spec["links"]
            if web(x["url"])
        ]
        body += [_h2("Repos from this week's reels"), _card("".join(rows))]
    if spec["pasted"]:
        rows = [
            _p(
                f"{_link(u, u.split('://', 1)[-1])} &middot; {escape(', '.join(h))}",
                extra="margin:0 0 10px;word-break:break-all",
            )
            for u, h in spec["pasted"]
            if web(u)
        ]
        body += [_h2("Pasted links never saved: share any you want kept"), _card("".join(rows))]
    footer = [*spec["detail"], "Agents apply these to the project notes. Nothing for you to do."]
    body.append(
        f'<div class="rule" style="margin-top:24px;border-top:1px solid {LINE};padding-top:12px">'
        + "".join(_p(escape(d), size=13) for d in footer)
        + "</div>"
    )
    preheader = escape(picks[0]["action"] if picks else spec["headline"])
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{escape(subject(spec, day))}</title><style>{DARK}</style></head>"
        f'<body class="page" style="margin:0;padding:0;background:{PAGE}">'
        f'<div style="display:none;max-height:0;overflow:hidden">{preheader}</div>'
        '<table role="presentation" class="page" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:{PAGE}"><tr><td class="pad" align="center" style="padding:24px 20px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        'style="max-width:600px;text-align:left"><tr><td role="main">'
        + "".join(body)
        + "</td></tr></table></td></tr></table></body></html>"
    )


def write(spec, day, folder):
    """Write the three files the sender mails -> {"subject": path, "txt": path, "html": path}."""
    folder.mkdir(parents=True, exist_ok=True)
    paths = {}
    for kind, content in (
        ("subject", subject(spec, day)),
        ("txt", text(spec, day)),
        ("html", html(spec, day)),
    ):
        path = folder / f"{day}.{kind}"
        path.write_text(content, encoding="utf-8")
        paths[kind] = str(path)
    return paths
