"""Natural-language schedule parser producing validated timezone-aware job previews."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from croniter import croniter
from pydantic import BaseModel, Field

from backend.ai.base import AIRequest, ChatMessage
from backend.ai.manager import CloudAIManager

ScheduleKind = Literal["reminder", "daily", "weekly", "interval", "conditional"]
NotifyPolicy = Literal["on_change", "always", "on_failure", "silent"]
MisfirePolicy = Literal["run_once_if_safe", "skip", "coalesce"]


class ConditionRule(BaseModel):
    metric: str
    operator: Literal["gt", "lt", "gte", "lte", "eq", "ne"] = "gt"
    threshold: float | bool | str


class InterpretedSchedule(BaseModel):
    name: str
    schedule_kind: ScheduleKind
    timezone: str = "Asia/Kolkata"
    cron_expr: str | None = None
    interval_seconds: int | None = None
    run_at: datetime | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    prompt: str | None = None
    condition: ConditionRule | None = None
    notification_policy: NotifyPolicy = "on_change"
    misfire_policy: MisfirePolicy = "run_once_if_safe"
    interpreted_human: str
    preview_next_runs: list[str] = Field(default_factory=list)
    ambiguous: bool = False
    requires_confirmation: bool = False
    clarification_or_reason: str = ""
    interpretation_source: Literal["deterministic", "cloud_ai"] = "deterministic"


_WEEKDAY_MAP = {
    "sunday": "0",
    "sun": "0",
    "monday": "1",
    "mon": "1",
    "tuesday": "2",
    "tue": "2",
    "wednesday": "3",
    "wed": "3",
    "thursday": "4",
    "thu": "4",
    "friday": "5",
    "fri": "5",
    "saturday": "6",
    "sat": "6",
}

_TIME_RE = re.compile(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.IGNORECASE)
_IN_DELTA_RE = re.compile(
    r"\bin\s+(\d+)\s+(second|seconds|sec|minute|minutes|min|hour|hours|hr|day|days)\b",
    re.IGNORECASE,
)
_INTERVAL_RE = re.compile(
    r"\bevery\s+(\d+)\s+(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b",
    re.IGNORECASE,
)
_WEEKLY_RE = re.compile(
    r"\bevery\s+(monday|mon|tuesday|tue|wednesday|wed|thursday|thu|"
    r"friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)
_EXPLICIT_DATE_RE = re.compile(r"\bon\s+(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s,]+", re.IGNORECASE)
_THRESHOLD_RE = re.compile(
    r"\b(cpu|memory|ram|disk)\s*(?:usage\s*)?(?:>|>=|exceeds|above|over)\s*(\d+(?:\.\d+)?)\s*%?",
    re.IGNORECASE,
)


def _extract_time_hm(text: str) -> tuple[int, int, bool]:
    """Return (hour_24, minute, explicitly_found)."""
    m = _TIME_RE.search(text)
    if not m:
        return 9, 0, False
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    hour = max(0, min(23, hour))
    minute = max(0, min(59, minute))
    return hour, minute, True


def _compute_preview_runs(
    *,
    cron_expr: str | None,
    interval_seconds: int | None,
    run_at: datetime | None,
    tz_name: str,
    now_local: datetime,
    count: int = 3,
) -> list[str]:
    tz = ZoneInfo(tz_name)
    runs: list[str] = []
    if cron_expr and croniter.is_valid(cron_expr):
        itr = croniter(cron_expr, now_local)
        for _ in range(count):
            nxt = itr.get_next(datetime)
            if nxt.tzinfo is None:
                nxt = nxt.replace(tzinfo=tz)
            runs.append(nxt.astimezone(tz).isoformat())
    elif interval_seconds:
        cur = now_local
        for _ in range(count):
            cur = cur + timedelta(seconds=interval_seconds)
            runs.append(cur.astimezone(tz).isoformat())
    elif run_at is not None:
        runs.append(run_at.astimezone(tz).isoformat())
    return runs


def _infer_action(text: str) -> tuple[str | None, dict[str, Any], str | None, ConditionRule | None]:
    """Deterministically route monitoring/office intents before falling back to AI prompts."""
    lower = text.lower()
    thresh_match = _THRESHOLD_RE.search(text)
    if thresh_match:
        metric_raw = thresh_match.group(1).lower()
        metric = {
            "cpu": "cpu_percent",
            "memory": "memory_percent",
            "ram": "memory_percent",
            "disk": "disk_percent",
        }[metric_raw]
        return (
            "monitor.system_health",
            {},
            None,
            ConditionRule(metric=metric, operator="gt", threshold=float(thresh_match.group(2))),
        )

    url_match = _URL_RE.search(text)
    if url_match and any(
        k in lower for k in ("uptime", "down", "monitor", "check", "ping", "site")
    ):
        return (
            "monitor.website_uptime",
            {"url": url_match.group(0)},
            None,
            ConditionRule(metric="available", operator="eq", threshold=False),
        )

    if any(k in lower for k in ("system health", "cpu", "memory usage", "disk usage")):
        return "monitor.system_health", {}, None, None

    if "project status" in lower or "check project" in lower:
        if "report" in lower or "pdf" in lower:
            return "office.project_status_report", {"fmt": "pdf"}, None, None
        return "monitor.project_status", {}, None, None

    if "daily plan" in lower or "morning plan" in lower:
        return "office.daily_plan", {}, None, None

    if any(k in lower for k in ("remind me", "reminder")):
        cleaned = re.sub(
            r"^\s*remind\s+me\s+(?:in\s+\d+\s+\w+|tomorrow|today|on\s+\d{4}-\d{2}-\d{2}|at\s+\d+(?::\d+)?\s*(?:am|pm)?\s*)*(?:to\s+)?",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        return "notify.reminder", {"message": cleaned or text.strip()}, None, None

    return None, {}, text.strip(), None


class NaturalLanguageScheduleParser:
    """Converts natural-language commands into validated timezone-aware schedules."""

    def __init__(
        self,
        *,
        default_timezone: str = "Asia/Kolkata",
        ai_manager: CloudAIManager | None = None,
    ) -> None:
        self._default_tz = default_timezone
        self._ai = ai_manager

    async def parse(
        self,
        command: str,
        *,
        timezone_name: str | None = None,
        use_ai: bool = True,
        reference_now: datetime | None = None,
    ) -> InterpretedSchedule:
        tz_name = timezone_name or self._default_tz
        tz = ZoneInfo(tz_name)
        now_local = (reference_now or datetime.now(UTC)).astimezone(tz)
        text = " ".join(command.strip().split())
        lower = text.lower()
        tool_name, tool_args, prompt, condition = _infer_action(text)

        schedule_kind: ScheduleKind | None = None
        cron_expr: str | None = None
        interval_seconds: int | None = None
        run_at: datetime | None = None
        ambiguous = False
        reason = ""
        human_desc = ""

        # 1. Interval parsing ("every 5 minutes", "every 2 hours")
        int_m = _INTERVAL_RE.search(text)
        if int_m:
            qty = int(int_m.group(1))
            unit = int_m.group(2).lower()
            mult = 1 if unit.startswith("sec") else (60 if unit.startswith("min") else 3600)
            interval_seconds = max(5, qty * mult)
            schedule_kind = "conditional" if condition else "interval"
            human_desc = f"Every {qty} {unit} ({tz_name})"

        # 2. Weekly ("every Monday at 9 am")
        elif _WEEKLY_RE.search(text):
            wk_m = _WEEKLY_RE.search(text)
            assert wk_m is not None
            dow_key = wk_m.group(1).lower()
            dow = _WEEKDAY_MAP[dow_key]
            hour, minute, has_time = _extract_time_hm(text)
            cron_expr = f"{minute} {hour} * * {dow}"
            schedule_kind = "weekly"
            if not has_time:
                ambiguous = True
                reason = "Time of day omitted; defaulted to 09:00 local time."
            human_desc = f"Weekly on {dow_key.title()} at {hour:02d}:{minute:02d} ({tz_name})"

        # 3. Daily ("every day at 8:30 am", "daily")
        elif "every day" in lower or "daily" in lower:
            hour, minute, has_time = _extract_time_hm(text)
            cron_expr = f"{minute} {hour} * * *"
            schedule_kind = "daily"
            if not has_time:
                ambiguous = True
                reason = "Daily time omitted; defaulted to 09:00 local time."
            human_desc = f"Daily at {hour:02d}:{minute:02d} ({tz_name})"

        # 4. Relative one-time reminder ("in 15 minutes")
        elif _IN_DELTA_RE.search(text):
            dm = _IN_DELTA_RE.search(text)
            assert dm is not None
            qty = int(dm.group(1))
            unit = dm.group(2).lower()
            if unit.startswith("sec"):
                delta = timedelta(seconds=max(5, qty))
            elif unit.startswith("min"):
                delta = timedelta(minutes=qty)
            elif unit.startswith("hour") or unit.startswith("hr"):
                delta = timedelta(hours=qty)
            else:
                delta = timedelta(days=qty)
            run_at = now_local + delta
            schedule_kind = "reminder"
            human_desc = f"One-time at {run_at.strftime('%Y-%m-%d %H:%M:%S %Z')}"

        # 5. Date/tomorrow/today/bare time
        elif (
            _EXPLICIT_DATE_RE.search(text)
            or "tomorrow" in lower
            or "today" in lower
            or _TIME_RE.search(text)
        ):
            hour, minute, has_time = _extract_time_hm(text)
            date_m = _EXPLICIT_DATE_RE.search(text)
            if date_m:
                base_date = datetime.strptime(date_m.group(1), "%Y-%m-%d").date()
                run_at = datetime(
                    base_date.year, base_date.month, base_date.day, hour, minute, tzinfo=tz
                )
                if not has_time:
                    ambiguous = True
                    reason = "Time omitted for target date; defaulted to 09:00 local time."
            elif "tomorrow" in lower:
                target_d = (now_local + timedelta(days=1)).date()
                run_at = datetime(
                    target_d.year, target_d.month, target_d.day, hour, minute, tzinfo=tz
                )
                if not has_time:
                    ambiguous = True
                    reason = "Time omitted for tomorrow; defaulted to 09:00 local time."
            else:
                run_at = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
                if run_at <= now_local:
                    run_at = run_at + timedelta(days=1)
                    ambiguous = True
                    reason = "Specified time already passed today; scheduled for tomorrow."
            schedule_kind = "reminder"
            human_desc = f"One-time at {run_at.strftime('%Y-%m-%d %H:%M %Z')}"

        # 6. Fallback AI interpretation only if deterministic timing failed
        source: Literal["deterministic", "cloud_ai"] = "deterministic"
        if schedule_kind is None and use_ai and self._ai is not None and self._ai.any_configured():
            try:
                ai_resp = await self._ai.complete(
                    AIRequest(
                        system_prompt=(
                            "Convert the scheduling request into JSON with keys: "
                            "schedule_kind (reminder|daily|weekly|interval), cron_expr, "
                            "interval_seconds, run_at_iso, name. Current local time: "
                            f"{now_local.isoformat()} timezone={tz_name}."
                        ),
                        messages=[ChatMessage(role="user", content=text)],
                        json_mode=True,
                        temperature=0.1,
                    )
                )
                parsed = ai_resp.parsed_json if isinstance(ai_resp.parsed_json, dict) else {}
                kind = str(parsed.get("schedule_kind") or "")
                if kind in {"daily", "weekly"} and parsed.get("cron_expr"):
                    ce = str(parsed["cron_expr"])
                    if croniter.is_valid(ce):
                        schedule_kind = kind  # type: ignore[assignment]
                        cron_expr = ce
                        human_desc = f"AI-interpreted {kind}: {ce} ({tz_name})"
                        source = "cloud_ai"
                elif kind == "interval" and parsed.get("interval_seconds"):
                    schedule_kind = "interval"
                    interval_seconds = max(5, int(parsed["interval_seconds"]))
                    human_desc = f"AI-interpreted every {interval_seconds}s ({tz_name})"
                    source = "cloud_ai"
                elif kind == "reminder" and parsed.get("run_at_iso"):
                    dt = datetime.fromisoformat(str(parsed["run_at_iso"]))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)
                    run_at = dt
                    schedule_kind = "reminder"
                    human_desc = f"AI-interpreted reminder at {dt.isoformat()}"
                    source = "cloud_ai"
                ambiguous = True
                reason = "Schedule interpreted by AI; please confirm interpreted times."
            except Exception:
                schedule_kind = None

        if schedule_kind is None:
            raise ValueError(
                f"Could not determine a valid schedule from command: '{command}'. "
                "Try e.g. 'every day at 08:30', 'every 5 minutes', 'every Monday at 9 am', "
                "or 'in 15 minutes'."
            )

        consequential = prompt is not None or any(
            k in lower for k in ("delete", "push", "send", "deploy", "restart", "shutdown")
        )
        if consequential and not reason:
            reason = "Consequential or open-ended prompt schedule requires confirmation."

        previews = _compute_preview_runs(
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            run_at=run_at,
            tz_name=tz_name,
            now_local=now_local,
        )
        short_name = (text[:60] if len(text) <= 60 else text[:57] + "...").strip()
        return InterpretedSchedule(
            name=short_name,
            schedule_kind=schedule_kind,
            timezone=tz_name,
            cron_expr=cron_expr,
            interval_seconds=interval_seconds,
            run_at=run_at,
            tool_name=tool_name,
            tool_args=tool_args,
            prompt=prompt,
            condition=condition,
            notification_policy="on_change" if (condition or tool_name) else "always",
            interpreted_human=human_desc,
            preview_next_runs=previews,
            ambiguous=ambiguous,
            requires_confirmation=ambiguous or consequential,
            clarification_or_reason=reason,
            interpretation_source=source,
        )
