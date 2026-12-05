"""Shared presentation helpers for the local operator views."""

from dataclasses import dataclass
from datetime import datetime
from html import escape
from itertools import groupby
from urllib.parse import urlencode

from project import iso, stored_time

DETAIL_ROLES = {"developer", "admin"}


@dataclass(frozen=True)
class Period:
    traffic: str
    hours: int
    start: datetime
    end: datetime
    previous: datetime
    retention_floor: datetime

    @property
    def query(self):
        return {"traffic": self.traffic, "hours": self.hours, "end": iso(self.end)}


def esc(value):
    return escape(str(value), quote=True)


def table(columns, rows):
    return (
        '<div class="scroll"><table><thead><tr>'
        + "".join("<th>" + esc(x) + "</th>" for x in columns)
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join("<td>" + str(c) + "</td>" for c in row) + "</tr>"
            for row in rows
        )
        + "</tbody></table></div>"
    )


def link(path, params, title):
    return (
        '<a href="' + esc(path + "?" + urlencode(params)) + '">' + esc(title) + "</a>"
    )


def sources(db, end, max_age, *, per_feed=False):
    # Read older stores that still have one row per logical service as well.
    rows = [dict(row) for row in db.execute("select * from sources order by service")]

    def condition(r):
        # window_expired accompanies a successful checkpoint; its unread
        # interval is already counted in the source's historical gaps.
        if r["last_error"] and r["last_error"] != "window_expired":
            return "Read failed"
        if r["last_success"] is None:
            return "No successful read"
        age = (
            end - stored_time(r["last_success"], "source checkpoint")
        ).total_seconds()
        return "Current" if -60 <= age <= max_age else "Stale"

    if per_feed:
        return [
            (r, condition(r))
            for r in sorted(rows, key=lambda r: (r["service"], r.get("source_id", "")))
        ]

    states = ("Read failed", "No successful read", "Stale", "Current")
    result = []
    for _, group in groupby(rows, key=lambda r: r["service"]):
        feeds = list(group)
        # A file replay has no authority over a live feed's freshness.
        live = [r for r in feeds if r.get("source_id")] or feeds
        state = min((condition(r) for r in live), key=states.index)
        summary = dict(live[0])
        stamps = [r["last_success"] for r in live]
        summary["last_success"] = min(stamps) if all(stamps) else None
        for counter in ("gaps", "drops", "rejected"):
            summary[counter] = sum(r[counter] for r in feeds)
        result.append((summary, state))
    return result
