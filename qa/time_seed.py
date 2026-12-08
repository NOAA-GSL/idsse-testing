"""Time how long generated test profiles take to show up in the DSD UI (GSL QA).

Submits COUNT profiles through the DSD API (the same profiles random_profile_generator.py makes),
records when DSD accepted each one, then polls the DSD API's /eventportfolios endpoint (what the DSD
page reads) and records, per profile, when its event portfolio first appears and when it reaches
each status. A portfolio's `uuid` is the id of the profile it was built from.

Stages reported:
  accepted  DSD answered the POST (the profile exists in DSD / the NWSC proxy)
  visible   the profile's event portfolio is listed by /eventportfolios (shows in the DSD UI)
  done      the portfolio reached one of --done_statuses (default COMPLETE, SCHEDULED, FAILED)

Usage (from idsse-testing/qa, with the venv that has requests + pyproj):
  python time_seed.py --office BOU --count 10 --region CONUS --max_severity_levels 2 --insecure
  python time_seed.py --help
"""

import argparse
import csv
import importlib.util
import logging
import os
import statistics
import sys
import time
from datetime import datetime, timezone

import requests
import urllib3

GENERATOR_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "python", "idsse", "testing", "utils", "random_profile_generator.py",
)

logger = logging.getLogger("time_seed")


def load_generator():
    """Import random_profile_generator.py by path (it isn't on sys.path as a package module)."""
    spec = importlib.util.spec_from_file_location("random_profile_generator", GENERATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def now() -> float:
    return time.monotonic()


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    minutes, secs = divmod(seconds, 60)
    return f"{int(minutes)}m{secs:04.1f}s" if minutes else f"{secs:.1f}s"


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def summarize(label: str, durations: list[float], expected: int) -> None:
    if not durations:
        print(f"  {label:<13} none of {expected} reached this stage")
        return
    print(
        f"  {label:<13} {len(durations):>3}/{expected:<3} "
        f"first {fmt(min(durations)):>8}  median {fmt(statistics.median(durations)):>8}  "
        f"p90 {fmt(percentile(durations, 90)):>8}  last {fmt(max(durations)):>8}"
    )


def submit(gen_module, vulns: list[dict], base_url: str, verify: bool, t0: float) -> dict:
    """POST each profile and record when DSD accepted it. Returns {profile_id: {"name", "accepted"}}."""
    tracked: dict[str, dict] = {}
    for vuln in vulns:
        responses = gen_module.submit_vulnerabilities([vuln], base_url, verify=verify)
        new_id, response = responses[0]
        if new_id:
            tracked[new_id] = {"name": vuln.get("name", ""), "accepted": now() - t0, "statuses": {}}
        else:
            logger.warning("DSD rejected a profile: %s %s", response.status_code, response.text[:200])
    return tracked


def poll(tracked: dict, base_url: str, office: str, verify: bool, t0: float,
         done_statuses: set[str], interval: float, timeout: float) -> None:
    """Poll /eventportfolios until every tracked profile is done (or timeout)."""
    url = f"{base_url}/eventportfolios"
    last_report = 0.0
    while True:
        elapsed = now() - t0
        try:
            response = requests.get(url, params={"office": office}, verify=verify, timeout=30)
            response.raise_for_status()
            portfolios = {p.get("uuid"): p for p in response.json()}
        except (requests.RequestException, ValueError) as exc:
            logger.warning("poll failed at %s: %s", fmt(elapsed), exc)
            portfolios = {}

        for profile_id, info in tracked.items():
            portfolio = portfolios.get(profile_id)
            if not portfolio:
                continue
            info.setdefault("visible", elapsed)
            status = portfolio.get("status") or "UNKNOWN"
            info["statuses"].setdefault(status, elapsed)
            info["status"] = status
            if status in done_statuses:
                info.setdefault("done", elapsed)

        visible = sum(1 for i in tracked.values() if "visible" in i)
        done = sum(1 for i in tracked.values() if "done" in i)
        if elapsed - last_report >= 30 or done == len(tracked):
            logger.info("%8s  visible %d/%d  done %d/%d", fmt(elapsed), visible, len(tracked),
                        done, len(tracked))
            last_report = elapsed
        if done == len(tracked):
            return
        if elapsed >= timeout:
            logger.warning("timeout after %s; %d/%d done", fmt(elapsed), done, len(tracked))
            return
        time.sleep(interval)


def write_csv(path: str, tracked: dict, statuses: list[str]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["profile_id", "name", "accepted_s", "visible_s", "done_s", "final_status"]
                        + [f"{s.lower()}_s" for s in statuses])
        for profile_id, info in tracked.items():
            writer.writerow(
                [profile_id, info["name"], round(info["accepted"], 1),
                 round(info["visible"], 1) if "visible" in info else "",
                 round(info["done"], 1) if "done" in info else "",
                 info.get("status", "NOT VISIBLE")]
                + [round(info["statuses"][s], 1) if s in info["statuses"] else "" for s in statuses]
            )


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--office", required=True, help="NWS office for the profiles, e.g. BOU")
    parser.add_argument("--base_url", default="https://wids-idsse-2/idss/dsd/api",
                        help="DSD API base URL (default: GSL QA)")
    parser.add_argument("--count", type=int, default=None,
                        help="profiles to create (default: enough to use every weather variable)")
    parser.add_argument("--region", default=None, help="NBM region, e.g. CONUS (default: random)")
    parser.add_argument("--max_severity_levels", type=int, default=1,
                        help="severity levels per weather threshold (default: 1)")
    parser.add_argument("--done_statuses", default="COMPLETE,SCHEDULED,FAILED",
                        help="comma-separated portfolio statuses that count as done "
                             "(default: COMPLETE,SCHEDULED,FAILED)")
    parser.add_argument("--interval", type=float, default=5.0, help="seconds between polls (default: 5)")
    parser.add_argument("--timeout", type=float, default=1800.0,
                        help="give up after this many seconds (default: 1800)")
    parser.add_argument("--csv", default=None, help="also write per-profile timings to this CSV file")
    parser.add_argument("--insecure", action="store_true",
                        help="skip TLS certificate verification (QA uses self-signed certificates)")
    parser.add_argument("--conus_bounds", default="outline", choices=("outline", "grid"),
                        help="where CONUS profiles may be placed (default: outline of the lower 48)")
    parser.add_argument("--scheduled_count", type=int, default=1,
                        help="profiles that start after the end of the forecast, so they are "
                             "SCHEDULED (default: 1); all others start inside it")
    args = parser.parse_args()

    verify = not args.insecure
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    done_statuses = {s.strip().upper() for s in args.done_statuses.split(",") if s.strip()}

    gen_module = load_generator()
    vulns = gen_module.ProfileGenerator(conus_bounds=args.conus_bounds).generate_vulnerabilities(
        args.office, count=args.count, region=args.region,
        max_severity_levels=args.max_severity_levels, scheduled_count=args.scheduled_count,
    )
    print(f"{utc_stamp()}  submitting {len(vulns)} profiles to {args.base_url} (office {args.office})")

    t0 = now()
    tracked = submit(gen_module, vulns, args.base_url, verify, t0)
    print(f"{utc_stamp()}  DSD accepted {len(tracked)}/{len(vulns)} in {fmt(now() - t0)}; polling "
          f"/eventportfolios every {args.interval:g}s (timeout {fmt(args.timeout)})")
    if not tracked:
        return 1

    poll(tracked, args.base_url, args.office, verify, t0, done_statuses, args.interval, args.timeout)

    # ---- report (all times are seconds since the first POST) ----
    all_statuses = sorted({s for i in tracked.values() for s in i["statuses"]})
    print("")
    print(f"Timing for {len(tracked)} profiles (seconds since the first POST):")
    summarize("accepted", [i["accepted"] for i in tracked.values()], len(tracked))
    summarize("visible", [i["visible"] for i in tracked.values() if "visible" in i], len(tracked))
    summarize("done", [i["done"] for i in tracked.values() if "done" in i], len(tracked))
    print("  per status (first seen):")
    for status in all_statuses:
        summarize(f"  {status}", [i["statuses"][status] for i in tracked.values()
                                  if status in i["statuses"]], len(tracked))
    final = {}
    for info in tracked.values():
        final[info.get("status", "NOT VISIBLE")] = final.get(info.get("status", "NOT VISIBLE"), 0) + 1
    print("  final statuses:", ", ".join(f"{k} {v}" for k, v in sorted(final.items())))
    stragglers = [i["name"] for i in tracked.values() if "done" not in i]
    if stragglers:
        print("  not done:", ", ".join(stragglers[:20]) + (" ..." if len(stragglers) > 20 else ""))

    if args.csv:
        write_csv(args.csv, tracked, all_statuses)
        print(f"  per-profile timings written to {args.csv}")
    return 0 if not stragglers else 2


if __name__ == "__main__":
    sys.exit(main())
