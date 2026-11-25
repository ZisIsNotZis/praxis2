"""Convert authorized Ark CLI Coding Plan snapshots into a Praxis2 quota feed."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import time

from .provider_config import discover_coding_plan_entries, pi_auth_path

WINDOWS = {"session": "5-hour", "weekly": "weekly", "monthly": "monthly"}


def coding_plan_snapshot(payload, account_id, now):
    viewer = payload["viewer"]
    if str(viewer.get("account_id", "")) != account_id:
        raise ValueError("Ark CLI returned a different account.")
    matches = [item for item in payload["items"] if item.get("product") == "coding-plan"]
    if len(matches) != 1 or matches[0].get("subscribed") is not True or matches[0].get("error"):
        raise ValueError("No usable personal Coding Plan snapshot.")
    item = matches[0]
    observed_at = item["updated_at"]
    if type(observed_at) not in (int, float):
        raise ValueError("Invalid Coding Plan observation time.")
    # Ark CLI builds have returned both epoch milliseconds and epoch seconds.
    if observed_at >= 100_000_000_000:
        observed_at /= 1000
    if not now - 300 < observed_at <= now + 30:
        raise ValueError("Coding Plan snapshot is stale or has an invalid observation time.")
    windows = {}
    for period in item["periods"]:
        name = WINDOWS.get(period["label"])
        if name is None:
            continue
        percent = period["percent"]
        if name in windows or type(percent) not in (int, float) or not 0 <= percent <= 100:
            raise ValueError("Invalid Coding Plan window.")
        window = {"scope": "subscription", "name": name,
                  "used_percent": percent, "observed_at": observed_at}
        if period.get("reset_at") is not None:
            reset = datetime.fromisoformat(period["reset_at"])
            if reset.utcoffset() is None:
                raise ValueError("Coding Plan reset time must carry a time zone.")
            window["reset_at"] = reset.timestamp()
        windows[name] = window
    if set(windows) != set(WINDOWS.values()):
        raise ValueError("Coding Plan snapshot must contain all three windows.")
    return list(windows.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coding-plan", nargs=3, action="append", required=True,
                        metavar=("PI_ENTRY", "ACCOUNT_ID", "ARKCLI_JSON"))
    args = parser.parse_args()
    accounts = discover_coding_plan_entries(pi_auth_path())
    feed = {}
    identities = set()
    now = time.time()
    try:
        for entry, account_id, source in args.coding_plan:
            label = f"Volcengine ({entry})"
            if entry not in accounts or label in feed or not account_id or account_id in identities:
                raise ValueError("Select a configured Pi entry and a distinct verified Ark account for each snapshot.")
            with Path(source).open(encoding="utf-8") as stream:
                feed[label] = coding_plan_snapshot(json.load(stream), account_id, now)
            identities.add(account_id)
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        parser.error("Invalid, stale, missing, or mismatched Coding Plan snapshot.")
    print(json.dumps(feed, allow_nan=False))


if __name__ == "__main__":
    main()
