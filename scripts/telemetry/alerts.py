"""Evaluate recording and collector alerts against stored observations."""

import argparse
from http.client import HTTPException
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from collect import ReadFailure, transport_object
from dashboard_ui import sources
from recording_view import RUNBOOK
from recording_coverage import (
    changed_recordings,
    covers,
    has_sequence_gaps,
    recent_bot_checkpoint,
    snapshot_cursor,
)
from project import ENVIRONMENTS, TRAFFIC, iso, parsed, readonly, snapshot_generated_at


def evaluate(raw, snap, traffic, now, window, minimum, failures, max_age):
    health = sources(raw, now, max_age)
    generated = snapshot_generated_at(snap)
    required = {"discord-bot", "meeting", "documentation-system", "connectors"}
    feeds = [
        (row, status)
        for row, status in sources(raw, now, max_age, per_feed=True)
        if row["service"] in required and row.get("source_id")
    ]
    healthy = required == {row["service"] for row, _ in feeds} and all(
        status == "Current"
        and raw.execute(
            """select max(partial) from source_windows
               where service=:service and source_id=:source_id
                 and start<=:last_success and end>=:last_success""",
            row,
        ).fetchone()[0]
        == 0
        for row, status in feeds
    )
    if healthy and has_sequence_gaps(raw):
        healthy = not any(
            raw.execute(
                """select 1 from sequence_gap_windows where source_id=:source_id
                   and start<=:last_success and end>=:last_poll_start limit 1""",
                row,
            ).fetchone()
            for row, _ in feeds
        )
    recording_source = any(
        r["service"] == "discord-bot" and s == "Current" for r, s in health
    )
    fresh_snapshot = -60 <= (now - generated).total_seconds() <= max_age
    duration = timedelta(minutes=window)

    def observations(end):
        return snap.execute(
            """select count(*),coalesce(sum(outcome in ('interrupted','observed_error')),0),
                 coalesce(sum(outcome in ('open','unconfirmed')),0)
               from attempts where started=1 and traffic=? and cohort>=? and cohort<?""",
            (traffic, iso(end - duration), iso(end)),
        ).fetchone()

    count, bad, unsettled = observations(now)
    recording = "unknown"
    through = ""
    if fresh_snapshot and count >= minimum and bad >= failures:
        after = snapshot_cursor(snap, raw)
        if after is not None:
            # New evidence can revise a projected outcome or move its start
            # cohort. Only unchanged recordings can substantiate this breach.
            for (trace,) in changed_recordings(raw, after, traffic):
                row = snap.execute(
                    """select outcome from attempts where started=1 and traffic=? and trace_id=?
                       and cohort>=? and cohort<?""",
                    (traffic, trace, iso(now - duration), iso(now)),
                ).fetchone()
                if row:
                    count -= 1
                    bad -= row[0] in ("interrupted", "observed_error")
                    unsettled -= row[0] in ("open", "unconfirmed")
            if count >= minimum and bad >= failures:
                recording = "breach"
    elif fresh_snapshot and recording_source and bad + unsettled < failures:
        # Polls trail the clock. Recover against a full recent window ending at
        # the latest common checkpoint captured alongside the recording evidence.
        end = recent_bot_checkpoint(snap, now, generated, max_age)
        if end and covers(
            snap, raw, "discord-bot", end - duration, end, traffic=traffic
        ):
            count, bad, unsettled = observations(end)
            through = f" through {iso(end)}"
            if count >= minimum and bad + unsettled < failures:
                recording = "healthy"
    return {
        "collection": (
            "healthy" if healthy and fresh_snapshot else "breach",
            "Collector coverage and recording snapshot",
        ),
        "recording": (
            recording,
            f"{bad} interrupted or failed of {count} started, {unsettled} unresolved in {window} minutes{through}",
        ),
    }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def discord_send(url):
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "discord.com"
        or not re.fullmatch(r"/api/webhooks/[0-9]+/[A-Za-z0-9_-]+", parts.path)
        or parts.query
        or parts.fragment
    ):
        raise ValueError("invalid Discord webhook")

    webhook_id = parts.path.split("/")[3]

    def deliver(content):
        data = json.dumps(
            {"content": content, "allowed_mentions": {"parse": []}}
        ).encode()
        req = Request(
            url + "?wait=true",
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Misty-Telemetry",
            },
        )
        try:
            with build_opener(NoRedirect()).open(req, timeout=5) as response:
                if response.status != 200:
                    return False
                body = response.read(65537)
                if len(body) > 65536 or response.length:
                    return False
                receipt = json.loads(body, object_pairs_hook=transport_object)
                message_id = receipt.get("id") if isinstance(receipt, dict) else None
                return (
                    isinstance(message_id, str)
                    and bool(re.fullmatch(r"[1-9][0-9]{0,19}", message_id))
                    and receipt.get("webhook_id") == webhook_id
                    and receipt.get("content") == content
                )
        except (OSError, HTTPException, ValueError, RecursionError, ReadFailure):
            return False

    return deliver


def notify(
    state,
    env,
    traffic,
    conditions,
    *,
    now,
    owner,
    dashboard,
    window,
    send,
    silenced=False,
):
    with state:
        state.execute("begin immediate")
        state.execute("""create table if not exists incidents(environment text,traffic text,signal text,
                    open integer,changed text,evaluated text,primary key(environment,traffic,signal))""")
        if "evaluated" not in {
            r[1] for r in state.execute("pragma table_info(incidents)")
        }:
            state.execute("alter table incidents add column evaluated text")
    results = []
    for signal, (condition, detail) in conditions.items():
        # Source coverage is environment-wide; recording outcomes have a traffic cohort.
        group = "all" if signal == "collection" else traffic
        key = (env, group, signal)
        with state:
            state.execute("begin immediate")
            row = state.execute(
                "select open,coalesce(evaluated,changed) from incidents where environment=? and traffic=? and signal=?",
                key,
            ).fetchone()
            if row and now < parsed(row[1]):
                continue
            state.execute(
                """insert into incidents(environment,traffic,signal,open,evaluated)
                   values(?,?,?,0,?) on conflict(environment,traffic,signal)
                   do update set evaluated=excluded.evaluated""",
                (*key, now.isoformat(timespec="microseconds")),
            )
            active = bool(row and row[0])
            if silenced or condition == "unknown" or active == (condition == "breach"):
                continue
            kind = "breach" if condition == "breach" else "recovery"
            query = urlencode(
                {
                    "traffic": traffic,
                    "hours": max(
                        1, next((h for h in (1, 6, 24, 168) if h * 60 >= window), 168)
                    ),
                    "end": iso(now),
                }
            )
            content = f"Misty {env} · {signal} {kind} · {group}\n{detail}. Owner: {owner}.\n{dashboard.rstrip('/')}/{env}/overview?{query}\n{RUNBOOK}"
            ok = send(content)
            results.append((signal, kind, ok))
            if ok:
                state.execute(
                    "update incidents set open=?,changed=? where environment=? and traffic=? and signal=?",
                    (condition == "breach", iso(now), *key),
                )
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("db", "snapshot", "state", "owner", "dashboard-url"):
        p.add_argument("--" + key, required=True)
    p.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    p.add_argument("--traffic", choices=TRAFFIC, required=True)
    for k in ("window-minutes", "min-started", "failure-count", "max-age-seconds"):
        p.add_argument("--" + k, type=int, required=True)
    p.add_argument("--silence-until", help="UTC instant ending planned maintenance")
    p.add_argument(
        "--send",
        action="store_true",
        help="Deliver notifications and persist acknowledged transitions",
    )
    a = p.parse_args()
    if (
        min(a.window_minutes, a.min_started, a.failure_count, a.max_age_seconds) <= 0
        or a.window_minutes > 7 * 24 * 60
    ):
        p.error("positive thresholds and a window up to seven days required")
    url = urlsplit(a.dashboard_url)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        p.error("invalid dashboard URL")
    now = datetime.now(timezone.utc)
    try:
        with (
            closing(readonly(a.db, a.environment)) as raw,
            closing(readonly(a.snapshot, a.environment)) as snap,
        ):
            conditions = evaluate(
                raw,
                snap,
                a.traffic,
                now,
                a.window_minutes,
                a.min_started,
                a.failure_count,
                a.max_age_seconds,
            )
    except (OSError, sqlite3.Error):
        conditions = {
            "collection": ("breach", "Collector or snapshot unreadable"),
            "recording": ("unknown", "Coverage unavailable"),
        }
    if not a.send:
        print(json.dumps(conditions))
        return
    state_path = Path(a.state)
    if not state_path.parent.is_dir() or state_path.parent.stat().st_mode & 0o077:
        p.error("incident state directory must be owner-only")
    if any(
        state_path.resolve() == Path(f).resolve()
        or (state_path.exists() and Path(f).exists() and state_path.samefile(f))
        for f in (a.db, a.snapshot)
    ):
        p.error("incident state requires a separate database")
    send = discord_send(os.environ.get("RECORDING_ALERT_WEBHOOK", ""))
    with closing(sqlite3.connect(a.state, timeout=15)) as state:
        result = notify(
            state,
            a.environment,
            a.traffic,
            conditions,
            now=now,
            owner=a.owner,
            dashboard=a.dashboard_url,
            window=a.window_minutes,
            send=send,
            silenced=bool(a.silence_until and now < parsed(a.silence_until)),
        )
    print(json.dumps(result))
    if any(not ok for _, _, ok in result):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
