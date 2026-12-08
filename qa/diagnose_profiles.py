"""Explain why generated test profiles fail in the GSL QA environment.

Follows each test profile through the IDSS Engine and reports where and why it failed:

  submit        DSD rejected the POST                    -> HTTP status and response body
  no_portfolio  DSD accepted it, but no event portfolio  -> usually the NWSC gateway refused it
                appeared (e.g. "could not get any issueDts from DAS")
  failed        the portfolio reached status FAILED      -> usually the risk processor or DAS
  stuck         the portfolio was still CREATED /        -> still processing, or nothing picked it up
                PROCESSING when the wait ran out
  ok            reached a done status

For every profile that isn't ok it collects the log lines from each backend service that belong to
that profile (the profile id is passed along as the correlation id), picks the earliest error as
the likely cause, groups profiles by cause, and shows whether failures cluster on a region, shape,
weather element, hazard type or number of severity levels.

Two modes:
  --submit   generate and submit COUNT new profiles (with random_profile_generator.py, unchanged),
             then wait for them to finish
  (default)  diagnose the test profiles already in DSD for --office, using logs from --since

Logs are read with kubectl, only from the QA cluster: the kubeconfig/context must point at
--qa_server or the script stops. Pass --no_logs to skip log collection.

Examples (from idsse-testing/qa, with the venv that has requests + pyproj):
  python diagnose_profiles.py --office BOU --insecure --submit --count 20 --region CONUS
  python diagnose_profiles.py --office BOU --insecure --since 2h
"""

import argparse
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

import requests
import urllib3

GENERATOR_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "python", "idsse", "testing", "utils", "random_profile_generator.py",
)

# backend services to read logs from (Deployment names in the idsse namespace)
SERVICES = [
    "dsd-deployment",
    "nwsc-proxy-deployment",
    "nwsc-gateway-webserver-deployment",
    "ep-manager-deployment",
    "ep-webservice-deployment",
    "input-risk-processor-deployment",
    "risk-processor-deployment",
    "data-access-webservice-deployment",
    "data-access-service-deployment",
]
SHORT = {
    "dsd-deployment": "dsd",
    "nwsc-proxy-deployment": "proxy",
    "nwsc-gateway-webserver-deployment": "gateway",
    "ep-manager-deployment": "epm",
    "ep-webservice-deployment": "epm-web",
    "input-risk-processor-deployment": "input-rp",
    "risk-processor-deployment": "rp",
    "data-access-webservice-deployment": "das-web",
    "data-access-service-deployment": "das",
}
# Some lines that belong to a profile don't carry its id. In these services they follow a "start"
# line that does, so a profile's block runs from its start line to the next start line.
BLOCK_STARTS = {
    "dsd-deployment": re.compile(r"Vulnerability created \(([0-9a-f-]{36})\)"),
    "nwsc-gateway-webserver-deployment": re.compile(r"Received new profile request"),
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ERROR_RE = re.compile(r"\b(ERROR|CRITICAL|Traceback|Exception|Unexpected response|Failed to|"
                      r"\(4\d\d\)|\(5\d\d\)|\b5\d\d Server Error)")
KEY_RE = re.compile(r"(ERROR|WARNING|Traceback|Exception|Unexpected response|Failed|"
                    r"Response from NWSC Gateway|with status|DAS returned|empty dataset|"
                    r"No response|Cannot create)")
TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z?) (.*)$")

logger = logging.getLogger("diagnose")


# ----------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------
def load_generator():
    spec = importlib.util.spec_from_file_location("random_profile_generator", GENERATOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalize(message: str) -> str:
    """Strip ids, timestamps and numbers so the same error from different profiles groups together."""
    message = UUID_RE.sub("<id>", message)
    message = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[.,]?\d*Z?", "<time>", message)
    message = re.sub(r"(IDSSe|RiskProcessor|DASWebServer|DAS Preload);<id>;\S*", "<corrId>", message)
    message = re.sub(r"\(line \d+\)", "", message)
    message = re.sub(r"\b\d+(\.\d+)?\b", "<n>", message)
    return re.sub(r"\s+", " ", message).strip()[:220]


def strip_log_prefix(message: str) -> str:
    """Drop a service's own timestamp / level prefix so the message reads cleanly."""
    message = re.sub(r"^\[\d{4}-\d\d-\d\d [\d:,]+\]\s*", "", message)
    message = re.sub(r"^\d{4}-\d\d-\d\d [\d:,]+\s+", "", message)
    return message


def parse_duration(text: str) -> int:
    match = re.fullmatch(r"(\d+)([smhd]?)", text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"bad duration: {text} (use e.g. 90s, 30m, 2h)")
    value, unit = int(match.group(1)), match.group(2) or "s"
    return value * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


def describe_profile(profile: dict) -> dict:
    """Characteristics used to look for patterns across failures."""
    try:
        feature = json.loads(profile.get("geometry") or "{}").get("features", [{}])[0]
        shape = feature.get("geometry", {}).get("type", "?")
        coords = feature.get("geometry", {}).get("coordinates")
        while isinstance(coords, list) and coords and isinstance(coords[0], list):
            coords = coords[0]
        lon, lat = (coords[0], coords[1]) if coords else (None, None)
    except (ValueError, TypeError, IndexError, AttributeError):
        shape, lon, lat = "?", None, None

    hazards = profile.get("hazards") or []
    elements = sorted({t.get("weatherElement", "?") for h in hazards
                       for level in h.get("impactLevels", []) for t in level.get("thresholdSet", [])})
    levels = max((len(h.get("impactLevels", [])) for h in hazards), default=0)
    active = profile.get("activeTime") or {}
    return {
        "region": guess_region(lon, lat),
        "shape": shape,
        "lon": lon,
        "lat": lat,
        "hazard_types": sorted({h.get("type", "?") for h in hazards}),
        "weather_elements": elements,
        "severity_levels": levels,
        "active_start": active.get("startTime"),
        "active_end": active.get("endTime"),
    }


def guess_region(lon, lat) -> str:
    if lon is None or lat is None:
        return "?"
    if 140 <= lon <= 150:
        return "GUAM"
    if -165 <= lon <= -150 and 15 <= lat <= 25:
        return "HAWAII"
    if lat >= 50 or lon <= -130 or lon >= 170:
        return "ALASKA"
    return "CONUS"


# ----------------------------------------------------------------------------------------------
# kubectl (QA only)
# ----------------------------------------------------------------------------------------------
class Kube:
    def __init__(self, kubeconfig: str, context: str, namespace: str, qa_server: str):
        self.base = ["kubectl", "--kubeconfig", kubeconfig, "--context", context, "-n", namespace]
        self.kubeconfig, self.context, self.qa_server = kubeconfig, context, qa_server

    def guard(self) -> None:
        if not os.path.isfile(self.kubeconfig):
            raise SystemExit(f"guard: kubeconfig {self.kubeconfig} not found")
        server = run(["kubectl", "config", "view", "--kubeconfig", self.kubeconfig, "--context",
                      self.context, "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"]).strip()
        if server != self.qa_server:
            raise SystemExit(f"guard: context {self.context} points at '{server}', expected "
                             f"{self.qa_server}. Refusing to read logs.")

    def logs(self, deployment: str, since_seconds: int) -> list[tuple[str, str]]:
        """Return [(timestamp, message)] for one deployment, oldest first."""
        out = run(self.base + ["logs", f"deploy/{deployment}", f"--since={since_seconds}s",
                               "--timestamps", "--all-containers"], check=False)
        lines = []
        for raw in out.splitlines():
            match = TS_RE.match(raw)
            lines.append((match.group(1), match.group(2)) if match else ("", raw))
        return lines


def run(cmd: list[str], check: bool = True) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    if check and result.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(cmd[:6])} ...: {result.stderr.strip()[:300]}")
    return result.stdout


# ----------------------------------------------------------------------------------------------
# collecting evidence
# ----------------------------------------------------------------------------------------------
def lines_for_profile(service: str, lines: list[tuple[str, str]], profile_id: str) -> list[tuple[str, str]]:
    """Log lines in one service that belong to one profile."""
    start_re = BLOCK_STARTS.get(service)
    if not start_re:
        return [(ts, msg) for ts, msg in lines if profile_id in msg]
    picked, in_block = [], False
    for ts, msg in lines:
        if start_re.search(msg):
            in_block = profile_id in msg
        if in_block or profile_id in msg:
            picked.append((ts, msg))
    return picked


def collect_evidence(kube: "Kube | None", profiles: dict, since_seconds: int) -> None:
    """Attach per-service log evidence to every profile that isn't ok."""
    todo = {pid: p for pid, p in profiles.items() if p["outcome"] != "ok"}
    if not todo or kube is None:
        return
    for service in SERVICES:
        lines = kube.logs(service, since_seconds)
        logger.info("read %d log lines from %s", len(lines), service)
        for pid, profile in todo.items():
            mine = lines_for_profile(service, lines, pid)
            key = [(ts, strip_log_prefix(msg)) for ts, msg in mine if KEY_RE.search(msg)]
            if mine:
                profile["evidence"][SHORT[service]] = {"lines": len(mine), "key_lines": dedupe(key)}


def dedupe(lines: list[tuple[str, str]], limit: int = 12) -> list[dict]:
    """Collapse repeated messages: keep the first time seen and a count."""
    seen: dict[str, dict] = {}
    for ts, msg in lines:
        norm = normalize(msg)
        if norm in seen:
            seen[norm]["count"] += 1
        else:
            seen[norm] = {"first": ts, "count": 1, "message": msg[:400]}
    return list(seen.values())[:limit]


def likely_cause(profile: dict) -> str:
    """Earliest error-looking line across all services, else a description of the outcome."""
    if profile["outcome"] == "submit":
        return f"DSD rejected the profile: HTTP {profile['submit_status']} {profile['submit_body'][:200]}"
    errors = []
    for service, ev in profile["evidence"].items():
        for line in ev["key_lines"]:
            if ERROR_RE.search(line["message"]):
                errors.append((line["first"] or "~", service, line["message"]))
    if errors:
        ts, service, message = sorted(errors)[0]
        return f"[{service}] {message}"
    if not profile["evidence"]:
        return "no log lines found for this profile (logs may predate --since, or pods were restarted)"
    return {
        "no_portfolio": "no portfolio was created and no error was logged",
        "failed": "portfolio FAILED but no error line mentions this profile",
        "stuck": f"still {profile.get('status')} when the wait ran out; no error logged",
    }.get(profile["outcome"], profile["outcome"])


# ----------------------------------------------------------------------------------------------
# report
# ----------------------------------------------------------------------------------------------
def pattern_table(profiles: dict, field: str) -> list[tuple[str, int, int]]:
    """For one characteristic: (value, failed, total), sorted by failure rate."""
    total, failed = Counter(), Counter()
    for p in profiles.values():
        values = p["info"][field]
        for value in (values if isinstance(values, list) else [values]):
            total[str(value)] += 1
            if p["outcome"] != "ok":
                failed[str(value)] += 1
    return sorted(((v, failed[v], total[v]) for v in total),
                  key=lambda row: (-row[1] / row[2], -row[2]))


def print_report(profiles: dict, out) -> None:
    def w(text=""):
        print(text, file=out)

    outcomes = Counter(p["outcome"] for p in profiles.values())
    w(f"Profiles: {len(profiles)}   " + "   ".join(f"{k}: {v}" for k, v in sorted(outcomes.items())))
    bad = {pid: p for pid, p in profiles.items() if p["outcome"] != "ok"}
    if not bad:
        w("No failures.")
        return

    w("")
    w("== Failures grouped by likely cause")
    groups = defaultdict(list)
    for p in bad.values():
        groups[(p["outcome"], normalize(p["cause"]))].append(p)
    for (outcome, _), members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        w(f"  {len(members):>3} x {outcome:<12} {members[0]['cause'][:300]}")
        w(f"        e.g. {', '.join(m['name'] for m in members[:5])}{' ...' if len(members) > 5 else ''}")

    w("")
    w("== Do failures cluster on a characteristic? (failed / total)")
    for field, label in (("region", "region"), ("shape", "shape"), ("severity_levels", "severity levels"),
                         ("hazard_types", "hazard type"), ("weather_elements", "weather element")):
        rows = pattern_table(profiles, field)
        w(f"  {label}: " + ", ".join(f"{v} {f}/{t}" for v, f, t in rows))

    w("")
    w("== Each failed profile")
    for pid, p in sorted(bad.items(), key=lambda kv: kv[1]["name"]):
        i = p["info"]
        w(f"-- {p['name']}  ({pid or 'no id'})")
        w(f"   outcome: {p['outcome']}   portfolio status: {p.get('status') or '-'}   "
          f"status history: {' -> '.join(p['status_history']) or '-'}")
        w(f"   region {i['region']} | {i['shape']} at {i['lat']}, {i['lon']} | "
          f"{i['severity_levels']} severity level(s) | hazards {', '.join(i['hazard_types'])} | "
          f"elements {', '.join(i['weather_elements'])} | active {i['active_start']} -> {i['active_end']}")
        w(f"   likely cause: {p['cause']}")
        for service, ev in p["evidence"].items():
            w(f"   [{service}] {ev['lines']} line(s) for this profile; key lines:")
            for line in ev["key_lines"]:
                count = f" (x{line['count']})" if line["count"] > 1 else ""
                w(f"      {line['first'][:19]}{count} {line['message'][:260]}")
        w("")


# ----------------------------------------------------------------------------------------------
# main flow
# ----------------------------------------------------------------------------------------------
def new_record(name: str, payload: dict) -> dict:
    return {"name": name, "payload": payload, "info": describe_profile(payload), "outcome": None,
            "status": None, "status_history": [], "submit_status": None, "submit_body": "",
            "evidence": {}, "cause": ""}


def submit_profiles(args, verify: bool) -> tuple[dict, list[dict]]:
    gen = load_generator()
    vulns = gen.ProfileGenerator(conus_bounds=args.conus_bounds).generate_vulnerabilities(
        args.office, count=args.count, region=args.region, max_severity_levels=args.max_severity_levels,
        scheduled_count=args.scheduled_count)
    logger.info("submitting %d profiles to %s", len(vulns), args.base_url)
    accepted, rejected = {}, []
    for vuln in vulns:
        new_id, response = gen.submit_vulnerabilities([vuln], args.base_url, verify=verify)[0]
        record = new_record(vuln.get("name", "?"), vuln)
        record["submit_status"] = response.status_code
        if new_id:
            accepted[new_id] = record
        else:
            record["outcome"] = "submit"
            record["submit_body"] = (response.text or response.reason or "")[:1000]
            rejected.append(record)
    return accepted, rejected


def existing_profiles(args, verify: bool) -> dict:
    url = f"{args.base_url}/vulnerabilities"
    vulns = requests.get(url, params={"officeId": args.office}, verify=verify, timeout=30).json()
    vulns = [v for v in vulns if args.name_filter in v.get("name", "")]
    logger.info("found %d existing profiles matching '%s' for office %s", len(vulns), args.name_filter,
                args.office)
    return {v["id"]: new_record(v.get("name", "?"), v) for v in vulns}


def watch_portfolios(args, profiles: dict, verify: bool, done: set[str], wait_seconds: float) -> None:
    url = f"{args.base_url}/eventportfolios"
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            ports = {p.get("uuid"): p for p in
                     requests.get(url, params={"office": args.office}, verify=verify, timeout=30).json()}
        except (requests.RequestException, ValueError) as exc:
            logger.warning("could not read portfolios: %s", exc)
            ports = {}
        for pid, record in profiles.items():
            if pid in ports:
                status = ports[pid].get("status") or "UNKNOWN"
                record["status"] = status
                if not record["status_history"] or record["status_history"][-1] != status:
                    record["status_history"].append(status)
        finished = sum(1 for r in profiles.values() if r["status"] in done)
        if finished == len(profiles) or time.monotonic() >= deadline:
            logger.info("portfolios done: %d/%d", finished, len(profiles))
            return
        logger.info("portfolios done: %d/%d, waiting...", finished, len(profiles))
        time.sleep(args.interval)


def classify(record: dict, done: set[str]) -> str:
    if record["outcome"] == "submit":
        return "submit"
    if record["status"] is None:
        return "no_portfolio"
    if record["status"] == "FAILED":
        return "failed"
    if record["status"] not in done:
        return "stuck"
    return "ok"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr)])
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--office", required=True, help="NWS office, e.g. BOU")
    parser.add_argument("--base_url", default="https://wids-idsse-2/idss/dsd/api")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification (QA)")
    parser.add_argument("--submit", action="store_true", help="generate and submit new profiles first")
    parser.add_argument("--count", type=int, default=None, help="profiles to submit (with --submit)")
    parser.add_argument("--region", default=None, help="NBM region for submitted profiles")
    parser.add_argument("--max_severity_levels", type=int, default=1)
    parser.add_argument("--conus_bounds", default="outline", choices=("outline", "grid"))
    parser.add_argument("--scheduled_count", type=int, default=1,
                        help="submitted profiles that start after the end of the forecast "
                             "(SCHEDULED); default 1")
    parser.add_argument("--name_filter", default="Regression Test",
                        help="which existing profiles to diagnose (default: generated test profiles)")
    parser.add_argument("--done_statuses", default="COMPLETE,SCHEDULED,FAILED",
                        help="portfolio statuses that end the wait (default: COMPLETE,SCHEDULED,FAILED)")
    parser.add_argument("--ok_statuses", default="COMPLETE,SCHEDULED",
                        help="portfolio statuses that count as success (default: COMPLETE,SCHEDULED)")
    parser.add_argument("--wait", type=parse_duration, default=None,
                        help="how long to wait for portfolios (default: 15m with --submit, 0 otherwise)")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds between portfolio polls")
    parser.add_argument("--since", type=parse_duration, default=parse_duration("2h"),
                        help="how far back to read logs without --submit (default: 2h)")
    parser.add_argument("--no_logs", action="store_true", help="don't read any service logs")
    parser.add_argument("--kubeconfig", default=os.path.expanduser("~/.kube/wids-idsse-2.kubeconfig"))
    parser.add_argument("--context", default="microk8s")
    parser.add_argument("--qa_server", default="https://137.75.165.20:16443")
    parser.add_argument("--namespace", default="idsse")
    parser.add_argument("--out_dir", default=None,
                        help="write report.txt, report.json and failed_payloads.json here "
                             "(default: diagnose-<UTC time>)")
    args = parser.parse_args()

    verify = not args.insecure
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    done = {s.strip().upper() for s in args.done_statuses.split(",") if s.strip()}
    ok = {s.strip().upper() for s in args.ok_statuses.split(",") if s.strip()}

    kube = None
    if not args.no_logs:
        kube = Kube(args.kubeconfig, args.context, args.namespace, args.qa_server)
        kube.guard()

    started = time.monotonic()
    if args.submit:
        profiles, rejected = submit_profiles(args, verify)
        wait = args.wait if args.wait is not None else parse_duration("15m")
    else:
        profiles, rejected = existing_profiles(args, verify), []
        wait = args.wait or 0

    if profiles:
        watch_portfolios(args, profiles, verify, done, wait)
    for record in profiles.values():
        outcome = classify(record, done)
        record["outcome"] = "ok" if outcome == "ok" and record["status"] in ok else (
            "failed" if outcome == "ok" else outcome)

    everyone = {**profiles, **{f"rejected-{i}": r for i, r in enumerate(rejected)}}
    since = int(time.monotonic() - started) + 120 if args.submit else args.since
    collect_evidence(kube, profiles, since)
    for record in everyone.values():
        if record["outcome"] != "ok":
            record["cause"] = likely_cause(record)

    out_dir = args.out_dir or f"diagnose-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "report.txt"), "w", encoding="utf-8") as file:
        print_report(everyone, file)
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as file:
        json.dump({pid: {k: v for k, v in r.items() if k != "payload"} for pid, r in everyone.items()},
                  file, indent=2, default=str)
    failed_payloads = [r["payload"] for r in everyone.values() if r["outcome"] != "ok"]
    with open(os.path.join(out_dir, "failed_payloads.json"), "w", encoding="utf-8") as file:
        json.dump(failed_payloads, file, indent=2)

    print_report(everyone, sys.stdout)
    print(f"\nReport written to {out_dir}/ (report.txt, report.json, failed_payloads.json)")
    return 0 if not failed_payloads else 2


if __name__ == "__main__":
    sys.exit(main())
