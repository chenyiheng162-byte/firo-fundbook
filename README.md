# Firo Fundbook

A static page that answers four questions about the Firo Community Fund: how much is in the fund address, how much is already promised, what was paid out, and where each payment can be checked on chain.

It reads public data only:

- proposals, status changes and payment transaction ids from funding.firo.org
- committee tallies from the proposal threads on forum.firo.org
- the fund balance and every transaction from explorer.firo.org

The result is plain HTML and CSS with no JavaScript, plus `ledger.json` and `payments.csv` for reuse.

## Run it

Python 3.9 or newer. There is nothing to install.

```
python3 fundbook.py collect   # writes data/ledger.json
python3 fundbook.py build     # writes site/
python3 fundbook.py check     # lists entries that need a second look
python3 fundbook.py audit     # compares every payout with the chain again
python3 -m unittest discover -s tests
```

The first `collect` makes a few hundred requests with a pause between them and takes about 20 minutes. Later runs skip completed proposals that have not changed, and never fetch a known transaction twice.

`.github/workflows/update.yml` refreshes the ledger once a day and publishes it with GitHub Pages, so there is no server to pay for.

## Correct an entry

Add the proposal to `data/corrections.json` with the fields to change and a `note` that says why. The daily update never overwrites that file, and the site lists every correction with its note.

## What it does not show

- Coins the fund moves without FCS, for example into Spark, into liquidity or for exchange costs.
- The sender, when a proposal was funded from Spark or Lelantus. The ledger marks these as private.
- Committee votes that were only given in chat after the last tally in the forum.

`site/method.html` explains each figure.

## License

MIT
