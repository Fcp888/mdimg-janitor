"""Text and standalone HTML views of the same JSON report."""

import shlex
import sys
from html import escape


def format_command(*parts: str) -> str:
    return " ".join(_quote_arg(part) for part in parts)


def _quote_arg(value: str) -> str:
    if sys.platform == "win32":
        if not value or any(ch.isspace() or ch in '&|<>^()%!;"\'*?' for ch in value):
            return '"' + value + '"'
        return value
    return shlex.quote(value)


def metrics(report):
    s = report["summary"]
    threshold = "Over 1 MiB"
    if "min_bytes" in report:
        size = report["min_bytes"]
        threshold = f"At least {size // 1024:,} KiB" if size % 1024 == 0 else f"At least {size:,} B"
    rows = [
        ("Notes", s["notes"]), ("Local images", s["local_images"]),
        ("Remote references", s["remote_images"]), ("Broken links", s["broken_links"]),
        ("Orphan images", s["orphan_images"]), ("Duplicate groups", s["duplicate_groups"]),
        ("Duplicate waste", f'{s["wasted_bytes"] / 1_000_000:.2f} MB'),
        (threshold, s["oversized_images"]),
    ]
    if s.get("unparsed_canvases"):
        rows.append(("Unparsed canvases", s["unparsed_canvases"]))
    return rows


def sections(report):
    yield "Broken links", ("Location", "Target", "Status", "Candidates"), [
        (f'{b["note"]}:{b["line"]}', b["path"], b["status"], "\n".join(b["candidates"]))
        for b in report["broken"]
    ]
    if report.get("unparsed_canvases"):
        yield "Unparsed canvases", ("Path",), [(p,) for p in report["unparsed_canvases"]]
    yield "Orphan images", ("Unreferenced path",), [(p,) for p in report["orphans"]]
    yield "Duplicate groups", ("SHA-256", "Files", "Redundant bytes"), [
        (d["sha256"], "\n".join(d["paths"]), f'{d["wasted_bytes"]:,}') for d in report["duplicates"]
    ]
    yield "Oversized images", ("Path", "Bytes"), [
        (i["path"], f'{i["bytes"]:,}') for i in report["oversized"]
    ]


def plain(report):
    result = [f'mdimg-janitor  /  {report["root"]}']
    result.extend(f"{label:<20} {value}" for label, value in metrics(report))
    for name, _, rows in sections(report):
        if rows:
            result.append("\n" + name)
            result.extend("  ".join(row).replace("\n", " | ").rstrip() for row in rows)
    return "\n".join(result)


def _ignore_flags(ignore) -> list[str]:
    flags = []
    for pattern in ignore:
        flags.extend(["--ignore", pattern])
    return flags


def next_steps(report, root_arg: str, ignore=(), min_bytes: int | None = None,
               *, report_path=None) -> str:
    lines = ["", "No files were changed (read-only scan)."]
    if report_path is not None:
        lines.append(f"HTML report saved to {report_path}")
    if report.get("unparsed_canvases"):
        lines.append(
            "Note: unparsed .canvas file(s) block dedupe and quarantine until fixed or ignored."
        )
    s = report["summary"]
    extra = _ignore_flags(ignore)
    size_flags = []
    if min_bytes is not None:
        size_flags = ["--min-kb", str(min_bytes // 1024)] if min_bytes % 1024 == 0 else ["--min-bytes", str(min_bytes)]
    suggestions = []
    if any(item["status"] == "repairable" for item in report["broken"]):
        suggestions.append(("Preview link fixes", ["mdimg-janitor", "fix-links", root_arg, *extra]))
    if s["duplicate_groups"]:
        suggestions.append(("Preview deduplication", ["mdimg-janitor", "dedupe", root_arg, *extra]))
    if s["orphan_images"]:
        suggestions.append(("Preview orphan cleanup", ["mdimg-janitor", "quarantine", root_arg, *extra]))
    if s["oversized_images"]:
        suggestions.append(("Preview WebP shrink", ["mdimg-janitor", "compress", root_arg, *size_flags, "--to", "webp", *extra]))
    if suggestions and report_path is None:
        suggestions.append(("Save HTML report", ["mdimg-janitor", "scan", root_arg, *size_flags, "--report", "audit.html", *extra]))
    if suggestions:
        lines.append("")
        lines.append("Suggested next commands:")
        width = max(len(label) for label, _ in suggestions) + 2
        for label, parts in suggestions:
            lines.append(f"  {label + ':':<{width}}{format_command(*parts)}")
        lines.append("All maintenance commands preview first; nothing changes until you add --apply.")
    else:
        lines.append("Vault looks clean — nothing to fix, dedupe, quarantine, or compress.")
    return "\n".join(lines)


STYLE = """
*{box-sizing:border-box}body{margin:auto;max-width:1120px;padding:5vw 24px;background:#f4f5ef;
color:#162e32;font:16px/1.5 system-ui,sans-serif}header{border-top:5px solid #17594c}
small{display:block;font-weight:750;letter-spacing:.14em;color:#17594c;margin-top:22px}
h1{font-size:clamp(32px,5vw,56px);letter-spacing:-.05em;margin:8px 0 0;line-height:1.1}
p{overflow-wrap:anywhere;color:#486064}main{display:grid;grid-template-columns:repeat(4,1fr);
gap:10px;margin:36px 0}article,details{background:white;border:1px solid #d9dfd8;border-radius:12px}
article{padding:18px;color:#435957;font-size:14px}b{display:block;font-size:clamp(22px,3vw,34px);
letter-spacing:-.04em;color:#17594c;font-variant-numeric:tabular-nums}article.alert{background:#ffebd5}
.alert b{color:#a13e12}details{margin:12px 0;overflow:auto}summary{padding:18px;cursor:pointer;
font-weight:650}summary span{float:right;color:#17594c}table{border-collapse:collapse;width:100%;
min-width:480px;text-align:left}td,th{padding:12px 18px;border-top:1px solid #e6eae4}
th{font-size:13px;background:#edf2ee}td{white-space:pre-line;overflow-wrap:anywhere;
font:14px/1.55 ui-monospace,monospace;vertical-align:top}footer{margin:28px 0;color:#486064}
@media(max-width:740px){main{grid-template-columns:repeat(2,1fr)}article{padding:12px}}
@media print{body{padding:0}details{overflow:visible}table{min-width:0}}
"""


def dashboard(report):
    out = [f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>Vault image audit · mdimg-janitor</title><style>{STYLE}</style>
<header><small>MDIMG-JANITOR &nbsp; / &nbsp; LOCAL AUDIT</small>
<h1>Vault image audit</h1><p>{escape(report['root'])}</p></header><main>"""]
    for label, value in metrics(report):
        cls = "alert" if label in ("Broken links", "Orphan images", "Unparsed canvases") and value else ""
        out.append(f'<article class="{cls}">{label}<b>{value}</b></article>')
    out.append("</main>")
    for name, headings, rows in sections(report):
        out.append(f'<details open><summary>{name}<span>{len(rows)}</span></summary>')
        if rows:
            out.append("<table><thead><tr>" + "".join(f"<th>{h}</th>" for h in headings) + "</tr></thead><tbody>")
            for row in rows:
                out.append("<tr>" + "".join(f"<td>{escape(v)}</td>" for v in row) + "</tr>")
            out.append("</tbody></table>")
        out.append("</details>")
    out.append("<footer>Repair candidates are protected from quarantine. Duplicate waste counts extra copies by content.</footer></html>")
    return "\n".join(out)
