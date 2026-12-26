"""Server-rendered approval console. No scripts, no external assets, every value escaped."""

from collections.abc import Sequence
from html import escape

from quality_engine.ambient.fixes import advice
from quality_engine.ambient.model import Step
from quality_engine.ambient.store import Fix, Incident, Store

STYLE = """
:root{--ground:#eef3f0;--sheet:#fbfdfc;--ink:#14312b;--soft:#4d665f;--line:#c9d8d1;
--band:#cfe6db;--calm:#2f7d64;--signal:#b3264f;--hold:#8a5a00;
--head:"Bahnschrift","DIN Alternate","Avenir Next Condensed","Roboto Condensed",sans-serif;
--body:"Segoe UI Variable Text","Avenir Next","Segoe UI",system-ui,sans-serif}
@media(prefers-color-scheme:dark){:root{--ground:#10231f;--sheet:#17302a;--ink:#e3efe9;
--soft:#a3bab1;--line:#2f4c44;--band:#23483e;--calm:#7fd0b2;--signal:#ff8aa8;--hold:#f0c063}}
*{box-sizing:border-box}
body{margin:0;background:var(--ground);color:var(--ink);font:16px/1.55 var(--body)}
main{max-width:66rem;margin:0 auto;padding:2.5rem 1.25rem 5rem}
h1,h2,h3{font-family:var(--head);font-weight:600;line-height:1.15;margin:0;text-wrap:balance}
h1{font-size:2.4rem}h2{font-size:1.5rem;margin:3rem 0 1rem}h3{font-size:1.2rem}
p{margin:.4rem 0;max-width:70ch}a{color:inherit;text-underline-offset:.2em}
.soft{color:var(--soft)}
.sheet{background:var(--sheet);border:1px solid var(--line);padding:1.25rem;margin:0 0 1rem}
.decide{border-left:6px solid var(--hold);margin-top:1.5rem}
details{margin:.6rem 0 1rem}summary{cursor:pointer}
.row{display:grid;grid-template-columns:7rem minmax(0,1fr) 15rem;gap:1.25rem;
align-items:center;padding:.9rem 0;border-top:1px solid var(--line)}
.critical,.high{color:var(--signal);font-weight:600}.medium{color:var(--hold);font-weight:600}
.low{color:var(--soft)}
.strip{display:block;width:100%;height:44px;background:var(--sheet)}
.strip .band{fill:var(--band)}.strip .ok{stroke:var(--calm)}.strip .hit{stroke:var(--signal)}
.strip .change{stroke:var(--ink);stroke-dasharray:3 3}
pre{white-space:pre-wrap;overflow-wrap:anywhere;
background:var(--ground);padding:.8rem;margin:.8rem 0;
font:13.5px/1.5 "Cascadia Mono","SF Mono",Consolas,monospace}
.add{color:var(--calm)}.del{color:var(--signal)}
form{display:inline}
button{font:600 1rem var(--body);padding:.55rem 1rem;margin-right:.5rem;cursor:pointer;
background:none;color:var(--ink);border:1px solid var(--ink)}
button.go{background:var(--ink);color:var(--sheet)}
button:hover{text-decoration:underline}
:focus-visible{outline:3px solid var(--calm);outline-offset:2px}
table{width:100%;border-collapse:collapse;font-size:.95rem}
th,td{text-align:left;padding:.45rem .8rem .45rem 0;border-top:1px solid var(--line);
vertical-align:top;overflow-wrap:anywhere}th{font-weight:600}
@media(max-width:44rem){.row{grid-template-columns:1fr;gap:.4rem}h1{font-size:1.9rem}}
"""

LEVELS = {
    "proven": "Your check fails without this change and passes with it.",
    "safe": "Your check passes with and without it. It shows no regression, not that it helps.",
    "unproven": "Not tested against your application.",
    "failed": "Your check rejects this change.",
}


def page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><style>{STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _ago(moment: float, now: float) -> str:
    seconds = max(0, now - moment)
    for size, unit in ((86_400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            return f"{count(int(seconds // size), unit)} ago"
    return "just now"


def strip(runs: Sequence[tuple[float, bool]], changed: float | None = None) -> str:
    """One tick per run. Affected runs rise out of the calm band."""
    if not runs:
        return "<span class=soft>No runs yet</span>"
    width, step = 640, 8
    left = width - step * len(runs)
    marks, line = [], ""
    for index, (started, hit) in enumerate(runs):
        x = left + index * step + 4
        if changed is not None and not line and started >= changed:
            line = f"<line class=change x1={x - 4} x2={x - 4} y1=0 y2=44 />"
        top = 4 if hit else 30
        marks.append(
            f"<line class={'hit' if hit else 'ok'} x1={x} x2={x} y1={top} y2=40 stroke-width=3 />"
        )
    hits = sum(hit for _, hit in runs)
    summary = f"{hits} of the last {len(runs)} runs affected"
    return (
        f"<svg class=strip viewBox='0 0 {width} 44' preserveAspectRatio='xMaxYMid slice' "
        f"role=img aria-label='{summary}'><title>{summary}</title>"
        f"<rect class=band x=0 y=26 width={width} height=18 />{line}{''.join(marks)}</svg>"
    )


def _diff(diff: str) -> str:
    rows = []
    for line in diff.splitlines():
        if line.startswith(("---", "+++")):
            continue
        kind = "add" if line.startswith("+") else "del" if line.startswith("-") else ""
        rows.append(f"<span class='{kind}'>{escape(line)}</span>")
    return f"<pre>{chr(10).join(rows)}</pre>"


def _button(path: str, text: str, csrf: str, *, digest: str = "", primary: bool = False) -> str:
    return (
        f"<form method=post action='{escape(path)}'>"
        f"<input type=hidden name=csrf value='{escape(csrf)}'>"
        f"<input type=hidden name=digest value='{escape(digest)}'>"
        f"<button{' class=go' if primary else ''}>{escape(text)}</button></form>"
    )


def _decision(fix: Fix, incident: Incident, csrf: str) -> str:
    author = "Suggested by a model" if fix.proposer == "model" else "Suggested by a rule"
    output = (
        f"<details><summary>Check output</summary><pre>{escape(fix.validation.output)}</pre>"
        "</details>"
        if fix.validation.output.strip()
        else ""
    )
    return (
        "<section class='sheet decide'>"
        f"<h3>{escape(fix.summary)}</h3>"
        f"<p>For <a href='/incidents/{incident.id}'>{escape(incident.title)}</a>, seen in "
        f"{count(incident.occurrences, 'run')}.</p>"
        f"{_diff(fix.diff)}<p>{escape(LEVELS[fix.validation.level])} "
        f"<span class=soft>{author}.</span></p>{output}"
        + _button(f"/fixes/{fix.id}/approve", "Apply change", csrf, digest=fix.digest, primary=True)
        + _button(f"/fixes/{fix.id}/decline", "Decline", csrf)
        + "</section>"
    )


def _row(incident: Incident, store: Store, changed: float | None) -> str:
    return (
        f"<div class=row><span class={incident.severity}>{incident.severity.capitalize()}</span>"
        f"<div><a href='/incidents/{incident.id}'>{escape(incident.title)}</a>"
        f"<div class=soft>{escape(incident.service)}, {count(incident.occurrences, 'run')}, "
        f"{_ago(incident.last_seen, store.clock())}</div></div>"
        f"{strip(store.timeline(incident, 30), changed)}</div>"
    )


def home(store: Store, csrf: str, watching: str) -> str:
    totals = store.totals()
    active = store.incidents("open", "monitoring")
    waiting = store.fixes("awaiting")
    live = {fix.incident: fix.applied for fix in store.fixes("applied")}
    known = {incident.id: incident for incident in store.incidents()}
    if waiting:
        title = f"{count(len(waiting), 'change')} need{'s' * (len(waiting) == 1)} your decision"
    elif active:
        title = count(len(active), "open incident")
    else:
        title = "Steady" if totals["runs"] else "Waiting for the first run"
    parts = [
        f"<h1>{title}</h1><p class=soft>{count(totals['runs'], 'run')} watched, "
        f"{totals['failed']} with a serious problem. {escape(watching)}</p>"
    ]
    parts += [_decision(fix, known[fix.incident], csrf) for fix in waiting]
    for heading, status in (("Being observed after a fix", "monitoring"), ("Open", "open")):
        group = [i for i in active if i.status == status]
        if group:
            parts.append(f"<h2>{heading}</h2>")
            parts += [_row(i, store, live.get(i.id)) for i in group]
    resolved = store.incidents("resolved")[:10]
    if resolved:
        applied = {f.incident: f.applied for f in reversed(store.fixes("confirmed"))}
        parts.append("<h2>Resolved</h2>")
        parts += [_row(i, store, applied.get(i.id)) for i in resolved]
    return page("Agentostat", "".join(parts))


def detail(store: Store, incident: Incident, csrf: str, steps: Sequence[Step]) -> str:
    fixes = store.fixes(incident=incident.id)
    changed = next((f.applied for f in fixes if f.applied), None)
    evidence = "".join(
        f"<tr><th>{escape(key.replace('_', ' ').capitalize())}</th><td>{escape(str(value))}</td>"
        for key, value in incident.evidence.items()
        if value is not None
    )
    parts = [
        f"<p><a href='/'>All incidents</a></p><h1>{escape(incident.title)}</h1>"
        f"<p><span class={incident.severity}>{incident.severity.capitalize()}</span>, "
        f"{incident.status}. Seen in {count(incident.occurrences, 'run')} of "
        f"{escape(incident.service)} ({escape(incident.environment)}).</p>"
        f"{strip(store.timeline(incident), changed)}"
    ]
    waiting = [f for f in fixes if f.status == "awaiting"]
    parts += [_decision(fix, incident, csrf) for fix in waiting]
    if not fixes and incident.status == "open":
        parts.append(f"<h2>What to do</h2><p>{escape(advice(incident))}</p>")
    if evidence:
        parts.append(f"<h2>Evidence</h2><table>{evidence}</table>")
    if steps:
        rows = "".join(
            f"<tr><td>{escape(s.name)}</td><td>{escape(s.kind)}</td><td>{s.seconds:.2f} s</td>"
            f"<td>{escape(s.error or ', '.join(s.finish) or 'ok')}</td>"
            for s in steps[:100]
        )
        parts.append(
            f"<h2>Latest affected run</h2><p class=soft>Trace {escape(steps[0].trace_id)}</p>"
            f"<table><tr><th>Step<th>Kind<th>Time<th>Result{rows}</table>"
        )
    past = [f for f in fixes if f.status != "awaiting"]
    if past:
        parts.append("<h2>Changes</h2>")
        for fix in past:
            undo = (
                _button(f"/fixes/{fix.id}/rollback", "Undo change", csrf, digest=fix.digest)
                if fix.status in ("applied", "confirmed")
                else ""
            )
            parts.append(
                f"<section class=sheet><h3>{escape(fix.summary)}</h3>"
                f"<p>{fix.status.replace('_', ' ').capitalize()}"
                f"{' by ' + escape(fix.decided_by) if fix.decided_by else ''}. "
                f"{escape(fix.outcome or fix.validation.detail)}</p>{_diff(fix.diff)}{undo}"
                "</section>"
            )
    if incident.status in ("open", "ignored"):
        ignored = incident.status == "ignored"
        parts.append(
            _button(
                f"/incidents/{incident.id}/{'open' if ignored else 'ignore'}",
                "Reopen incident" if ignored else "Ignore incident",
                csrf,
            )
        )
    return page(incident.title, "".join(parts))


def message(title: str, text: str) -> str:
    return page(
        title, f"<h1>{escape(title)}</h1><p>{escape(text)}</p><p><a href='/'>All incidents</a></p>"
    )
