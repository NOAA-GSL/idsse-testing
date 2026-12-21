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
the likely cause, and groups profiles by cause. For each cause it lists the traits its profiles
share that are clearly more common than in the whole run. It also shows whether failures cluster on
a region, shape, weather element, hazard type, number of severity levels, start time relative to
the end of the newest NBM forecast, threshold operator, units, minimum duration, or how hard the
threshold is to meet (a GREATER THAN in the top 10% of the element's range is "hard", etc.).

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
from datetime import datetime, timedelta, timezone

import requests
import urllib3

GENERATOR_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "python", "idsse", "testing", "utils", "random_profile_generator.py",
)

# backend services to read logs from (Deployment names in the idsse namespace)
SERVICES = [  # in the order a profile's request travels, so the report's evidence reads top to bottom
    "dsd-deployment",
    "nwsc-proxy-deployment",
    "nwsc-gateway-webserver-deployment",
    "input-risk-processor-deployment",
    "data-access-webservice-deployment",
    "data-access-service-deployment",
    "risk-processor-deployment",
    "ep-manager-deployment",
    "ep-webservice-deployment",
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
    # DAS webservice: only "Server received request: {corrId ...}" carries the profile id. The
    # Flask "ERROR in app: Exception on /tasks [POST]" line and its traceback that follow do not.
    # (With several gunicorn workers, lines from concurrent requests can interleave, so an error is
    # attributed to the most recent request logged before it.)
    "data-access-webservice-deployment": re.compile(r"Server received request"),
}
# where a block ends (inclusive). A DAS webservice request ends at its own access-log line, e.g.
# '10.1.171.83 [...] "POST /tasks HTTP/1.1" 500 34 ...'; without this, a block would run on through
# unrelated /issues traffic until the next /tasks request.
BLOCK_ENDS = {
    "data-access-webservice-deployment": re.compile(r'"(POST|GET|PUT|DELETE) /\S* HTTP/1\.[01]" \d{3} '),
}
# lines that continue a multi-line message (a traceback) rather than start a new log record
CONTINUATION_RE = re.compile(r"^(\s|Traceback \(most recent call last\)|During handling|The above "
                             r"exception|[A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt|Warning)\b)")
TRACEBACK_START = "Traceback (most recent call last)"
EXCEPTION_LINE_RE = re.compile(r"^([A-Za-z_][\w.]*(Error|Exception|Exit|Interrupt|Warning))(:.*)?$")
FILE_LINE_RE = re.compile(r'^\s*File "([^"]+)", line (\d+), in (\S+)')
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ERROR_RE = re.compile(r"\b(ERROR|CRITICAL|Traceback|Exception|Unexpected response|Failed to|"
                      r"\(4\d\d\)|\(5\d\d\)|\b5\d\d Server Error)")
KEY_RE = re.compile(r"(ERROR|WARNING|Traceback|Exception|Unexpected response|Failed|"
                    r"Response from NWSC Gateway|with status|DAS returned|empty dataset|"
                    r"No response|Cannot create| → |\" 5\d\d \d)")
# startup / environment noise that matches KEY_RE but never explains a failure
NOISE_RE = re.compile(r"(warnings\.warn\(|RuntimeWarning: As the c extension|google_crc32c|"
                      r"This is a development server|Use a production WSGI server)")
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
    thresholds = [t for h in hazards for level in h.get("impactLevels", [])
                  for t in level.get("thresholdSet", [])]
    elements = sorted({t.get("weatherElement", "?") for t in thresholds})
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
        "start_vs_forecast": "?",  # filled in by annotate_start() once the forecast end is known
        "operators": sorted({t.get("operator", "?") for t in thresholds}),
        "units": sorted({t.get("units", "?") for t in thresholds}),
        "min_duration": sorted({duration_bucket(t.get("minDurationHours")) for t in thresholds}),
        "threshold_difficulty": sorted({threshold_difficulty(t) for t in thresholds}),
    }


def duration_bucket(hours) -> str:
    if hours is None:
        return "none"
    hours = float(hours)
    if hours <= 0:
        return "0 h"
    if hours <= 6:
        return "1-6 h"
    if hours <= 24:
        return "7-24 h"
    return ">24 h"


_FIELD_SPECS: dict | None = None


def field_specs() -> dict:
    """The generator's FIELD_SPECS (min/max magnitude per weather element and unit), loaded once."""
    global _FIELD_SPECS  # pylint: disable=global-statement
    if _FIELD_SPECS is None:
        try:
            _FIELD_SPECS = load_generator().ProfileGenerator.FIELD_SPECS
        except Exception:  # pylint: disable=broad-except
            _FIELD_SPECS = {}
    return _FIELD_SPECS


def threshold_difficulty(threshold: dict) -> str:
    """Where a threshold sits in its element's range: hard to meet, easy to meet, or in between.

    GREATER THAN a value in the top 10% of the element's range (or LESS THAN one in the bottom 10%)
    is rarely met ("hard"); the opposite is nearly always met ("easy").
    """
    spec = field_specs().get(threshold.get("weatherElement"), {}).get("units", {})
    bounds = spec.get(threshold.get("units"))
    magnitude, operator = threshold.get("magnitude"), (threshold.get("operator") or "").upper()
    if not bounds or magnitude is None or bounds[1] == bounds[0]:
        return "unknown range"
    position = (float(magnitude) - bounds[0]) / (bounds[1] - bounds[0])
    greater = operator.startswith("GREATER")
    if (greater and position >= 0.9) or (not greater and position <= 0.1):
        return "hard to meet"
    if (greater and position <= 0.1) or (not greater and position >= 0.9):
        return "easy to meet"
    return "mid-range"


FORECAST_HOURS_AFTER_ISSUE = 264  # NBM forecasts reach ~11 days past their issue time
FORECAST_FALLBACK_HOURS = 258     # measured in QA when no portfolio reports an issue time


def annotate_start(profiles: dict, latest_issue: str | None) -> str:
    """Bucket each profile's start time against the end of the newest NBM forecast."""
    now = datetime.now(timezone.utc)
    if latest_issue:
        forecast_end = parse_time(latest_issue) + timedelta(hours=FORECAST_HOURS_AFTER_ISSUE)
        basis = f"newest issue {latest_issue} + {FORECAST_HOURS_AFTER_ISSUE} h"
    else:
        forecast_end = now + timedelta(hours=FORECAST_FALLBACK_HOURS)
        basis = f"no issue time seen; assumed now + {FORECAST_FALLBACK_HOURS} h"
    for record in profiles.values():
        start = record["info"].get("active_start")
        if not start:
            continue
        start_dt = parse_time(start)
        hours = (start_dt - now).total_seconds() / 3600
        if start_dt > forecast_end:
            bucket = "after forecast end"
        elif hours < 0:
            bucket = "already started"
        elif hours <= 24:
            bucket = "0-24 h"
        elif hours <= 72:
            bucket = "1-3 d"
        elif hours <= 192:
            bucket = "3-8 d"
        else:
            bucket = "8 d - forecast end"
        record["info"]["start_vs_forecast"] = bucket
    return f"forecast end {forecast_end.strftime('%Y-%m-%dT%H:%MZ')} ({basis})"


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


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
    """Log lines in one service that belong to one profile.

    A line belongs to the profile if it contains the profile id, if it's in that profile's block
    (services in BLOCK_STARTS), or if it continues a line that belongs (traceback lines).
    """
    start_re, end_re = BLOCK_STARTS.get(service), BLOCK_ENDS.get(service)
    picked, in_block, previous_picked = [], False, False
    for ts, msg in lines:
        if start_re and start_re.search(msg):
            in_block = profile_id in msg
        belongs = profile_id in msg or in_block or (previous_picked and CONTINUATION_RE.match(msg))
        if belongs:
            picked.append((ts, msg))
        if in_block and end_re and end_re.search(msg):
            in_block = False  # this request is finished
        previous_picked = bool(belongs)
    return picked


def first_traceback(lines: list[tuple[str, str]], max_lines: int = 80) -> str:
    """The first full Python traceback in `lines` (with the ERROR line before it), or ""."""
    for i, (_, msg) in enumerate(lines):
        if TRACEBACK_START not in msg:
            continue
        start = i - 1 if i > 0 and ERROR_RE.search(lines[i - 1][1]) else i
        block = [strip_log_prefix(lines[k][1]) if k == start else lines[k][1] for k in range(start, i + 1)]
        for _, text in lines[i + 1:]:
            if not CONTINUATION_RE.match(text):
                break
            block.append(text)
            if EXCEPTION_LINE_RE.match(text.strip()):
                break
        if len(block) > max_lines:
            block = block[:max_lines // 2] + [f"    ... {len(block) - max_lines} lines omitted ..."] + \
                block[-max_lines // 2:]
        return "\n".join(block)
    return ""


def summarize_tracebacks(lines: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Collapse each Python traceback into one line naming the exception and where it was raised.

    "ERROR in app: Exception on /tasks [POST]" + 40 traceback lines + "KeyError: 'Celsuis'" becomes
    "ERROR in app: Exception on /tasks [POST] → KeyError: 'Celsuis' (at das_constants.py:592 in lookup)".
    """
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(lines):
        ts, msg = lines[i]
        if TRACEBACK_START not in msg:
            out.append((ts, msg))
            i += 1
            continue
        last_file, exception = None, None
        j = i + 1
        while j < len(lines):
            text = lines[j][1].strip()
            if match := FILE_LINE_RE.match(lines[j][1]):
                last_file = f"{os.path.basename(match.group(1))}:{match.group(2)} in {match.group(3)}"
            elif EXCEPTION_LINE_RE.match(text):
                exception = text
                j += 1
                break
            elif not CONTINUATION_RE.match(lines[j][1]):
                break  # traceback ended without an exception line
            j += 1
        summary = f"{exception or 'exception (no message)'}" + (f" (at {last_file})" if last_file else "")
        # fold into the ERROR line that announced it, if it came right before
        if out and ERROR_RE.search(out[-1][1]) and TRACEBACK_START not in out[-1][1] and "→" not in out[-1][1]:
            prev_ts, prev_msg = out.pop()
            out.append((prev_ts, f"{strip_log_prefix(prev_msg)} → {summary}"))
        else:
            out.append((ts, f"Traceback → {summary}"))
        i = j
    return out


def collect_evidence(kube: "Kube | None", profiles: dict, since_seconds: int) -> None:
    """Attach per-service log evidence to every profile that isn't ok."""
    todo = {pid: p for pid, p in profiles.items() if p["outcome"] != "ok"}
    if not todo or kube is None:
        return
    for service in SERVICES:
        lines = kube.logs(service, since_seconds)
        logger.info("read %d log lines from %s", len(lines), service)
        for pid, profile in todo.items():
            raw = lines_for_profile(service, lines, pid)
            mine = summarize_tracebacks(raw)
            key = [(ts, strip_log_prefix(msg)) for ts, msg in mine
                   if KEY_RE.search(msg) and not NOISE_RE.search(msg)]
            if raw:
                profile["evidence"][SHORT[service]] = {
                    "lines": len(raw), "key_lines": dedupe(key), "traceback": first_traceback(raw)}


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
    }.get(profile["outcome"], f"reached {str(profile.get('status'))} (not one of --ok_statuses); "
                              "no error logged")


# ----------------------------------------------------------------------------------------------
# report
# ----------------------------------------------------------------------------------------------
# characteristics used in the cluster table and the per-cause shared traits
CHARACTERISTICS = [
    ("region", "region"),
    ("shape", "shape"),
    ("severity_levels", "severity levels"),
    ("hazard_types", "hazard type"),
    ("weather_elements", "weather element"),
    ("start_vs_forecast", "start vs forecast"),
    ("operators", "operator"),
    ("units", "units"),
    ("min_duration", "min duration"),
    ("threshold_difficulty", "threshold"),
]


def values_of(record: dict, field: str) -> list[str]:
    value = record["info"].get(field)
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def shared_traits(members: list[dict], everyone: list[dict], limit: int = 4) -> list[str]:
    """Traits common to a cause group that are clearly more common than across all profiles.

    A trait is listed when at least 2 profiles and 60% of the group have it, and that share is at
    least 20 percentage points above its share across every profile in the run. Traits are sorted by
    how far above the run's share they are, and only the strongest `limit` are kept.
    """
    candidates = []
    for field, label in CHARACTERISTICS:
        in_group = Counter(v for m in members for v in set(values_of(m, field)))
        overall = Counter(v for p in everyone for v in set(values_of(p, field)))
        for value, count in in_group.items():
            share, base = count / len(members), overall[value] / len(everyone)
            if value not in ("?", "None") and count >= 2 and share >= 0.6 and share - base >= 0.2:
                candidates.append((share - base, f"{label} {value} {count}/{len(members)} "
                                                 f"({base:.0%} of all profiles)"))
    return [text for _, text in sorted(candidates, key=lambda c: -c[0])[:limit]]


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


def print_report(profiles: dict, out, forecast_note: str = "") -> None:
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
    everyone = list(profiles.values())
    for (outcome, _), members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        w(f"  {len(members):>3} x {outcome:<12} {members[0]['cause'][:300]}")
        w(f"        e.g. {', '.join(m['name'] for m in members[:5])}{' ...' if len(members) > 5 else ''}")
        if len(members) >= 2:
            traits = shared_traits(members, everyone)
            w(f"        shared: {'; '.join(traits)}" if traits else
              "        shared: no trait stands out (same mix as the whole run)")

    w("")
    w(f"== Do failures cluster on a characteristic? (failed / total; overall "
      f"{len(bad)}/{len(profiles)} = {len(bad) / len(profiles):.0%}; values with no failures omitted)")
    if forecast_note:
        w(f"   start vs forecast uses {forecast_note}")
    for field, label in CHARACTERISTICS:
        rows = [row for row in pattern_table(profiles, field) if row[1] > 0]
        if rows:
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
        w(f"   start vs forecast: {i['start_vs_forecast']} | operators {', '.join(i['operators'])} | "
          f"units {', '.join(i['units'])} | min duration {', '.join(i['min_duration'])} | "
          f"threshold {', '.join(i['threshold_difficulty'])}")
        w(f"   likely cause: {p['cause']}")
        for service, ev in p["evidence"].items():
            w(f"   [{service}] {ev['lines']} line(s) for this profile; key lines:")
            for line in ev["key_lines"]:
                count = f" (x{line['count']})" if line["count"] > 1 else ""
                w(f"      {line['first'][:19]}{count} {line['message'][:260]}")
        w("")


def md(text, limit: int = 300) -> str:
    """Make text safe inside a Markdown table cell."""
    text = re.sub(r"\s+", " ", str(text)).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text.replace("|", "\\|").replace("`", "'")


def write_markdown_report(profiles: dict, out, forecast_note: str, meta: dict,
                          include_header: bool = True) -> None:
    """The same report as print_report, formatted as Markdown (report.md).

    include_header=False leaves out the title and run details, for embedding in another report.
    """
    def w(text=""):
        print(text, file=out)

    outcomes = Counter(p["outcome"] for p in profiles.values())
    bad = {pid: p for pid, p in profiles.items() if p["outcome"] != "ok"}
    everyone = list(profiles.values())

    if include_header:
        w("# Profile failure report")
        w()
        w(f"- **Generated:** {meta['generated']}")
        w(f"- **Mode:** {meta['mode']}")
        w(f"- **Office:** {meta['office']}  ")
        w(f"- **DSD API:** `{meta['base_url']}`")
        w(f"- **Logs:** {meta['logs']}")
        if forecast_note:
            w(f"- **Forecast:** {forecast_note}")
        w()

    w("## Summary")
    w()
    w("| Outcome | Profiles | Meaning |")
    w("|---|---:|---|")
    meanings = {
        "ok": "reached a success status",
        "submit": "DSD rejected the POST",
        "no_portfolio": "accepted, but no event portfolio appeared",
        "failed": "portfolio reached FAILED",
        "stuck": "still CREATED / PROCESSING when the wait ran out",
    }
    known = ("ok", "submit", "no_portfolio", "failed", "stuck")
    for outcome in list(known) + sorted(set(outcomes) - set(known)):
        if outcomes.get(outcome):
            meaning = meanings.get(outcome, f"reached {outcome.upper()}, which isn't in --ok_statuses")
            w(f"| `{outcome}` | {outcomes[outcome]} | {meaning} |")
    w(f"| **total** | **{len(profiles)}** | |")
    w()
    if not bad:
        w("No failures.")
        return

    w("## Failures grouped by likely cause")
    w()
    groups = defaultdict(list)
    for p in bad.values():
        groups[(p["outcome"], normalize(p["cause"]))].append(p)
    w("| # | Outcome | Likely cause | Shared traits | Examples |")
    w("|---:|---|---|---|---|")
    for (outcome, _), members in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        traits = shared_traits(members, everyone) if len(members) >= 2 else []
        traits_txt = "<br>".join(md(t, 120) for t in traits) if traits else (
            "none stand out" if len(members) >= 2 else "–")
        examples = ", ".join(md(m["name"], 60) for m in members[:5]) + (" …" if len(members) > 5 else "")
        w(f"| {len(members)} | `{outcome}` | {md(members[0]['cause'])} | {traits_txt} | {examples} |")
    w()
    w("Shared traits: held by at least 2 and 60% of the group's profiles, and at least 20 points more "
      "common than across the whole run; strongest first.")
    w()

    w("## Do failures cluster on a characteristic?")
    w()
    w(f"Overall failure rate: **{len(bad)}/{len(profiles)} ({len(bad) / len(profiles):.0%})**. "
      "Only values with at least one failure are listed; rows above the overall rate are in bold.")
    w()
    overall_rate = len(bad) / len(profiles)
    for field, label in CHARACTERISTICS:
        rows = [row for row in pattern_table(profiles, field) if row[1] > 0]
        if not rows:
            continue
        w(f"### {label.capitalize()}")
        w()
        w("| Value | Failed | Total | Rate |")
        w("|---|---:|---:|---:|")
        for value, failed, total in rows:
            rate = failed / total
            cells = [md(value, 80), str(failed), str(total), f"{rate:.0%}"]
            if rate > overall_rate and failed >= 2:
                cells = [f"**{c}**" for c in cells]
            w("| " + " | ".join(cells) + " |")
        w()

    w("## Failed profiles")
    w()
    for pid, p in sorted(bad.items(), key=lambda kv: kv[1]["name"]):
        i = p["info"]
        w(f"### {md(p['name'], 120)}")
        w()
        w("| | |")
        w("|---|---|")
        rows = [
            ("Profile id", f"`{pid}`" if not pid.startswith("rejected-") else "– (rejected before an id was assigned)"),
            ("Outcome", f"`{p['outcome']}`"),
            ("Portfolio status", f"{p.get('status') or '–'} (history: {' → '.join(p['status_history']) or '–'})"),
            ("Likely cause", md(p["cause"], 500)),
            ("Region / shape", f"{i['region']} / {i['shape']} at {i['lat']}, {i['lon']}"),
            ("Hazards", md(", ".join(i["hazard_types"]))),
            ("Weather elements", md(", ".join(i["weather_elements"]))),
            ("Severity levels", str(i["severity_levels"])),
            ("Active window", f"{i['active_start']} → {i['active_end']}"),
            ("Start vs forecast", i["start_vs_forecast"]),
            ("Thresholds", md(f"operators {', '.join(i['operators'])}; units {', '.join(i['units'])}; "
                              f"min duration {', '.join(i['min_duration'])}; "
                              f"{', '.join(i['threshold_difficulty'])}", 400)),
        ]
        if p["outcome"] == "submit":
            rows.insert(2, ("DSD response", md(f"HTTP {p['submit_status']} {p['submit_body']}", 500)))
        for key, value in rows:
            w(f"| **{key}** | {value} |")
        w()
        if p["evidence"]:
            w("<details><summary>Log evidence</summary>")
            w()
            for service, ev in p["evidence"].items():
                w(f"**{service}**: {ev['lines']} line(s) for this profile")
                w()
                if ev["key_lines"]:
                    w("```text")
                    for line in ev["key_lines"]:
                        count = f" (x{line['count']})" if line["count"] > 1 else ""
                        w(f"{line['first'][:19]}{count} {line['message'][:400]}")
                    w("```")
                    w()
                if ev.get("traceback"):
                    w(f"First traceback in **{service}** for this profile:")
                    w()
                    w("```python")
                    w(ev["traceback"].replace("```", "'''"))
                    w("```")
                    w()
            w("</details>")
            w()
        else:
            w("_No log lines found for this profile._")
            w()


# ----------------------------------------------------------------------------------------------
# main flow
# ----------------------------------------------------------------------------------------------
def new_record(name: str, payload: dict) -> dict:
    return {"name": name, "payload": payload, "info": describe_profile(payload), "outcome": None,
            "status": None, "status_history": [], "latest_issue": None, "submit_status": None,
            "submit_body": "", "evidence": {}, "cause": ""}


def submit_profiles(args, verify: bool, progress=None) -> tuple[dict, list[dict]]:
    """Generate and submit profiles. `progress(message)`, if given, is called after each submit."""
    gen = load_generator()
    vulns = gen.ProfileGenerator(conus_bounds=args.conus_bounds).generate_vulnerabilities(
        args.office, count=args.count, region=args.region, max_severity_levels=args.max_severity_levels,
        scheduled_count=args.scheduled_count)
    logger.info("submitting %d profiles to %s", len(vulns), args.base_url)
    accepted, rejected = {}, []
    for number, vuln in enumerate(vulns, 1):
        new_id, response = gen.submit_vulnerabilities([vuln], args.base_url, verify=verify)[0]
        record = new_record(vuln.get("name", "?"), vuln)
        record["submit_status"] = response.status_code
        if new_id:
            accepted[new_id] = record
        else:
            record["outcome"] = "submit"
            record["submit_body"] = (response.text or response.reason or "")[:1000]
            rejected.append(record)
        if progress:
            progress(f"submitted {number}/{len(vulns)} ({len(accepted)} accepted, {len(rejected)} rejected)")
    return accepted, rejected


def load_hunt(path: str) -> tuple[dict, list[dict], dict]:
    """Load a hunt_profiles.json written by hunt_failures.py: (accepted, rejected, hunt data)."""
    with open(path, encoding="utf-8") as file:
        hunt = json.load(file)
    accepted, rejected = {}, []
    for item in hunt["profiles"]:
        record = new_record(item["name"], item["payload"])
        for key in ("outcome", "status", "status_history", "latest_issue", "submit_status",
                    "submit_body", "batch"):
            if key in item:
                record[key] = item[key]
        if item.get("id"):
            accepted[item["id"]] = record
        else:
            rejected.append(record)
    logger.info("loaded %d profiles (%d rejected) from %s", len(accepted) + len(rejected),
                len(rejected), path)
    return accepted, rejected, hunt


def write_hunt_header(hunt: dict, everyone: dict, out, forecast_note: str = "", logs_note: str = "") -> None:
    """Title, run details and per-batch table for a report built from a hunt."""
    def w(text=""):
        print(text, file=out)

    meta, batches = hunt["meta"], hunt.get("batches", [])
    counted = set(meta.get("count_as", []))
    found = sum(1 for r in everyone.values() if r["outcome"] in counted)
    w("# Failure hunt")
    w()
    w(f"- **Started:** {meta['started']}")
    w(f"- **Ended:** {meta.get('ended', '–')}")
    w(f"- **Result:** {meta.get('status', '–')}")
    w(f"- **Goal:** {meta['goal']} failures (counting `{'`, `'.join(sorted(counted))}`); found **{found}** "
      f"in {len(batches)} batch(es) of up to {meta['batch']} profiles")
    w(f"- **Profiles:** {meta.get('mode', '–')}; office {meta.get('office', '–')}; "
      f"DSD API `{meta.get('base_url', '–')}`")
    w(f"- **Report generated:** {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    if logs_note:
        w(f"- **Logs:** {logs_note}")
    if forecast_note:
        w(f"- **Forecast:** {forecast_note}")
    w()
    if batches:
        w("## Batches")
        w()
        extra = ("batch", "submitted", "seconds", "deleted_ok")
        outcomes = sorted({k for b in batches for k in b if k not in extra})
        show_deleted = any("deleted_ok" in b for b in batches)
        w("| Batch | Submitted | " + " | ".join(f"`{o}`" for o in outcomes) +
          (" | Deleted" if show_deleted else "") + " | Time |")
        w("|---:|---:|" + "---:|" * len(outcomes) + ("---:|" if show_deleted else "") + "---:|")
        for b in batches:
            cells = [str(b.get(o, 0)) for o in outcomes] + ([str(b.get("deleted_ok", 0))] if show_deleted else [])
            w(f"| {b['batch']} | {b['submitted']} | " + " | ".join(cells) +
              f" | {b['seconds'] // 60}m{b['seconds'] % 60:02d}s |")
        w()


def existing_profiles(args, verify: bool) -> dict:
    url = f"{args.base_url}/vulnerabilities"
    vulns = requests.get(url, params={"officeId": args.office}, verify=verify, timeout=30).json()
    vulns = [v for v in vulns if args.name_filter in v.get("name", "")]
    logger.info("found %d existing profiles matching '%s' for office %s", len(vulns), args.name_filter,
                args.office)
    return {v["id"]: new_record(v.get("name", "?"), v) for v in vulns}


def watch_portfolios(args, profiles: dict, verify: bool, done: set[str], wait_seconds: float,
                     progress=None) -> None:
    """Poll portfolios until every profile reaches a `done` status or `wait_seconds` passes.

    `progress(message)`, if given, is called after every poll with a status summary.
    """
    url = f"{args.base_url}/eventportfolios"
    started = time.monotonic()
    deadline = started + wait_seconds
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
                record["latest_issue"] = ports[pid].get("latestIssueDt") or record.get("latest_issue")
                if not record["status_history"] or record["status_history"][-1] != status:
                    record["status_history"].append(status)
        finished = sum(1 for r in profiles.values() if r["status"] in done)
        if progress:
            statuses = Counter(r["status"] or "no portfolio yet" for r in profiles.values())
            elapsed, left = time.monotonic() - started, max(0, deadline - time.monotonic())
            progress(f"waiting for portfolios: {finished}/{len(profiles)} done "
                     f"({', '.join(f'{k} {v}' for k, v in sorted(statuses.items()))}); "
                     f"{int(elapsed) // 60}m{int(elapsed) % 60:02d}s elapsed, up to "
                     f"{int(left) // 60}m{int(left) % 60:02d}s left")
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
                        help="write report.md, report.json and failed_payloads.json here "
                             "(default: diagnose-<UTC time>)")
    parser.add_argument("--from_hunt", default=None,
                        help="explain the profiles in a hunt_profiles.json written by hunt_failures.py "
                             "(their outcomes are kept; logs are read back to the start of the hunt)")
    args = parser.parse_args()
    args.since_given = any(a == "--since" or a.startswith("--since=") for a in sys.argv[1:])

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
    hunt = None
    if args.from_hunt:
        # outcomes were already decided by hunt_failures.py; only logs and causes are added here
        profiles, rejected, hunt = load_hunt(args.from_hunt)
    elif args.submit:
        profiles, rejected = submit_profiles(args, verify)
        wait = args.wait if args.wait is not None else parse_duration("15m")
    else:
        profiles, rejected = existing_profiles(args, verify), []
        wait = args.wait or 0

    if not hunt:
        if profiles:
            watch_portfolios(args, profiles, verify, done, wait)
        for record in profiles.values():
            outcome = classify(record, done)
            # a done status that isn't in --ok_statuses (e.g. SCHEDULED with --ok_statuses COMPLETE)
            # is reported under its own name rather than as a failure
            record["outcome"] = outcome if outcome != "ok" else (
                "ok" if record["status"] in ok else record["status"].lower())

    everyone = {**profiles, **{f"rejected-{i}": r for i, r in enumerate(rejected)}}
    issues = [r["latest_issue"] for r in profiles.values() if r.get("latest_issue")]
    forecast_note = annotate_start(everyone, max(issues, key=parse_time) if issues else None)
    if hunt:
        # read logs back to just before the hunt started, unless --since asks for more
        hunt_age = int((datetime.now(timezone.utc) - parse_time(hunt["meta"]["started"])).total_seconds())
        since = max(args.since if args.since_given else 0, hunt_age + 300)
    else:
        since = int(time.monotonic() - started) + 120 if args.submit else args.since
    collect_evidence(kube, profiles, since)
    for record in everyone.values():
        if record["outcome"] != "ok":
            record["cause"] = likely_cause(record)

    if args.out_dir:
        out_dir = args.out_dir
    elif args.from_hunt:
        out_dir = os.path.dirname(os.path.abspath(args.from_hunt))  # next to hunt_profiles.json
    else:
        out_dir = f"diagnose-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    os.makedirs(out_dir, exist_ok=True)
    if hunt:
        mode = hunt["meta"].get("mode", "failure hunt")
    elif args.submit:
        mode = (f"submitted {len(everyone)} new profiles (region {args.region or 'random'}, "
                f"{args.scheduled_count} scheduled)")
    else:
        mode = f"existing profiles matching '{args.name_filter}'"
    meta = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": mode,
        "office": args.office,
        "base_url": args.base_url,
        "logs": "not read (--no_logs)" if kube is None else f"QA cluster, last {since // 60} min",
    }
    with open(os.path.join(out_dir, "report.md"), "w", encoding="utf-8") as file:
        if hunt:
            write_hunt_header(hunt, everyone, file, forecast_note, meta["logs"])
            write_markdown_report(everyone, file, forecast_note, meta, include_header=False)
        else:
            write_markdown_report(everyone, file, forecast_note, meta)
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as file:
        json.dump({pid: {k: v for k, v in r.items() if k != "payload"} for pid, r in everyone.items()},
                  file, indent=2, default=str)
    failed_payloads = [r["payload"] for r in everyone.values() if r["outcome"] != "ok"]
    with open(os.path.join(out_dir, "failed_payloads.json"), "w", encoding="utf-8") as file:
        json.dump(failed_payloads, file, indent=2)

    print_report(everyone, sys.stdout, forecast_note)
    print(f"\nReport written to {out_dir}/ (report.md, report.json, failed_payloads.json)")
    return 0 if not failed_payloads else 2


if __name__ == "__main__":
    sys.exit(main())
