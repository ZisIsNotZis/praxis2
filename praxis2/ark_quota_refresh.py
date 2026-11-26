"""Refresh Praxis2 quota observations using separately authorized Ark CLI accounts."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from .provider_config import discover_coding_plan_entries, pi_auth_path
from .quota_import import coding_plan_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", type=Path)
    parser.add_argument("bindings", type=Path)
    parser.add_argument("feed", type=Path)
    args = parser.parse_args()

    accounts = json.loads(args.bindings.read_text(encoding="utf-8"))
    configured = discover_coding_plan_entries(pi_auth_path())
    if not accounts or set(accounts) - set(configured) or len(set(accounts.values())) != len(accounts):
        parser.error("Expected distinct Ark account IDs for configured Pi entries.")
    try:
        feed = json.loads(args.feed.read_text(encoding="utf-8"))
    except FileNotFoundError:
        feed = {}
    if not isinstance(feed, dict):
        parser.error("Existing quota feed must be an account mapping.")

    updated = 0
    for entry, account_id in accounts.items():
        try:
            result = subprocess.run(
                [str(args.launcher.resolve()), entry, "usage", "plan", "--product", "coding-plan"],
                capture_output=True, check=True, timeout=20,
            )
            windows = coding_plan_snapshot(json.loads(result.stdout), account_id, time.time())
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
            print(f"{entry}: quota unavailable; retaining the previous observation")
            continue
        label = f"Volcengine ({entry})"
        prior = {w["name"]: w for w in feed.get(label, []) if isinstance(w, dict) and "name" in w}
        for window in windows:
            previous = prior.get(window["name"], {})
            if window["observed_at"] >= previous.get("observed_at", 0):
                prior[window["name"]] = window
        feed[label] = list(prior.values())
        updated += 1

    if updated:
        payload = json.dumps(feed, allow_nan=False) + "\n"
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.feed.parent,
                                         delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(payload)
                stream.close()
                os.replace(temp, args.feed)
            finally:
                temp.unlink(missing_ok=True)
    print(f"Refreshed {updated}/{len(accounts)} Ark accounts.")
    return int(updated != len(accounts))


if __name__ == "__main__":
    raise SystemExit(main())
