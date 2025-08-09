#!/usr/bin/env python3
import http.client, urllib.parse
from datetime import datetime
import os, sys, re, argparse, json
from dotenv import load_dotenv

load_dotenv(verbose=True)

# ========= ENV / Defaults =========
RAPIDAPI_KEY  = os.getenv("RAPIDAPI_KEY", "")
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "kiwi-com-cheap-flights.p.rapidapi.com")

CURRENCY = "usd"
LOCALE   = "en"

# Long-weekend rule: Thu/Fri → Sun/Mon, 3–4 days
DEPART_WD = {3, 4}  # Thu, Fri  (Mon=0)
RETURN_WD = {6, 0}  # Sun, Mon
MIN_DAYS, MAX_DAYS = 3, 4

IATA_RE = re.compile(r"^[A-Za-z]{3}$")

def valid_iata(s: str) -> str:
    if not IATA_RE.match(s or ""):
        raise argparse.ArgumentTypeError("must be a 3-letter IATA code (e.g., SAN)")
    return s.upper()

def valid_adults(s: str) -> int:
    try:
        n = int(s)
    except ValueError:
        raise argparse.ArgumentTypeError("adults must be an integer 1–9")
    if not (1 <= n <= 9):
        raise argparse.ArgumentTypeError("adults must be 1–9")
    return n

def parse_args():
    p = argparse.ArgumentParser(
        description="Cheapest nonstop long-weekend fares using RapidAPI (kiwi-com-cheap-flights) via http.client."
    )
    p.add_argument("-o", "--origin", type=valid_iata, default="SAN", help="Origin IATA (default: SAN)")
    p.add_argument("-d", "--destination", type=valid_iata, default="SAT", help="Destination IATA (default: SAT)")
    p.add_argument("-a", "--adults", type=valid_adults, default=2, help="Adults 1–9 (default: 2)")
    p.add_argument("--limit", type=int, default=50, help="Max results to fetch (default: 50)")
    return p.parse_args()

def build_query(origin, dest, adults, limit):
    """
    Build the /round-trip query string matching your template, but parameterized.
    We restrict bags to carry-on, cabin to ECONOMY, transportTypes=FLIGHT.
    We include all weekdays on outbound to let the API return a broad set,
    then we'll filter for Thu/Fri → Sun/Mon & 3–4 days in our code.
    """
    outbound_days = "SUNDAY,WEDNESDAY,THURSDAY,FRIDAY,SATURDAY,MONDAY,TUESDAY"
    q = {
        # Use Airport:CODE taxonomy (works for typical airport searches)
        "source":       f"Airport:{origin}",
        "destination":  f"Airport:{dest}",
        "currency":     CURRENCY,
        "locale":       LOCALE,
        "adults":       str(adults),
        "children":     "0",
        "infants":      "0",
        "handbags":     str(adults),  # 1 carry-on per adult
        "holdbags":     "1",
        "cabinClass":   "ECONOMY",
        "sortBy":       "PRICE",        # PRICE or QUALITY (your template used QUALITY)
        "sortOrder":    "ASCENDING",
        # Allow flexibility flags (copied from your template to stay compatible)
        "applyMixedClasses": "true",
        "allowReturnFromDifferentCity": "true",
        "allowChangeInboundDestination": "true",
        "allowChangeInboundSource": "true",
        "allowDifferentStationConnection": "true",
        "enableSelfTransfer": "true",
        "allowOvernightStopover": "true",
        "enableTrueHiddenCity": "true",
        "enableThrowAwayTicketing": "true",
        # We’ll let the API return a wide set, then filter by weekday + length locally:
        "outbound": outbound_days,
        "transportTypes": "FLIGHT",
        "contentProviders": "FLIXBUS_DIRECTS,FRESH,KAYAK,KIWI",  # from your template
        "limit": str(limit),
    }
    return "/round-trip?" + urllib.parse.urlencode(q)  # keep commas/colons

def iso_or_none(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None

def weekday_okay(dtobj, allowed):
    return dtobj is not None and dtobj.weekday() in allowed

def trip_len_days(dep_dt, ret_dt):
    if dep_dt and ret_dt:
        return (ret_dt.date() - dep_dt.date()).days
    return None

def looks_nonstop(itin):
    """
    Try to infer nonstop. Different payloads exist; we look for either
    a 'stops' count == 0, or exactly one segment per direction.
    """
    # Common fields we've seen: 'stops', 'segments', 'legs', 'routes'
    if isinstance(itin, dict):
        # direct hint
        if "stops" in itin and isinstance(itin["stops"], int):
            return itin["stops"] == 0
        # segments array per leg
        for key in ("segments", "legs", "routes"):
            segs = itin.get(key)
            if isinstance(segs, list) and len(segs) == 1:
                return True
    return False  # default conservative

def extract_itineraries(payload):
    """
    Try to normalize results from kiwi-com-cheap-flights /round-trip output.
    Returns a list of dicts: {price, currency, outbound_depart, inbound_depart, nonstop?}
    When structure is unknown, returns [] and the caller can print raw payload.
    """
    out = []

    # Case A: top-level 'items' list (common aggregator shape)
    items = []
    if isinstance(payload, dict):
        for key in ("items", "results", "data", "trips", "offers"):
            if key in payload and isinstance(payload[key], list):
                items = payload[key]
                break

    for it in items:
        price = None
        curr  = None

        # price/currency guesses
        if isinstance(it.get("price"), dict):
            price = it["price"].get("amount") or it["price"].get("value")
            curr  = it["price"].get("currency")
        if price is None and "price" in it and isinstance(it["price"], (int, float, str)):
            try:
                price = float(it["price"])
            except Exception:
                pass
        if curr is None:
            curr = (payload.get("currency") if isinstance(payload.get("currency"), str) else None) or CURRENCY.upper()

        # legs
        outbound = it.get("outbound") or it.get("out") or it.get("go") or {}
        inbound  = it.get("inbound")  or it.get("back") or it.get("return") or {}

        dep_out = iso_or_none(outbound.get("departure") or outbound.get("local_departure") or outbound.get("time"))
        dep_in  = iso_or_none(inbound.get("departure")  or inbound.get("local_departure")  or inbound.get("time"))

        nonstop = looks_nonstop(outbound) and looks_nonstop(inbound)

        out.append({
            "price": price,
            "currency": curr or CURRENCY.upper(),
            "out_depart": dep_out,
            "in_depart":  dep_in,
            "nonstop": nonstop
        })

    return out

def main():
    args = parse_args()
    if not RAPIDAPI_KEY:
        print("Missing RAPIDAPI_KEY env var.", file=sys.stderr)
        sys.exit(1)

    path = build_query(args.origin, args.destination, args.adults, args.limit)
    print("".join([f"\n&{x}" for x in path.split("&")]) + "\n\n")  # print query params for debugging
    headers = {
        "x-rapidapi-key": RAPIDAPI_KEY,
        "x-rapidapi-host": RAPIDAPI_HOST,
    }
    print(path)
    try:
        conn = http.client.HTTPSConnection(RAPIDAPI_HOST, timeout=40)
        conn.request("GET", path, headers=headers)
        print(f"Request sent to {RAPIDAPI_HOST}{path} with headers: {headers}", file=sys.stderr)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
    except Exception as e:
        print(f"Request failed: {e}", file=sys.stderr)
        sys.exit(2)

    if res.status < 200 or res.status >= 300:
        print(f"HTTP {res.status} {res.reason}\n{raw[:500]!r}", file=sys.stderr)
        sys.exit(3)

    # Parse JSON; if structure is unfamiliar, print raw and exit
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as e:
        print(f"JSON decode failed: {e}\n{raw[:500]!r}", file=sys.stderr)
        sys.exit(4)

    itineraries = extract_itineraries(payload)

    # If we can’t recognize the schema, show the payload for one-time inspection
    if not itineraries:
        print("Unrecognized response shape. Raw payload follows:\n")
        print(json.dumps(payload, indent=2)[:20000])
        sys.exit(0)

    # Filter for long-weekend rules and nonstop
    filtered = []
    for it in itineraries:
        dep_ok = weekday_okay(it["out_depart"], DEPART_WD)
        ret_ok = weekday_okay(it["in_depart"],  RETURN_WD)
        length = trip_len_days(it["out_depart"], it["in_depart"])
        dur_ok = length is not None and MIN_DAYS <= length <= MAX_DAYS
        if dep_ok and ret_ok and dur_ok and it["nonstop"]:
            filtered.append(it)

    # Sort by total price (approx per-person * adults if we only have pp pricing)
    for it in filtered:
        try:
            it["_total"] = float(it["price"]) * args.adults if it["price"] is not None else math.inf
        except Exception:
            it["_total"] = math.inf
    filtered.sort(key=lambda x: x["_total"])

    # Print results
    print(f"\n{args.origin} ↔ {args.destination} (RapidAPI: {RAPIDAPI_HOST}), {args.adults} adult(s)")
    print("Nonstop long weekends (Thu/Fri → Sun/Mon, 3–4 days), sorted by total est. price\n")
    if not filtered:
        print("No qualifying itineraries found in this response. Consider increasing --limit.")
        # Show a brief peek at first few returned (unfiltered) so you can tune:
        peek = itineraries[:5]
        if peek:
            print("\nSample of returned items (pre-filter):")
            for i, it in enumerate(peek, 1):
                od = it['out_depart'].strftime("%Y-%m-%d %H:%M") if it['out_depart'] else "?"
                idt = it['in_depart'].strftime("%Y-%m-%d %H:%M") if it['in_depart'] else "?"
                print(f"  {i:>2}. price={it['price']} {it['currency']}  out={od}  back={idt}  nonstop={it['nonstop']}")
        return

    print("Price     Outbound (local)       Return (local)        Nonstop")
    print("--------- ---------------------- ---------------------- -------")
    for it in filtered:
        od = it['out_depart'].strftime("%Y-%m-%d %H:%M") if it['out_depart'] else "?"
        idt = it['in_depart'].strftime("%Y-%m-%d %H:%M") if it['in_depart'] else "?"
        total = f"{int(round(it['_total']))} {it['currency']}"
        print(f"{total:>9} {od:>22} {idt:>22} {str(it['nonstop']).upper():>7}")

if __name__ == "__main__":
    main()
# This script is designed to be run as a standalone Python program.
