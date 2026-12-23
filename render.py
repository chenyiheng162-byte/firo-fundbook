"""Render data/ledger.json as plain HTML and CSS. No JavaScript, no external files."""
import csv
import html
import json
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, unquote

import fundbook as fb

CSS = """
:root{--bg:#fbfaf9;--ink:#221f20;--mute:#6b6365;--line:#e4dedd;--accent:#8e1f38;--bar:#b4405a;--card:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#171415;--ink:#efe9e9;--mute:#a99fa1;--line:#352f31;--accent:#f0899d;--bar:#c4566f;--card:#1f1b1c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main,header,footer{max-width:62rem;margin:0 auto;padding:0 1.25rem}
header{padding-top:1.5rem}nav{display:flex;flex-wrap:wrap;gap:.2rem 1.1rem}nav a[aria-current]{color:var(--ink);text-decoration:none;font-weight:600}
a{color:var(--accent)}h1{font-size:1.9rem;line-height:1.2;margin:1.6rem 0 .4rem}h2{font-size:1.25rem;margin:2.4rem 0 .6rem}
p{max-width:44rem}.mute{color:var(--mute)}small{color:var(--mute)}
.figs{display:grid;grid-template-columns:repeat(auto-fit,minmax(13rem,1fr));gap:1px;background:var(--line);border:1px solid var(--line);margin:1.4rem 0}
.figs div{background:var(--card);padding:.9rem 1rem}.figs b{display:block;font-size:1.45rem;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.94rem}
th,td{text-align:left;padding:.5rem .7rem .5rem 0;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--mute);font-weight:600}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td.d{white-space:nowrap;font-variant-numeric:tabular-nums}code{font-size:.86em;overflow-wrap:anywhere}
.bar{display:grid;grid-template-columns:8.5rem 1fr 8rem;gap:.8rem;align-items:center;margin:.35rem 0}
.bar i{display:block;height:.9rem;background:var(--bar);min-width:2px}.bar span:last-child{text-align:right;font-variant-numeric:tabular-nums}
footer{margin-top:3rem;padding-top:1rem;padding-bottom:2.5rem;border-top:1px solid var(--line);color:var(--mute);font-size:.9rem}
@media (max-width:34rem){.bar{grid-template-columns:6.5rem 1fr 4.5rem}}
"""

PAGES = [("index.html", "Overview"), ("payments.html", "Payments"),
         ("proposals.html", "Proposals"), ("method.html", "Method and limits")]
MOVES = {"in": "Received", "out": "Paid out", "to_fund": "Sent to the Community Fund"}
esc = html.escape


def num(x, places=0):
    return f"{Decimal(x):,.{places}f}"


def firo(x):
    x = Decimal(x)
    return num(x, 0 if x == x.to_integral() or x >= 1000 else 2)


def page(name, title, body, ledger):
    nav = "".join(f'<a href="{f}"{" aria-current=page" if f == name else ""}>{t}</a>' for f, t in PAGES)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><link rel="stylesheet" href="style.css"></head><body>'
            f'<header><nav>{nav}</nav></header><main><h1>{esc(title)}</h1>{body}</main>'
            f'<footer>Data read {esc(ledger["generated"])} from the Firo Crowdfunding System, the Firo forum and '
            f'explorer.firo.org. Independent community page, not run by the Firo core team.</footer></body></html>\n')


def table(head, body_rows):
    th = "".join(f'<th scope="col"{" class=n" if h.startswith(">") else ""}>{esc(h.lstrip(">"))}</th>' for h in head)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{"".join(body_rows)}</tbody></table></div>'


def bars(pairs):
    top = max((v for _, v in pairs), default=Decimal(1)) or Decimal(1)
    return "".join(f'<div class="bar"><span>{esc(k)}</span><i style="width:{float(v / top * 100):.1f}%"></i>'
                   f'<span>{firo(v)}</span></div>' for k, v in pairs)


def anchor(slug):
    return re.sub(r"[^a-z0-9]+", "-", unquote(slug).lower()).strip("-")


def fcs_url(slug):
    return f"{fb.FCS}/proposals/{quote(unquote(slug))}"


def tx_links(txids):
    return " ".join(f'<a href="{fb.EXPLORER}/tx/{x}"><code>{x[:10]}</code></a>' for x in txids) or "none given"


def vote_text(p):
    v = p["votes"]
    if not v:
        return "no tally found"
    if not (v["yes"] or v["no"]):
        return f"{v['result']}, names not listed in a readable form"
    s = f"{len(v['yes'])} yes, {len(v['no'])} no"
    if v.get("abstained"):
        s += f", {len(v['abstained'])} abstained"
    if v["waiting"]:
        s += f", {len(v['waiting'])} not yet voted"
    reopened = fb.overruled(p)
    if reopened:
        return f"earlier tally {s}, then opened for funding on {reopened}"
    return s + (f" ({v['result']})" if v["result"] else "")


def build(ledger, site):
    site = Path(site)
    site.mkdir(parents=True, exist_ok=True)
    rs, s = fb.rows(ledger), fb.summary(ledger)
    fund = ledger["fund"]
    paid = [r for r in rs if r["dir"] == "out"]
    funded = {r["slug"] for r in paid}
    yearly = Decimal(fund["per_block"]) * 576 * 365

    decide = [p for p in ledger["proposals"] if p["status"] in ("idea", "Funding Required")]
    decide.sort(key=lambda p: p["created"], reverse=True)

    open_ = fb.commitments(ledger)
    to_raise, held = (sum((c[k] for c in open_), Decimal(0)) for k in ("to_raise", "held"))

    # Overview
    def thread(p):
        return f'<a href="{fb.FORUM}/t/{p["topic"]}">thread</a>' if p["topic"] else ""

    body = (f'<p>One tenth of every Firo block goes to the Community Fund. This page shows what the fund holds and '
            f'what was paid through the Firo Crowdfunding System (FCS), with a transaction for each payment.</p>'
            f'<div class="figs"><div><b>{firo(fund["balance"])} FIRO</b>in the fund address at block {num(fund["tip"])}</div>'
            f'<div><b>{firo(yearly)} FIRO</b>block income per year at {fund["per_block"]} per block</div>'
            f'<div><b>{firo(s["paid"])} FIRO</b>paid out through FCS in {s["payments"]} payments</div>'
            f'<div><b>{len(funded)}</b>proposals paid at least once</div></div>'
            f'<h2>Promised or waiting</h2><p>The committee has passed proposals that still need <b>{firo(to_raise)} FIRO</b>. '
            f'Another <b>{firo(held)} FIRO</b>, donations included, has reached a proposal and has not been paid '
            f'out yet. It is held outside the fund address.</p>'
            + table(["Posted", "Proposal", ">Still to fund", ">Not paid out yet", ">Received", ">Paid out"], [
                f'<tr><td class="d">{c["created"]}</td><td><a href="{fcs_url(c["slug"])}">{esc(c["title"])}</a>'
                f'<br><small>{esc(c["author"])}, status: {esc(c["status"])}</small></td>'
                + "".join(f'<td class="n">{firo(c[k]) if c[k] >= 1 else "0"}</td>' for k in ("to_raise", "held", "received", "paid"))
                + '</tr>' for c in open_])
            + f'<h2>Paid out by year</h2>{bars(sorted(s["by_year"].items()))}'
            f'<p><small>FIRO, by payment date.</small></p>'
            f'<h2>Paid out by category</h2>{bars(sorted(s["by_category"].items(), key=lambda kv: -kv[1]))}'
            f'<h2>Latest payments</h2>'
            + table(["Date", "Proposal", ">FIRO", "Transaction"], [
                f'<tr><td class="d">{r["date"] or "unknown"}</td>'
                f'<td><a href="proposals.html#{anchor(r["slug"])}">{esc(r["title"])}</a><br><small>{esc(r["author"])}</small></td>'
                f'<td class="n">{firo(r["amount"])}</td><td>{tx_links(r["txids"])}</td></tr>' for r in paid[::-1][:10]])
            + '<p><a href="payments.html">All payments</a></p><h2>Not yet funded</h2>'
            + table(["Posted", "Proposal", ">Asks for", "Committee tally"], [
                f'<tr><td class="d">{p["created"]}</td><td><a href="{fcs_url(p["slug"])}">{esc(p["title"])}</a><br>'
                f'<small>{esc(p["author"])}, status: {esc(p["status"])}</small></td><td class="n">{firo(p["target"])}</td>'
                f'<td>{vote_text(p)} '
                f'{thread(p)}</td></tr>' for p in decide[:12]]))
    (site / "index.html").write_text(page("index.html", "Firo Community Fund ledger", body, ledger))

    # Payments
    body = ('<p>Every outgoing payment listed on an FCS proposal page, newest first. The same rows are in '
            '<a href="payments.csv">payments.csv</a>.</p>'
            + table(["Date", "Proposal", "Category", ">FIRO", "Transaction"], [
                f'<tr><td class="d">{r["date"] or "unknown"}</td>'
                f'<td><a href="proposals.html#{anchor(r["slug"])}">{esc(r["title"])}</a><br><small>{esc(r["author"])}</small></td>'
                f'<td>{esc(r["category"])}</td><td class="n">{firo(r["amount"])}</td><td>{tx_links(r["txids"])}</td></tr>'
                for r in paid[::-1]]))
    (site / "payments.html").write_text(page("payments.html", "Payments", body, ledger))

    # Proposals
    parts = ['<p>Proposals that received or paid out FIRO, newest first.</p>']
    for p in sorted(ledger["proposals"], key=lambda p: p["created"], reverse=True):
        mine = [r for r in rs if r["slug"] == p["slug"]]
        if not mine:
            continue
        lines = [f'<tr><td class="d">{r["date"] or "unknown"}</td><td>{MOVES[r["dir"]]}</td>'
                 f'<td class="n">{firo(r["amount"])}</td><td>{fb.SOURCE_LABELS[r["source"]] if r["dir"] == "in" else ""}</td>'
                 f'<td>{tx_links(r["txids"])}</td></tr>' for r in mine]
        vote = f'Committee: {vote_text(p)}. ' if p["votes"] else ""
        talk = f'<a href="{fb.FORUM}/t/{p["topic"]}">Forum thread</a>. ' if p["topic"] else ""
        parts.append(f'<h2 id="{anchor(p["slug"])}">{esc(p["title"])}</h2><p>By {esc(p["author"])}, posted {p["created"]}, '
                     f'asked for {firo(p["target"])} FIRO. Status: {esc(p["status"])}. {vote}'
                     f'<a href="{fcs_url(p["slug"])}">Proposal</a>. {talk}</p>'
                     + table(["Date", "Movement", ">FIRO", "Paid from", "Transaction"], lines))
    (site / "proposals.html").write_text(page("proposals.html", "Proposals", "".join(parts), ledger))

    # Method
    src = bars(sorted(((fb.SOURCE_LABELS[k], v) for k, v in s["by_source"].items()), key=lambda kv: -kv[1]))
    problems = fb.check(ledger)
    fixes = ledger.get("corrections") or {}
    titles = {p["slug"]: p["title"] for p in ledger["proposals"]}
    fixed = ("<ul>" + "".join(f"<li>{esc(titles[k])}: {esc(v['note'])}</li>" for k, v in fixes.items()) + "</ul>"
             if fixes else "<p>None.</p>")
    tallied = sum(1 for p in ledger["proposals"] if p["votes"])
    notes = ("<ul>" + "".join(f"<li>{esc(x)}</li>" for x in problems) + "</ul>") if problems else "<p>None.</p>"
    body = (f'<h2>Where the figures come from</h2><p>The fund address <a href="{fb.EXPLORER}/address/{fund["address"]}"><code>'
            f'{fund["address"]}</code></a> and its 10% share are set in the Firo consensus code. It has been paid '
            f'{fund["per_block"]} FIRO per block since block {num(fund["start_block"])}, which adds up to '
            f'{firo(s["income"])} FIRO by block {num(fund["tip"])}. Payments are the ones listed on each FCS proposal page. '
            f'Every transaction id is looked up on the explorer.</p>'
            f'<h2>Who funded the proposals</h2><p>Read from the inputs of each incoming transaction, in FIRO.</p>{src}'
            f'<h2>What this ledger cannot show</h2><p>It covers payments made through FCS. The fund can also move coins '
            f'without FCS, for example into Spark, into liquidity or for exchange costs, and those are not listed here. '
            f'So block income minus FCS payments is not the amount the fund should still hold.</p>'
            f'<p>“Promised or waiting” counts a proposal as waiting for money only when its thread has a passed tally. Donation '
            f'drives such as Open FIRO Donation have no amount owed to them. “Not paid out yet” is what a proposal page '
            f'shows as received minus what it shows as sent.</p>'
            f'<p>FCS also carries donations from the community, such as the Campfire and Venezuela relief campaigns. '
            f'“Paid out through FCS” includes them. {firo(s["to_fund"])} FIRO went the other way, from FCS to the fund: Spark Name fees and money '
            f'returned from finished proposals. It is not counted as paid out.</p>'
            f'<p>When a proposal was funded from Spark or Lelantus, the sender is private by design. It may well be the '
            f'Community Fund, but the chain does not prove it, so the ledger says private.</p>'
            f'<p>The explorer\'s “total received” for the address counts change and consolidation each time coins return to it. '
            f'This ledger uses the consensus rate instead. Spark Name fees also reach the fund and are not in the block income figure.</p>'
            f'<p>Committee tallies are read from the last tally posted in the forum thread. The ledger has one for {tallied} of '
            f'{len(ledger["proposals"])} proposals. Where a post gives a number that disagrees with the names in it, only the result is kept. Votes given only in chat after that '
            f'are missing. Proposals that ask for 5 FIRO or less and were never approved are treated as form tests and left out.</p>'
            f'<h2>Entries that need a second look</h2>{notes}'
            f'<h2>Corrections made by hand</h2>{fixed}'
            f'<h2>Reuse</h2><p><a href="ledger.json">ledger.json</a> and <a href="payments.csv">payments.csv</a> hold '
            f'everything on these pages. The site has no JavaScript, cookies or third-party files.</p>')
    (site / "method.html").write_text(page("method.html", "Method and limits", body, ledger))

    (site / "style.css").write_text(CSS)
    (site / "ledger.json").write_text(json.dumps(ledger, indent=1, sort_keys=True) + "\n")
    with open(site / "payments.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "proposal", "author", "category", "firo", "txids", "proposal_url"])
        for r in paid:
            w.writerow([csv_safe(x) for x in (r["date"] or "", r["title"], r["author"], r["category"],
                                              str(r["amount"]), " ".join(r["txids"]), fcs_url(r["slug"]))])


def csv_safe(value):
    """Stop spreadsheet programs from running a title as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value
