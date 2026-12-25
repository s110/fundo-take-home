"""Review one Plaid /transactions/get response of your own. Nothing is scored: there is no ground truth.

  python3 review.py their_file.json --name "Acme LLC" --owner "Jane Doe" --industry restaurant
  python3 review.py their_file.json --provider sonnet --offline

Prints every pattern the reviewer changed or sent to a person, and the features and offer before and after.
Writes <file>.review.jsonl next to the input, and keeps the model replies in <file>.cache.jsonl (not in
the committed cache, so a private file never reaches the repository).
"""
import argparse
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from fundo import credit, engine, reviewer
from fundo.llm import LLM, PROVIDERS


def iso_date(value):
    """Dates are compared as text later, so only the exact YYYY-MM-DD form is usable."""
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


def load_plaid(path):
    """Read the file and fill the fields the pipeline needs, with a warning for each kind of gap."""
    try:
        plaid = json.loads(Path(path).read_bytes())  # bytes: json finds the encoding, with or without a BOM
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot read {path}: {e}")
    if not isinstance(plaid, dict):
        raise SystemExit(f"{path} is not a /transactions/get response: expected a JSON object with \"transactions\"")
    given = plaid.get("transactions") or []
    txns = [t for t in given
            if t.get("transaction_id") and isinstance(t.get("amount"), (int, float)) and iso_date(t.get("date"))]
    needs = "transaction_id, a numeric amount and a YYYY-MM-DD date"
    if not txns:
        raise SystemExit(f"no usable transactions in {path}: {len(given)} found; each one needs {needs}")
    if len(txns) < len(given):
        print(f"WARNING: skipped {len(given) - len(txns)} of {len(given)} transactions; each one needs {needs}")
    unique = {t["transaction_id"]: t for t in txns}
    received = len(given) - (len(txns) - len(unique))
    if len(unique) < len(txns):  # joined pages can overlap; each copy would count again in the revenue and the offer
        print(f"WARNING: skipped {len(txns) - len(unique)} repeated transactions (same transaction_id)")
        txns = list(unique.values())
    total = plaid.get("total_transactions")
    if isinstance(total, int) and total > received:
        print(f"WARNING: the file has {received} of {total} transactions; Plaid paginates. Fetch every page first.")
    cleaned = [t for t in txns if not t.get("original_description")]
    if cleaned:
        print(f"WARNING: {len(cleaned)} of {len(txns)} transactions have no original_description; using the cleaned name")
    for t in cleaned:
        t["original_description"] = t.get("name") or t.get("merchant_name") or ""
    uncategorized = sum(not (t.get("personal_finance_category") or {}).get("detailed") for t in txns)
    if uncategorized:
        print(f"WARNING: {uncategorized} of {len(txns)} transactions have no personal_finance_category; "
              "the model sees UNKNOWN")
    for t in txns:
        pfc = t.get("personal_finance_category") or {}
        t["personal_finance_category"] = {"detailed": pfc.get("detailed") or "UNKNOWN",
                                          "confidence_level": pfc.get("confidence_level") or "UNKNOWN"}
        t["account_id"] = t.get("account_id") or "unknown"
    known = {a["account_id"]: a.get("subtype") or a.get("type") or "unknown"
             for a in plaid.get("accounts") or [] if a.get("account_id")}
    undescribed = sorted({t["account_id"] for t in txns} - set(known))
    if undescribed:
        print(f"WARNING: \"accounts\" does not describe {len(undescribed)} of the account ids in the transactions; "
              "the model sees an unknown account")
    for acc in undescribed:
        known[acc] = f"unknown account {acc}"
    plaid["accounts"] = [{"account_id": a, "subtype": s} for a, s in known.items()]
    plaid["transactions"] = txns
    return plaid


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("plaid_json")
    ap.add_argument("--name", default="Unknown business")
    ap.add_argument("--owner", default="unknown")
    ap.add_argument("--industry", default="unknown")
    ap.add_argument("--provider", choices=list(PROVIDERS), default="haiku")
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")  # bank text and model reasons can hold characters the terminal lacks

    plaid = load_plaid(args.plaid_json)
    txns = plaid["transactions"]
    biz = {"business_id": Path(args.plaid_json).stem, "name": args.name, "owner": args.owner,
           "industry": args.industry, **credit.history(txns)}
    if biz["history_days"] < 85:
        print(f"WARNING: {biz['history_days']} days of history; monthly figures use the observed days")
    legacy = engine.label_all(txns)
    out = Path(args.plaid_json).with_suffix(".review.jsonl")
    try:
        out.open("a").close()  # before any model call: the reply cache goes to the same directory
    except OSError as e:
        raise SystemExit(f"cannot write next to the input file: {e}")
    llm = LLM(args.provider, offline=args.offline, cache_path=Path(args.plaid_json).with_suffix(".cache.jsonl"))
    decisions, _ = reviewer.review([(biz, plaid)], legacy, llm)

    out.write_text("".join(json.dumps(decisions[t], sort_keys=True) + "\n" for t in sorted(decisions)))
    shown, unreviewed = {}, {}
    for r in decisions.values():
        if r["action"] == "unreviewed":
            unreviewed[r["pattern_id"]] = r["status"]
        elif r["action"] != "keep":
            shown.setdefault(r["pattern_id"], []).append(r)
    if unreviewed:
        print(f"WARNING: {len(unreviewed)} patterns unreviewed (no valid model reply); they keep the keyword label")
        for status, n in Counter(unreviewed.values()).most_common(3):
            print(f"  {n:>3} x {status}")
    for pid, rs in sorted(shown.items()):
        r, s = rs[0], rs[0]["suggestion"]
        if s:
            change = f"-> {s['group']} (business={s['is_business']}, confidence {s['confidence']})"
            reason = s["reason"]
        else:
            change = "(keyword label kept)"
            reason = f"The text addresses the reviewer, and there is no valid model reply: {r['status']}"
        print(f"\n{r['action']:<16} {len(rs):>3} txns  {r['legacy']['group']} {change}\n"
              f"  {r['description'][:100]}\n  {reason}")
    for name in ("legacy", "final"):
        labels = {tid: {"group": r[name]["group"], "is_business": r[name]["is_business"]} for tid, r in decisions.items()}
        f = credit.features(txns, labels, biz)
        print(f"\n{name:>8}: " + ", ".join(f"{k}={v:,.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in f.items()))
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
