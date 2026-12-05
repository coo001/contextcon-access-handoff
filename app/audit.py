"""Render the read-only audit mockup from the run's persisted evidence."""
from html import escape


def code(value):
    return f"<code>{escape(str(value))}</code>"


def render_audit(out, venue, summary, snapshot):
    doc_list = snapshot["documents"]
    decision = next(row for row in snapshot["decisions"] if row["decision_id"] == "D-07")
    approval = decision["approval"]
    outage, inspection = decision["evidence"]["outage"], decision["evidence"]["inspection"]
    d07 = summary["d07"]
    baseline, after = (summary["d10"]["cases"][key] for key in ("before-learning", "after-learning"))
    docs = "".join(
        f'<li><a href="{doc["kind"]}.md">{escape(doc["kind"].replace("-", " ").title())}</a>'
        f'<span>D-07 · v{doc["route_version"]}</span><small>SHA-256 {code(doc["sha256"])}</small></li>'
        for doc in doc_list
    )
    sessions = "".join(f"<dt>{escape(role.replace('-', ' ').title())}</dt><dd>{code(cid)}</dd>"
                       for role, cid in d07["sessions"].items())
    trace_link = '<a href="meko-traces.json">Meko trace JSON</a> · ' if summary["backend"] == "Meko OSS" else ""
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Access Handoff · Decision audit</title><style>
:root {{ color-scheme: light; font-family: system-ui, sans-serif; color: #182928; background: #f3f4ef; }}
* {{ box-sizing: border-box; }} body {{ margin: 0; }} main, header > div {{ width: min(960px, 100% - 2rem); margin: auto; }}
header {{ background: #163a36; color: #fff; }} header div {{ display: flex; flex-wrap: wrap; gap: .65rem 1rem; justify-content: space-between; padding: 1rem 0; }}
main {{ padding: 1.6rem 0 2rem; }} h1 {{ font-size: clamp(2rem, 6vw, 3.1rem); line-height: 1.06; margin: .4rem 0 .8rem; letter-spacing: -.04em; }}
h2 {{ font-size: 1.2rem; margin-top: 1.8rem; }} p {{ line-height: 1.55; max-width: 65ch; }} a {{ color: #085d50; text-underline-offset: .2rem; }}
.routes, .comparison {{ display: grid; gap: .75rem; grid-template-columns: repeat(2, minmax(0, 1fr)); }}
article, details {{ background: #fff; border: 1px solid #d8ded5; border-radius: .65rem; padding: .85rem 1rem; }}
article p {{ margin: .4rem 0 0; }} .held {{ color: #85420c; }} .approved {{ color: #126144; }}
details {{ margin: .55rem 0; }} summary {{ cursor: pointer; font-weight: 650; }}
ul {{ list-style: none; padding: 0; margin: .75rem 0 0; }} li {{ display: grid; gap: .3rem .7rem; grid-template-columns: 1fr auto; margin-bottom: .8rem; }}
li small {{ grid-column: 1 / -1; }} code {{ overflow-wrap: anywhere; }} dt {{ font-weight: 600; }} dd {{ margin: .2rem 0 .55rem; }} footer {{ margin-top: 1.3rem; font-size: .9rem; }}
@media (max-width: 520px) {{ .routes, .comparison {{ grid-template-columns: 1fr; }} }}
</style></head><body>
<header><div><strong>Access Handoff</strong><span>{escape(venue)} · Synthetic venue data</span></div></header>
<main><div class="routes">
<article><strong>West entrance</strong><p class="held">{escape(snapshot['run']['west_state'])} · Previous instructions</p></article>
<article><strong>East entrance</strong><p class="approved">{escape(decision['outcome'])} · Both updates {escape(snapshot['run']['east_state'].lower())}</p></article>
</div>
<h1>Why did we switch entrances?</h1>
<p>Both updates switched to the East entrance after Facilities confirmed the West elevator outage at {escape(outage['at'])}
({escape(outage['id'])}) and the {escape(approval['by'].lower())} approved the inspected East route at {escape(approval['at'])}.</p>
<details open><summary>D-07 · What changed</summary><ul>{docs}</ul></details>
<details><summary>Facility reports</summary>
<p><strong>{escape(outage['id'])} · {escape(outage['at'])}</strong> {escape(outage['text'])}</p>
<p><strong>{escape(inspection['id'])} · {escape(inspection['at'])}</strong> {escape(inspection['text'])}</p></details>
<details><summary>Approval and Meko sessions</summary><p>{escape(approval['id'])} · {escape(approval['by'])} · {escape(approval['at'])}</p>
<p>Shared East v2 record {code(d07['east_v2_memory_id'])}</p><dl>{sessions}</dl></details>
<h2>D-10 · What the next shift learned</h2><div class="comparison">
<article><strong class="held">{escape(baseline['outcome'])} at {escape(after['approval']['at'])}</strong><p>Facilities had sent no signed inspection and no directed request was made.</p></article>
<article><strong class="approved">{escape(after['outcome'])} at {escape(after['approval']['at'])}</strong>
<p>L-3 sent a request to {escape(after['request']['to'])} at {escape(after['request']['at'])}.
In this replay, signed report {escape(after['reply']['id'])} arrived at {escape(after['reply']['at'])}; approval {escape(after['approval']['id'])} followed.</p></article>
</div><details><summary>L-3 · Shared knowledge and safeguards</summary><p>D-02, D-04 and D-09 were held because inspections were unsigned or missing.</p>
<p>Meko knowledge {code(after['knowledge_id'])}. The same replay without the signed reply stayed HELD.</p></details>
<footer>{escape(summary['backend'])} · <a href="ysql.json">YSQL records</a> · {trace_link}<a href="mcp.jsonl">MCP calls</a></footer>
</main></body></html>"""
    (out / "audit.html").write_text(html, encoding="utf-8")
