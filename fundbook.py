#!/usr/bin/env python3
"""Firo Fundbook: a static, verifiable ledger of the Firo Community Fund.

    python3 fundbook.py collect   # read public sources, write data/ledger.json
    python3 fundbook.py build     # turn data/ledger.json into site/
    python3 fundbook.py check     # re-verify the arithmetic of data/ledger.json

Python 3.9+, standard library only. Reads public pages; holds no keys.
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FCS = "https://funding.firo.org"
FORUM = "https://forum.firo.org"
EXPLORER = "https://explorer.firo.org"
API = EXPLORER + "/insight-api-zcoin"

# From firoorg/firo src/chainparams.cpp (main network).
FUND = "aFA2TbqG9cnhhzX5Yny2pBJRK5EaEqLCH7"
FUND_START_BLOCK = 486221
FUND_PER_BLOCK = Decimal("0.625")  # 10% of the 6.25 FIRO subsidy
SUBSIDY_ENDS = 958655 + 840000     # tail emission begins here

# Threads the FCS site does not link to.
TOPICS = {"spark-names-identity-directory-panagot": "4367"}

SOURCE_LABELS = {
    "fund": "Community Fund address",
    "mixed": "Community Fund address and others",
    "other": "Other transparent addresses",
    "private": "Private (Spark or Lelantus) spend",
    "unknown": "Not found on the explorer",
}


# ---------------------------------------------------------------- fetching

class Fetcher:
    """Polite GET with a pause between requests and a few retries."""

    def __init__(self, pause=0.6):
        self.pause = pause
        self.count = 0

    def get(self, url):
        last = None
        for attempt in range(4):
            time.sleep(self.pause * (1 + 4 * attempt))
            self.count += 1
            req = urllib.request.Request(url, headers={"User-Agent": "firo-fundbook/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=40) as r:
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code in (400, 404):
                    raise
                last = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = e
        raise RuntimeError(f"giving up on {url}: {last}")

    def json(self, url):
        return json.loads(self.get(url))


# ---------------------------------------------------------------- parsing

def plain(fragment):
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def parse_proposal_page(page):
    """Return (events, transactions) from an FCS proposal page."""
    events = []
    for item in re.findall(r'<li class="proposal-event-item.*?</li>', page, re.S):
        m = re.search(r"^(.*?)(\d{4}-\d\d-\d\d \d\d:\d\d)$", plain(item))
        if m:
            events.append({"what": m.group(1).strip(), "at": m.group(2)})
    txs = []
    start = page.find('id="card-txs"')
    for item in re.split(r'<div class="accordion-item">', page[start:])[1:] if start >= 0 else []:
        text = plain(item)
        sign = re.match(r"([+-])", text)
        amount = re.search(r"Amount: ([0-9.eE+-]+) FIRO", text)
        txid = re.search(r"TXID: ([0-9a-f]{64}(?:, ?[0-9a-f]{64})*)", text)
        if not (sign and amount):
            continue
        date = re.search(r"Date: (\d{4}-\d\d-\d\d \d\d:\d\d)", text)
        height = re.search(r"Blockheight: (\d+)", text)
        txs.append({
            "dir": "in" if sign.group(1) == "+" else "out",
            "amount": str(Decimal(amount.group(1))),
            "txids": re.split(r", ?", txid.group(1)) if txid else [],
            "date": date.group(1) if date else None,
            "height": int(height.group(1)) if height else None,
        })
    return events, txs


def parse_votes(posts):
    """Last committee tally posted in a proposal thread, or None.

    The committee secretary posts "Yes/Yay ... No/Nay ... Not yet voted ...".
    """
    found = None
    for p in posts:
        text = plain(re.sub(r"<aside.*?</aside>", " ", p.get("cooked", ""), flags=re.S))
        m = re.search(r"Yes/Yay(.*?)No/Nay(.*?)(?:Not yet voted(.*))?$", text)
        if not m:
            continue

        def names(s):
            s = re.split(r"(?i)thank you|discussion log", s or "")[0]
            return sorted({n.lower() for n in re.findall(r"@([A-Za-z0-9_.-]+)", s)})

        before = text[:m.start()]
        result = None
        for word, value in (("denied", "denied"), ("passed", "passed"), ("approved", "passed")):
            if re.search(rf"\bha(?:s|ve)(?: been)? {word}\b|\bit has {word}\b", before, re.I):
                result = value
        yes, no, wait = names(m.group(1)), names(m.group(2)), names(m.group(3))
        if not (yes or no):
            continue
        found = {"yes": yes, "no": no, "waiting": wait, "result": result,
                 "date": p["created_at"][:10], "post": p["post_number"]}
    return found


def payers(tx):
    """Transparent addresses that paid for a transaction ("" marks a private input)."""
    out = set()
    for v in tx.get("vin", []):
        addr = v.get("addr") or ""
        out.add(addr if re.fullmatch(r"[a-zA-Z0-9]{34}", addr) else "")
    return sorted(out)


def classify_source(tx, fund=FUND):
    """Who funded this transaction, judged from its inputs."""
    addrs = set(payers(tx))
    if addrs == {fund}:
        return "fund"
    if fund in addrs:
        return "mixed"
    return "private" if "" in addrs or not addrs else "other"


def pays_fund(tx, fund=FUND):
    """True when a transaction the fund did not start pays the fund address."""
    return fund not in payers(tx) and any(
        fund in (v.get("scriptPubKey", {}).get("addresses") or []) for v in tx.get("vout", []))


def overruled(p):
    """Date a proposal was opened for funding after a "denied" tally, or None."""
    v = p["votes"]
    if not v or v["result"] != "denied":
        return None
    later = [e["at"][:10] for e in p["events"]
             if e["what"].endswith("to 'Funding Required'") and e["at"][:10] > v["date"]]
    return later[-1] if later else None


def looks_like_test(p):
    """Drop form-testing entries that never left the idea stage."""
    title = (p["headline"] or "").strip().lower()
    return p["status"] == "idea" and (
        Decimal(str(p["funds_target"])) <= 5
        or re.match(r"(zz|test\b|a junk|i\d+ )", title) is not None)


# ---------------------------------------------------------------- collecting

def thread_posts(fetch, topic):
    first = fetch.json(f"{FORUM}/t/{topic}.json")
    stream = first["post_stream"]
    posts = {p["id"]: p for p in stream["posts"]}
    rest = [i for i in stream["stream"] if i not in posts]
    for n in range(0, len(rest), 20):
        q = "&".join(f"post_ids[]={i}" for i in rest[n:n + 20])
        for p in fetch.json(f"{FORUM}/t/{topic}/posts.json?{q}")["post_stream"]["posts"]:
            posts[p["id"]] = p
    return sorted(posts.values(), key=lambda p: p["post_number"])


def collect(out, log=print):
    fetch = Fetcher()
    old = json.loads(out.read_text()) if out.exists() else {}
    known_tx = old.get("transactions", {})
    settled = {p["slug"]: p for p in old.get("proposals", [])
               if p["status"] == "Completed" and p.get("settled")}

    listing = fetch.json(FCS + "/api/1/proposals")["data"]
    kept = [p for p in listing if not looks_like_test(p)]
    log(f"{len(listing)} proposals listed, {len(kept)} kept")

    proposals, chain = [], dict(known_tx)
    for i, p in enumerate(kept, 1):
        slug = p["slug"]
        prev = settled.get(slug)
        if prev and prev["updated"] == p["date_updated"]:
            proposals.append(prev)
            continue
        log(f"[{i}/{len(kept)}] {slug}")
        events, txs = parse_proposal_page(
            fetch.get(f"{FCS}/proposals/{urllib.parse.quote(urllib.parse.unquote(slug))}"))
        for t in txs:
            for txid in t["txids"]:
                if txid in chain and chain[txid].get("source") != "unknown":
                    continue
                try:
                    raw = fetch.json(f"{API}/tx/{txid}")
                    chain[txid] = {
                        "source": classify_source(raw),
                        "payers": payers(raw)[:5],
                        "to_fund": pays_fund(raw),
                        "time": raw.get("time"),
                        "height": raw.get("blockheight"),
                        "out": str(sum((Decimal(str(v["value"])) for v in raw["vout"]), Decimal(0))),
                    }
                except (urllib.error.HTTPError, RuntimeError) as e:
                    log(f"  explorer has no {txid}: {e}")
                    chain[txid] = {"source": "unknown", "time": None, "height": None, "out": None}
        link = re.search(r"/t/(?:[^/]+/)?(\d+)", p["discourse_topic_link"] or "")
        topic = link.group(1) if link else TOPICS.get(slug)
        votes = None
        if topic:
            try:
                votes = parse_votes(thread_posts(fetch, topic))
            except (urllib.error.HTTPError, RuntimeError) as e:
                log(f"  no forum thread: {e}")
        proposals.append({
            "slug": slug, "title": (p["headline"] or "").strip(), "author": p["user"],
            "category": p["category"], "status": p["status"],
            "target": str(Decimal(str(p["funds_target"]))),
            "created": p["date_posted"][:10], "updated": p["date_updated"],
            "topic": topic,
            "events": events, "txs": txs, "votes": votes,
            "settled": p["status"] == "Completed"
                       and all(chain[x]["source"] != "unknown" for t in txs for x in t["txids"]),
        })

    addr = fetch.json(f"{API}/addr/{FUND}?noTxList=1")
    tip = fetch.json(f"{API}/status")["info"]["blocks"]
    now = datetime.now(timezone.utc)
    history = {h["date"]: h for h in old.get("history", [])}
    history[now.date().isoformat()] = {
        "date": now.date().isoformat(), "height": tip, "balance": str(Decimal(str(addr["balance"])))}
    ledger = {
        "generated": now.strftime("%Y-%m-%d %H:%M UTC"),
        "fund": {"address": FUND, "balance": str(Decimal(str(addr["balance"]))), "tip": tip,
                 "start_block": FUND_START_BLOCK, "per_block": str(FUND_PER_BLOCK)},
        "history": sorted(history.values(), key=lambda h: h["date"]),
        "proposals": proposals, "transactions": chain,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(ledger, indent=1, sort_keys=True) + "\n")
    tmp.replace(out)
    log(f"wrote {out} after {fetch.count} requests")
    return ledger


# ---------------------------------------------------------------- figures

def block_income(tip):
    blocks = max(0, min(tip, SUBSIDY_ENDS - 1) - FUND_START_BLOCK + 1)
    return blocks * FUND_PER_BLOCK


def tx_date(t, chain):
    if t["date"]:
        return t["date"][:10]
    times = [chain[x]["time"] for x in t["txids"] if chain.get(x, {}).get("time")]
    return datetime.fromtimestamp(min(times), timezone.utc).date().isoformat() if times else None


def rows(ledger):
    """One row per movement shown on an FCS page, oldest first.

    dir is "in" (to the proposal), "out" (to the proposer) or "to_fund".
    """
    out = []
    for p in ledger["proposals"]:
        for t in p["txs"]:
            sources = {ledger["transactions"].get(x, {}).get("source", "unknown") for x in t["txids"]}
            to_fund = t["dir"] == "out" and bool(t["txids"]) and all(
                ledger["transactions"].get(x, {}).get("to_fund") for x in t["txids"])
            out.append({
                "date": tx_date(t, ledger["transactions"]), "dir": "to_fund" if to_fund else t["dir"],
                "amount": Decimal(t["amount"]), "slug": p["slug"], "title": p["title"],
                "author": p["author"], "category": p["category"], "txids": t["txids"],
                "source": sources.pop() if len(sources) == 1 else ("mixed" if sources else "unknown"),
            })
    return sorted(out, key=lambda r: (r["date"] or "", r["slug"]))


def summary(ledger):
    rs = rows(ledger)
    paid = [r for r in rs if r["dir"] == "out"]
    got = [r for r in rs if r["dir"] == "in"]
    by_source, by_year, by_cat = Counter(), defaultdict(Decimal), defaultdict(Decimal)
    for r in got:
        by_source[r["source"]] += r["amount"]
    for r in paid:
        by_year[(r["date"] or "unknown")[:4]] += r["amount"]
        by_cat[r["category"]] += r["amount"]
    return {"paid": sum((r["amount"] for r in paid), Decimal(0)), "payments": len(paid),
            "to_fund": sum((r["amount"] for r in rs if r["dir"] == "to_fund"), Decimal(0)),
            "received": sum((r["amount"] for r in got), Decimal(0)), "by_source": dict(by_source),
            "by_year": dict(by_year), "by_category": dict(by_cat),
            "income": block_income(ledger["fund"]["tip"])}


def check(ledger):
    """Return a list of problems; an empty list means the ledger is consistent."""
    bad = []
    seen = {}
    for p in ledger["proposals"]:
        got = sum((Decimal(t["amount"]) for t in p["txs"] if t["dir"] == "in"), Decimal(0))
        paid = sum((Decimal(t["amount"]) for t in p["txs"] if t["dir"] == "out"), Decimal(0))
        if paid - got > max(Decimal("0.01"), got / 1000):  # network fees and rounding
            bad.append(f"{p['slug']}: paid {paid} but its page shows only {got} received")
        for t in p["txs"]:
            if not t["txids"]:
                bad.append(f"{p['slug']}: {t['dir']} {t['amount']} has no transaction id")
            for x in t["txids"]:
                c = ledger["transactions"].get(x)
                if not c or c["source"] == "unknown":
                    bad.append(f"{p['slug']}: {x} not found on the explorer")
                key = (x, t["dir"])
                if key in seen and seen[key] != p["slug"]:
                    bad.append(f"{x} is listed under both {seen[key]} and {p['slug']}")
                seen[key] = p["slug"]
    return bad


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["collect", "build", "check"])
    ap.add_argument("--data", type=Path, default=ROOT / "data" / "ledger.json")
    ap.add_argument("--site", type=Path, default=ROOT / "site")
    a = ap.parse_args(argv)
    if a.command == "collect":
        collect(a.data)
        return 0
    ledger = json.loads(a.data.read_text())
    if a.command == "build":
        from render import build
        build(ledger, a.site)
        print(f"wrote {a.site}")
        return 0
    problems = check(ledger)
    print("\n".join(problems) or "ledger is consistent")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
