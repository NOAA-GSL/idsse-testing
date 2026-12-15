"""Submit test profiles in batches until enough of them fail, then explain the failures (GSL QA).

While it runs, each round only submits --batch profiles (random_profile_generator.py, unchanged),
waits until they all reach a done status (or --wait runs out) and classifies them. No service logs
are read and no report is written during the hunt; the profiles are saved to hunt_profiles.json
after every round so an interrupted hunt can still be explained.

The hunt stops when --failures failed profiles have been collected, after --max_batches rounds,
after --max_time, or on Ctrl-C. Then it runs the explain step once:
  diagnose_profiles.py --from_hunt <out_dir>/hunt_profiles.json
which reads the service logs back to the start of the hunt, finds each failure's likely cause and
writes report.md, report.json and failed_payloads.json to the same directory. To explain the same
hunt again later (e.g. with a different --since): make explain HUNT=<out_dir>/hunt_profiles.json

Counted as failures (--count_as): submit, no_portfolio and failed by default; add stuck to also
count profiles that were still CREATED / PROCESSING when the wait ran out. COMPLETE and SCHEDULED
portfolios are successes. Batches default to --scheduled_count 0, since SCHEDULED profiles don't
exercise the backend.

Examples (from idsse-testing/qa, with the venv that has requests + pyproj):
  python hunt_failures.py --office BOU --insecure --failures 5
  python hunt_failures.py --office BOU --insecure --batch 10 --failures 10 --region CONUS --delete_ok
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone

import requests
import urllib3

import diagnose_profiles as dp

logger = logging.getLogger("hunt")
HERE = os.path.dirname(os.path.abspath(__file__))


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Stop:
    """Ctrl-C finishes the current batch, then stops and explains; a second Ctrl-C quits now."""

    requested = False

    @classmethod
    def handle(cls, *_):
        if cls.requested:
            raise KeyboardInterrupt
        cls.requested = True
        logger.warning("stop requested: finishing this batch, then explaining (Ctrl-C again to quit now)")


class Progress:
    """Logs a batch's progress: the first message of a step right away, then at most every `every`
    seconds, and always the last message of a step so the final state is shown."""

    def __init__(self, number: int, every: float = 30.0):
        self.number, self.every, self.last_logged, self.pending = number, every, 0.0, None

    def __call__(self, message: str) -> None:
        now = time.monotonic()
        if now - self.last_logged >= self.every:
            logger.info("batch %d: %s", self.number, message)
            self.last_logged, self.pending = now, None
        else:
            self.pending = message

    def flush(self) -> None:
        if self.pending:
            logger.info("batch %d: %s", self.number, self.pending)
            self.pending = None
        self.last_logged = 0.0


def run_batch(number: int, args, verify: bool, done: set, ok: set) -> tuple[dict, dict]:
    """Submit one batch, wait, classify. Returns (records by id or rejected key, batch stats)."""
    started = time.monotonic()
    batch_args = argparse.Namespace(**{**vars(args), "count": args.batch})
    progress = Progress(number)
    accepted, rejected = dp.submit_profiles(batch_args, verify, progress=progress)
    progress.flush()
    for record in list(accepted.values()) + rejected:
        record["name"] = f"{record['name']} (batch {number})"  # colors repeat across batches
        record["batch"] = number

    if accepted and not Stop.requested:
        logger.info("batch %d: waiting up to %dm for %d portfolios (polling every %ss)", number,
                    args.wait // 60, len(accepted), int(args.interval))
        dp.watch_portfolios(batch_args, accepted, verify, done, args.wait, progress=progress)
        progress.flush()
    for record in accepted.values():
        outcome = dp.classify(record, done)
        record["outcome"] = outcome if outcome != "ok" else (
            "ok" if record["status"] in ok else record["status"].lower())

    records = {**accepted, **{f"b{number}-rejected-{i}": r for i, r in enumerate(rejected)}}
    stats = {"batch": number, "submitted": len(records), "seconds": round(time.monotonic() - started),
             **Counter(r["outcome"] for r in records.values())}
    return records, stats


def delete_ok_profiles(records: dict, base_url: str, verify: bool) -> int:
    """Delete this batch's successful profiles from DSD (only ids this run created)."""
    deleted = 0
    with requests.Session() as session:
        session.verify = verify
        for pid, record in records.items():
            # only accepted profiles can be "ok", so rejected entries (no DSD id) are never deleted
            if record["outcome"] == "ok":
                response = session.delete(f"{base_url}/vulnerabilities/{pid}", timeout=30)
                deleted += response.ok
    return deleted


def save_state(path: str, everyone: dict, batches: list[dict], meta: dict) -> None:
    """hunt_profiles.json: everything the explain step needs, rewritten after every batch."""
    keep = ("name", "payload", "outcome", "status", "status_history", "latest_issue",
            "submit_status", "submit_body", "batch")
    profiles = [{"id": None if "-rejected-" in pid else pid, **{k: r.get(k) for k in keep}}
                for pid, r in everyone.items()]
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as file:
        json.dump({"meta": meta, "batches": batches, "profiles": profiles}, file, indent=1, default=str)
    os.replace(tmp, path)  # never leave a half-written file behind


def explain(args, state_path: str, out_dir: str) -> int:
    """Run diagnose_profiles.py --from_hunt once, writing report.md into out_dir."""
    cmd = [sys.executable, os.path.join(HERE, "diagnose_profiles.py"), "--office", args.office,
           "--base_url", args.base_url, "--from_hunt", state_path, "--out_dir", out_dir,
           "--kubeconfig", args.kubeconfig, "--context", args.context, "--qa_server", args.qa_server,
           "--namespace", args.namespace]
    if args.insecure:
        cmd.append("--insecure")
    if args.no_logs:
        cmd.append("--no_logs")
    logger.info("explaining the failures (reading service logs back to the start of the hunt) ...")
    return subprocess.run(cmd, check=False).returncode


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(sys.stderr)])
    dp.logger.setLevel(logging.WARNING)  # the hunt prints its own progress
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--office", required=True)
    parser.add_argument("--base_url", default="https://wids-idsse-2/idss/dsd/api")
    parser.add_argument("--insecure", action="store_true", help="skip TLS verification (QA)")
    parser.add_argument("--batch", type=int, default=10, help="profiles per batch (default 10, max 150)")
    parser.add_argument("--failures", type=int, default=5, help="stop after this many failures (default 5)")
    parser.add_argument("--max_batches", type=int, default=20, help="stop after this many batches (default 20)")
    parser.add_argument("--max_time", type=dp.parse_duration, default=dp.parse_duration("3h"),
                        help="stop after this long (default 3h)")
    parser.add_argument("--wait", type=dp.parse_duration, default=dp.parse_duration("15m"),
                        help="how long each batch waits for its portfolios (default 15m)")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds between portfolio polls")
    parser.add_argument("--count_as", default="submit,no_portfolio,failed",
                        help="outcomes counted as failures (default submit,no_portfolio,failed; add stuck)")
    parser.add_argument("--done_statuses", default="COMPLETE,SCHEDULED,FAILED")
    parser.add_argument("--ok_statuses", default="COMPLETE,SCHEDULED")
    parser.add_argument("--region", default=None)
    parser.add_argument("--max_severity_levels", type=int, default=1)
    parser.add_argument("--conus_bounds", default="outline", choices=("outline", "grid"))
    parser.add_argument("--scheduled_count", type=int, default=0,
                        help="scheduled profiles per batch (default 0: they don't exercise the backend)")
    parser.add_argument("--delete_ok", action="store_true",
                        help="delete each batch's successful profiles from DSD (only ones this run made)")
    parser.add_argument("--no_explain", action="store_true",
                        help="don't run the explain step at the end (run make explain HUNT=... later)")
    parser.add_argument("--no_logs", action="store_true", help="explain without reading service logs")
    parser.add_argument("--kubeconfig", default=os.path.expanduser("~/.kube/wids-idsse-2.kubeconfig"))
    parser.add_argument("--context", default="microk8s")
    parser.add_argument("--qa_server", default="https://137.75.165.20:16443")
    parser.add_argument("--namespace", default="idsse")
    parser.add_argument("--out_dir", default=None, help="default: hunt-<UTC time>")
    args = parser.parse_args()
    if not 1 <= args.batch <= 150:
        parser.error("--batch must be between 1 and 150 (the generator has 150 profile names)")

    verify = not args.insecure
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    done = {s.strip().upper() for s in args.done_statuses.split(",") if s.strip()}
    ok = {s.strip().upper() for s in args.ok_statuses.split(",") if s.strip()}
    counted = {s.strip() for s in args.count_as.split(",") if s.strip()}

    if not args.no_logs and not args.no_explain:
        # fail now rather than after hours of hunting if the explain step won't reach QA's logs
        dp.Kube(args.kubeconfig, args.context, args.namespace, args.qa_server).guard()

    out_dir = args.out_dir or f"hunt-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    os.makedirs(out_dir, exist_ok=True)
    state_path = os.path.join(out_dir, "hunt_profiles.json")
    meta = {"started": utc_now(), "status": "running", "goal": args.failures, "batch": args.batch,
            "count_as": sorted(counted), "office": args.office, "base_url": args.base_url,
            "mode": f"batches of {args.batch} new profiles (region {args.region or 'random'}, "
                    f"{args.scheduled_count} scheduled per batch)"}
    signal.signal(signal.SIGINT, Stop.handle)
    logger.info("hunting for %d failures in batches of %d; saving progress to %s", args.failures,
                args.batch, state_path)

    everyone: dict = {}
    batches: list[dict] = []
    started = time.monotonic()
    found = 0
    reason = None
    while reason is None:
        number = len(batches) + 1
        logger.info("batch %d: submitting %d profiles (failures so far %d/%d)", number, args.batch,
                    found, args.failures)
        records, stats = run_batch(number, args, verify, done, ok)
        everyone.update(records)
        batches.append(stats)
        found = sum(1 for r in everyone.values() if r["outcome"] in counted)
        if args.delete_ok:
            stats["deleted_ok"] = delete_ok_profiles(records, args.base_url, verify)
        logger.info("batch %d done in %ss: %s; failures %d/%d", number, stats["seconds"],
                    ", ".join(f"{k} {v}" for k, v in stats.items()
                              if k not in ("batch", "submitted", "seconds", "deleted_ok")),
                    found, args.failures)
        if args.delete_ok:
            logger.info("deleted %d successful profiles from batch %d", stats["deleted_ok"], number)

        if found >= args.failures:
            reason = f"goal reached: {found} failures"
        elif len(batches) >= args.max_batches:
            reason = f"stopped after --max_batches {args.max_batches}"
        elif time.monotonic() - started >= args.max_time:
            reason = f"stopped after --max_time ({int(time.monotonic() - started) // 60} min)"
        elif Stop.requested:
            reason = "stopped by Ctrl-C"
        meta["status"] = reason or f"running (after batch {number})"
        if reason:
            meta["ended"] = utc_now()
        save_state(state_path, everyone, batches, meta)

    print(f"{reason}. {found} failure(s) in {len(everyone)} profiles over {len(batches)} batch(es).")
    if args.no_explain:
        print(f"Profiles saved to {state_path}. Explain them with: make explain HUNT={state_path}")
    else:
        rc = explain(args, state_path, out_dir)
        if rc not in (0, 2):  # 2 just means "there were failures"
            logger.error("explain step failed (exit %s); rerun it with: make explain HUNT=%s", rc, state_path)
        else:
            print(f"Report: {out_dir}/report.md (also report.json, failed_payloads.json)")
    return 0 if found >= args.failures else 2


if __name__ == "__main__":
    sys.exit(main())
