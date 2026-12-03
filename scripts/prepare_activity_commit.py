#!/usr/bin/env python3
"""Create the planned number of activity commits for the local day.

Each local day maps deterministically to an irregular commit count in 1..10 so
the contribution graph stays active every day while varying naturally across
all four GitHub green intensity levels.

Because GitHub Actions frequently throttles high-frequency cron schedules to
only 1-3 runs per day, this script creates any intermediate commits locally
within a single run and leaves the final heartbeat update in the working tree
for `git-auto-commit-action` to commit and push everything together.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import subprocess
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import update_github_stats


ROOT = Path(__file__).resolve().parents[1]
HEARTBEAT_PATH = ROOT / ".github" / "activity-heartbeat.txt"
MARKER = "chore: daily activity heartbeat"

# Keep the same author/committer identity used by git-auto-commit-action so
# every commit is properly attributed to the account's contribution graph.
AUTHOR_NAME = os.environ.get("ACTIVITY_AUTHOR_NAME", "lwc-1")
AUTHOR_EMAIL = os.environ.get(
    "ACTIVITY_AUTHOR_EMAIL", "283096632+lwc-1@users.noreply.github.com"
)
COMMITTER_NAME = os.environ.get("ACTIVITY_COMMITTER_NAME", "github-actions[bot]")
COMMITTER_EMAIL = os.environ.get(
    "ACTIVITY_COMMITTER_EMAIL",
    "41898282+github-actions[bot]@users.noreply.github.com",
)

# Four natural intensity tiers matching GitHub's contribution color scale when
# max daily commits is ~10.
TIERS: dict[str, tuple[int, ...]] = {
    "light": (1, 2),
    "medium": (3, 4, 5),
    "high": (6, 7, 8),
    "peak": (9, 10),
}
EPOCH = date(2026, 1, 1)
SEED_NAMESPACE = "lwc-1-activity-v2"


def get_timezone():
    timezone_name = os.environ.get("ACTIVITY_TIMEZONE", "Asia/Shanghai")
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        # Asia/Shanghai has no daylight-saving transition. The fixed-offset
        # fallback keeps local Windows tests working without a tzdata package.
        if timezone_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        return timezone.utc


def get_now() -> datetime:
    return datetime.now(get_timezone())


def tier_of(count: int) -> str:
    for name, values in TIERS.items():
        if count in values:
            return name
    return "peak"


def _day_rng(day: date) -> random.Random:
    digest = hashlib.sha256(f"{SEED_NAMESPACE}:{day.isoformat()}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _choose_weighted_tier(
    day: date,
    rng: random.Random,
    days_since_heavy: int,
    prev_tiers: list[str],
    prev_count: int | None,
) -> str:
    is_weekend = day.weekday() >= 5
    if is_weekend:
        weights = {"light": 32, "medium": 40, "high": 21, "peak": 7}
    else:
        weights = {"light": 20, "medium": 38, "high": 28, "peak": 14}

    # Roughly every ~5 days (irregularly, not on a rigid 5-day period),
    # increase the likelihood of a stronger 6-10 commit day so the graph
    # never turns into a flat monotone strip.
    if days_since_heavy >= 6:
        weights["light"] = 0
        weights["medium"] = 0
        weights["high"] = 60
        weights["peak"] = 40
    elif days_since_heavy == 5:
        weights["high"] += 35
        weights["peak"] += 20
    elif days_since_heavy == 4:
        weights["high"] += 15
        weights["peak"] += 8

    # Avoid two peak (9-10) days back-to-back.
    if prev_count is not None and prev_count >= 9:
        weights["peak"] = 0

    # Avoid staying in the exact same green shade for 3 consecutive days.
    if len(prev_tiers) >= 2 and prev_tiers[-1] == prev_tiers[-2]:
        weights[prev_tiers[-1]] = 0

    candidates = [t for t, w in weights.items() if w > 0]
    if not candidates:
        candidates = list(TIERS.keys())
        candidate_weights = [1] * len(candidates)
    else:
        candidate_weights = [weights[t] for t in candidates]

    return rng.choices(candidates, weights=candidate_weights, k=1)[0]


def target_for(day_value: date | str) -> int:
    """Return a deterministic, irregular daily commit target in 1..10."""
    target_day = date.fromisoformat(day_value) if isinstance(day_value, str) else day_value

    if target_day < EPOCH:
        rng = _day_rng(target_day)
        return rng.randint(1, 10)

    prev_count: int | None = None
    prev_tiers: list[str] = []
    days_since_heavy = 0

    current = EPOCH
    result = 3
    while current <= target_day:
        rng = _day_rng(current)
        tier = _choose_weighted_tier(
            current, rng, days_since_heavy, prev_tiers, prev_count
        )
        choices = [v for v in TIERS[tier] if v != prev_count]
        if not choices:
            choices = list(TIERS[tier])
        result = rng.choice(choices)

        if result >= 6:
            days_since_heavy = 0
        else:
            days_since_heavy += 1

        prev_count = result
        prev_tiers = (prev_tiers + [tier])[-2:]
        current += timedelta(days=1)

    return result


def count_today_commits(start: datetime, end: datetime) -> int:
    result = subprocess.run(
        [
            "git",
            "log",
            "--all",
            f"--since={start.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            f"--until={end.strftime('%Y-%m-%dT%H:%M:%S%z')}",
            "--format=%s",
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return sum(line.startswith(MARKER) for line in result.stdout.splitlines())


def write_heartbeat(timestamp: datetime, target: int, completed: int) -> None:
    HEARTBEAT_PATH.write_text(
        "\n".join(
            [
                f"date={timestamp.date().isoformat()}",
                f"target={target}",
                f"completed={completed}",
                f"updated_at={timestamp.isoformat(timespec='seconds')}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def plan_commit_timestamps(
    now: datetime, count: int, start_index: int
) -> list[datetime]:
    """Generate `count` strictly ascending timestamps earlier in today's local day."""
    if count <= 0:
        return []

    day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    latest = now - timedelta(seconds=10)
    if latest <= day_start + timedelta(seconds=count):
        # Very shortly after local midnight: space commits 1 second apart safely.
        base = max(day_start + timedelta(seconds=1), now - timedelta(seconds=count + 1))
        return [base + timedelta(seconds=i) for i in range(count)]

    # Prefer realistic daytime window starting around 08:30 if current time allows.
    preferred_start = day_start + timedelta(hours=8, minutes=30)
    if latest > preferred_start + timedelta(minutes=count * 5):
        window_start = preferred_start
    else:
        window_start = day_start + timedelta(seconds=30)

    span_seconds = int((latest - window_start).total_seconds())
    rng = random.Random(
        int.from_bytes(
            hashlib.sha256(
                f"{SEED_NAMESPACE}:ts:{now.date().isoformat()}:{start_index}:{count}".encode(
                    "utf-8"
                )
            ).digest(),
            "big",
        )
    )

    if span_seconds <= count:
        return [window_start + timedelta(seconds=i) for i in range(count)]

    offsets = sorted(rng.sample(range(span_seconds), count))
    return [window_start + timedelta(seconds=offset) for offset in offsets]


def make_local_commit(timestamp: datetime, include_readme: bool) -> None:
    paths = [str(HEARTBEAT_PATH.relative_to(ROOT))]
    if include_readme and (ROOT / "README.md").exists():
        paths.append("README.md")

    subprocess.run(["git", "add", "--", *paths], cwd=ROOT, check=True)

    env = os.environ.copy()
    iso_ts = timestamp.isoformat(timespec="seconds")
    env.update(
        {
            "GIT_AUTHOR_NAME": AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
            "GIT_AUTHOR_DATE": iso_ts,
            "GIT_COMMITTER_NAME": COMMITTER_NAME,
            "GIT_COMMITTER_EMAIL": COMMITTER_EMAIL,
            "GIT_COMMITTER_DATE": iso_ts,
        }
    )

    subprocess.run(
        ["git", "commit", "-m", MARKER],
        cwd=ROOT,
        env=env,
        check=True,
    )


def preview_schedule(start_day: date, days: int) -> None:
    bars = {"light": "░", "medium": "▒", "high": "▓", "peak": "█"}
    counts = []
    for offset in range(days):
        d = start_day + timedelta(days=offset)
        c = target_for(d)
        t = tier_of(c)
        counts.append(c)
        print(f"{d.isoformat()} ({d.strftime('%a')}): {c:2d}  {bars[t] * c}  [{t}]")
    print(f"Summary ({days}d): min={min(counts)}, max={max(counts)}, avg={sum(counts)/len(counts):.2f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare daily activity commits.")
    parser.add_argument(
        "--preview",
        type=int,
        metavar="DAYS",
        help="Preview the next DAYS of deterministic targets without modifying git.",
    )
    args = parser.parse_args()

    now = get_now()
    if args.preview:
        preview_schedule(now.date(), args.preview)
        return

    day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    day_end = datetime.combine(now.date(), time.max.replace(microsecond=0), tzinfo=now.tzinfo)
    target = target_for(now.date())
    completed = count_today_commits(day_start, day_end)

    print(f"Today's deterministic activity target: {target} ({tier_of(target)})")
    print(f"Heartbeat commits already completed: {completed}")

    if completed >= target:
        print("Today's target is complete; leaving the working tree unchanged.")
        return

    remaining = target - completed

    # Update README statistics once on the first commit of the day.
    update_github_stats.main()

    # Create any intermediate commits locally so a single Actions run is enough
    # to reach today's full target even when GitHub throttles cron schedules.
    pre_commit_count = remaining - 1
    timestamps = plan_commit_timestamps(now, pre_commit_count, completed + 1)
    for idx, ts in enumerate(timestamps):
        step_num = completed + idx + 1
        write_heartbeat(ts, target, step_num)
        make_local_commit(ts, include_readme=(idx == 0))
        print(f"Created intermediate heartbeat commit {step_num}/{target} at {ts.isoformat(timespec='seconds')}.")

    # Leave the final commit in the working tree for git-auto-commit-action to
    # commit and push together with any intermediate commits created above.
    write_heartbeat(now, target, target)
    print(f"Prepared final heartbeat commit {target}/{target} for git-auto-commit-action.")


if __name__ == "__main__":
    main()
