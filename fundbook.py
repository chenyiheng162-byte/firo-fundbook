#!/usr/bin/env python3
"""Firo Fundbook: a static, verifiable ledger of the Firo Community Fund.

    python3 fundbook.py collect   # read public sources, write data/ledger.json
    python3 fundbook.py build     # turn data/ledger.json into site/
    python3 fundbook.py check     # re-verify the arithmetic of data/ledger.json
    python3 fundbook.py audit     # compare every payout with the chain again (about 10 minutes)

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

READER = 2  # raise this when a parser changes, so finished proposals are read again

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


# Headings the committee secretaries have used for each list of names since 2022.
VOTE_HEADINGS = (
    ("waiting", r"(?:Not yet voted|Not voted yet|(?:Have not|Haven[\u2019']t|Has not|Hasn[\u2019']t) voted)"),
    ("abstained", r"Abstained"),
    ("no", r"(?:No/Nay|Voted (?:No|Nay)|Nay)"),
    ("yes", r"(?:Yes/Yay|Yes/Aye|Voted (?:Yes|Aye)|Aye|Approved by)"),
)
# Members whose names appear in tallies without an @.
BARE_NAMES = {"sproxet", "nrsimha", "fiendish", "rehrar", "ryanapefiro", "ohgodagirl", "rasikhmorani"}
NUMBERS = {w: i for i, w in enumerate("zero one two three four five six seven".split())}


def parse_tally(text):
    """Read one post. Returns {yes, no, waiting, abstained, result} or None."""
    # A heading counts only when names follow it, or when it is one of the "X/Y" headings.
    marks = []
    for kind, pattern in VOTE_HEADINGS:
        for m in re.finditer(rf"(?<![\w/]){pattern}\b\s*(\([^)]*\))?\s*:?\s*(?=(@|\w+)|$)", text, re.I):
            follows = (m.group(2) or "").lower()
            bare = re.match(r"[\w.-]+", text[m.end():])
            if follows == "@" or (bare and bare.group(0).lower() in BARE_NAMES) or "/" in m.group(0):
                if not any(s < m.end() and m.start() < e for s, e, _ in marks):
                    marks.append((m.start(), m.end(), kind))
    marks.sort()
    lists = {"yes": set(), "no": set(), "waiting": set(), "abstained": set()}
    for i, (_, end, kind) in enumerate(marks):
        if kind == "yes":  # every tally starts with the yes list, so a second one replaces the first
            lists = {k: set() for k in lists}
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        for word in re.split(r"[\s,]+", re.sub(r"\([^)]*\)", " ", text[end:stop])):
            name = word.strip(".:;").lower()
            if name.startswith("@") and len(name) > 1:
                lists[kind].add(name[1:])
            elif name in BARE_NAMES:
                lists[kind].add(name)
            elif name:
                break  # the list of names is over
    # Chat logs are pasted into the same threads, so only the secretary's own sentence decides.
    said = re.sub(r"\[\d+/\d+/\d+ [^\]]*\].*?(?=Update on |$)", " ", text)
    result = None
    if re.search(r"\b(?:has|have)(?: been)? denied\b|majority has voted Nay|majority[^.]{0,30} voted Nay", said, re.I):
        result = "denied"
    elif re.search(r"\b(?:proposal|it|campaigns extension|therefore) (?:has|have|is)(?: been)? (?:passed|approved)\b"
                   r"|has effectively secured passage", said, re.I):
        result = "passed"
    votes = {k: sorted(v) for k, v in lists.items()}
    # When the post also gives a number, the names must agree with it; otherwise keep only the result.
    counts = [NUMBERS.get(n.lower(), n) for n in re.findall(
        r"\b(\d|one|two|three|four|five|six|seven) (?:out )?of (?:the )?\d (?:CFC )?members (?:have |has )?"
        r"(?:voted (?:aye|yes|in favor)|approved)", said, re.I)]
    if counts and votes["yes"] and int(counts[-1]) != len(votes["yes"]):
        votes = {k: [] for k in votes}
    if not result and sum(map(len, votes.values())) < 5:
        return None  # a chat log, not a tally of the seven members
    return dict(votes, result=result)


def parse_votes(posts):
    """Last committee tally posted in a proposal thread, or None."""
    found = None
    for p in posts:
        if p["post_number"] == 1:
            continue
        text = plain(re.sub(r"<aside.*?</aside>", " ", p.get("cooked", ""), flags=re.S))
        tally = parse_tally(text)
        if tally:
            found = dict(tally, date=p["created_at"][:10], post=p["post_number"])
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
               if p["status"] == "Completed" and p.get("settled") and old.get("reader") == READER}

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
        "reader": READER,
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


# ---------------------------------------------------------------- corrections and audit

def corrected(ledger, corrections):
    """Apply data/corrections.json: {slug: {"note": why, <field>: value, ...}}.

    collect never touches that file, so a correction survives the daily update.
    """
    known = {p["slug"] for p in ledger["proposals"]}
    for slug, fix in corrections.items():
        if slug not in known:
            raise ValueError(f"correction for an unknown proposal: {slug}")
        if not fix.get("note"):
            raise ValueError(f"correction without a note: {slug}")
    ledger = dict(ledger, corrections=corrections)
    ledger["proposals"] = [dict(p, **{k: v for k, v in corrections.get(p["slug"], {}).items() if k != "note"})
                           for p in ledger["proposals"]]
    return ledger


def payout_matches(amount, txs):
    """True when one output, or everything one address received across txs, equals amount."""
    totals = defaultdict(Decimal)
    outputs = []
    for tx in txs:
        for v in tx["vout"]:
            value = Decimal(str(v["value"]))
            outputs.append(value)
            for a in v.get("scriptPubKey", {}).get("addresses") or []:
                totals[a] += value
    return any(abs(v - amount) < Decimal("0.01") for v in outputs + list(totals.values()))


def audit(ledger, log=print):
    fetch = Fetcher(0.4)
    paid = [r for r in rows(ledger) if r["dir"] == "out"]
    bad = 0
    for r in paid:
        if not (r["txids"] and payout_matches(r["amount"], [fetch.json(f"{API}/tx/{x}") for x in r["txids"]])):
            bad += 1
            log(f"{r['date']} {r['amount']} FIRO, {r['slug']}: {'does not match' if r['txids'] else 'no transaction id'}")
    log(f"{len(paid) - bad} of {len(paid)} payouts match the chain to within 0.01 FIRO")
    return bad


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


def commitments(ledger):
    """Approved proposals that still wait for money or still hold some, newest first.

    "to_raise" is only filled for a proposal the committee passed. Open donation
    drives also have the status "Funding Required", but nobody owes them the rest.
    """
    moved = defaultdict(lambda: defaultdict(Decimal))
    for r in rows(ledger):
        moved[r["slug"]][r["dir"]] += r["amount"]
    out = []
    for p in ledger["proposals"]:
        if p["status"] == "idea":
            continue
        m = moved[p["slug"]]
        held = m["in"] - m["out"] - m["to_fund"]
        passed = bool(p["votes"]) and p["votes"]["result"] == "passed"
        to_raise = max(Decimal(p["target"]) - m["in"], Decimal(0)) \
            if p["status"] == "Funding Required" and passed else Decimal(0)
        if held >= 1 or to_raise >= 1:
            out.append({"slug": p["slug"], "title": p["title"], "author": p["author"], "status": p["status"],
                        "created": p["created"], "received": m["in"], "paid": m["out"],
                        "held": max(held, Decimal(0)), "to_raise": to_raise})
    return sorted(out, key=lambda c: c["created"], reverse=True)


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
    ap.add_argument("command", choices=["collect", "build", "check", "audit"])
    ap.add_argument("--data", type=Path, default=ROOT / "data" / "ledger.json")
    ap.add_argument("--site", type=Path, default=ROOT / "site")
    a = ap.parse_args(argv)
    if a.command == "collect":
        collect(a.data)
        return 0
    ledger = json.loads(a.data.read_text())
    fixes = a.data.with_name("corrections.json")
    ledger = corrected(ledger, json.loads(fixes.read_text()) if fixes.exists() else {})
    if a.command == "audit":
        return 1 if audit(ledger) else 0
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
