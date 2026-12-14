"""MCP-сервер Final Surge: чтение календаря и опциональная запись тренировок.

Переменные окружения:
  FINALSURGE_TOKEN_FILE  файл сессии (по умолчанию /data/token.json), создаётся finalsurge-mcp-login
  FINALSURGE_ENABLE_WRITES=1  регистрирует инструменты записи (по умолчанию отключены)
  MCP_HOST / MCP_PORT    адрес Streamable HTTP (по умолчанию 0.0.0.0:8000, путь /mcp)
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import shape, workout_write
from .client import AuthRequired, FinalSurgeClient, FinalSurgeError, WriteOutcomeUnknown
from .workout_write import Description, PlannedDistance, WorkoutChanges

MAX_RANGE_DAYS = 366
LIST_RANGE_DAYS = 120
MAX_OUTPUT_CHARS = 60_000
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
WRITES_ENABLED = os.getenv("FINALSURGE_ENABLE_WRITES") == "1"

mcp = FastMCP(
    "Final Surge",
    instructions=(
        "Access to the user's Final Surge training calendar. Planned workouts carry the plan "
        "(name, description such as 'Z1-Z2', planned duration/distance); completed ones are synced from the watch "
        "and keep the planned target next to the actual result. "
        "Use list_workouts / get_upcoming_workouts for dates, get_training_summary for volume over weeks/months, "
        "get_workout(workout_key) for laps and running dynamics, get_workout_statistics for time in zones. "
        "Dates are YYYY-MM-DD; durations are h:mm:ss."
        + (
            " Use create_workout to add a planned workout and update_workout to edit its description or planned values. "
            "Use delete_workout to remove a calendar workout by its exact workout_key. "
            "Check the calendar before creating workouts. If a write result is uncertain, inspect the calendar before retrying."
            if WRITES_ENABLED else " The server is in read-only mode."
        )
    ),
    host=os.getenv("MCP_HOST", "0.0.0.0"),
    port=int(os.getenv("MCP_PORT", "8000")),
    stateless_http=True,
    json_response=True,
)

client = FinalSurgeClient(Path(os.getenv("FINALSURGE_TOKEN_FILE", "/data/token.json")))
workout_write_lock = asyncio.Lock()


# ----------------------------------------------------------------------------- helpers

def compact(obj: Any) -> Any:
    """Убирает пустые значения (None, "", [], {}), чтобы не тратить контекст модели."""
    if isinstance(obj, dict):
        out = {k: compact(v) for k, v in obj.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(obj, list):
        return [compact(v) for v in obj if v not in (None, "", [], {})]
    return obj


def dump(obj: Any) -> str:
    text = json.dumps(compact(obj), ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + f"... [обрезано: ответ {len(text)} символов, сузьте запрос]"
    return text


def date_range(start_date: str, end_date: str, max_days: int = MAX_RANGE_DAYS) -> tuple[str, str]:
    try:
        s, e = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except ValueError as exc:
        raise ValueError("Даты в формате YYYY-MM-DD") from exc
    if e < s:
        raise ValueError("end_date раньше start_date")
    if (e - s).days > max_days:
        raise ValueError(f"Диапазон не больше {max_days} дней")
    return s.isoformat(), e.isoformat()


def login_required(error: AuthRequired) -> RuntimeError:
    return RuntimeError(
        f"Final Surge: требуется вход ({error}). Администратору: заново выполнить `finalsurge-mcp-login` в контейнере сервера."
    )


async def call(endpoint: str, params: dict[str, Any] | None = None) -> Any:
    try:
        return await client.get(endpoint, params)
    except AuthRequired as e:
        raise login_required(e) from e
    except FinalSurgeError as e:
        raise RuntimeError(str(e)) from e


async def workout_list(start_date: str, end_date: str, user_key: str, completed_only: bool = False) -> Any:
    return await call(
        "WorkoutList",
        {"scope": "USER", "scopekey": user_key, "startdate": start_date, "enddate": end_date,
         "ishistory": False, "completedonly": completed_only},
    )


async def workout_details(workout_key: str, user_key: str) -> Any:
    return await call("WorkoutPlannedCompleted", {"key": workout_key, "scope": "USER", "scopekey": user_key})


# ----------------------------------------------------------------------------- tools

@mcp.tool(annotations=READ_ONLY)
async def get_profile() -> str:
    """Profile of the Final Surge athlete: name, gender, birthday, weight, location, units."""
    p = await call("Profile", {"user_key": client.user_key}) or {}
    return dump({k: v for k, v in p.items() if not k.endswith("_key")})


@mcp.tool(annotations=READ_ONLY)
async def list_workouts(start_date: str, end_date: str, completed_only: bool = False) -> str:
    """Workouts on the Final Surge calendar between two dates (inclusive): planned and completed.

    Each workout: date, status (Planned/Completed/...), name/description (the plan), and per activity
    the planned target next to the actual result (duration, distance, pace, HR, power, cadence).
    Range up to 120 days; for longer periods use get_training_summary.
    Use workout_key with get_workout for laps and running dynamics.
    """
    s, e = date_range(start_date, end_date, max_days=LIST_RANGE_DAYS)
    data = await workout_list(s, e, client.user_key, completed_only)
    return dump([shape.workout(w) for w in data or []])


@mcp.tool(annotations=READ_ONLY)
async def get_upcoming_workouts(days: int = 7) -> str:
    """Workouts from today for the next N days (default 7, max 60): the plan, plus today's already completed ones."""
    days = max(1, min(days, 60))
    today = date.today()
    data = await workout_list(today.isoformat(), (today + timedelta(days=days)).isoformat(), client.user_key)
    return dump([shape.workout(w) for w in data or []])


@mcp.tool(annotations=READ_ONLY)
async def get_workout(workout_key: str) -> str:
    """One workout in detail: plan vs actual, laps, power details, running dynamics, weather, notes."""
    w = await workout_details(workout_key, client.user_key)
    if not w:
        return "Тренировка не найдена"
    return dump(shape.workout(w, detailed=True))


@mcp.tool(annotations=READ_ONLY)
async def get_workout_structure(workout_key: str) -> str:
    """Structured steps of a planned workout (warm-up, intervals, targets by pace/HR/power, repeats).

    Only for workouts built in the Final Surge workout builder (list_workouts shows structured=true).
    """
    data = await call(
        "WorkoutBuilderGet",
        {"scope": "USER", "scopekey": client.user_key, "workout_key": workout_key, "array": True, "newobject": True},
    )
    if not data:
        return "У этой тренировки нет структурированных шагов — план задан только названием и описанием."
    return dump(data)


@mcp.tool(annotations=READ_ONLY)
async def get_workout_comments(workout_key: str) -> str:
    """Comments on a workout (coach and athlete)."""
    data = await call("WorkoutComment", {"scope": "USER", "scopeKey": client.user_key, "key": workout_key})
    if not data:
        return "Комментариев нет"
    return dump(data)


@mcp.tool(annotations=READ_ONLY)
async def get_workout_statistics(workout_key: str) -> str:
    """Analysis of a completed workout's file: time in HR/pace/power zones and best power for 5s…60min."""
    data = await call(
        "WorkoutStatistics",
        {"key": workout_key, "scope": "USER", "scopekey": client.user_key, "includejson": False, "zonesonly": False},
    )
    out = shape.statistics(data)
    return dump(out) if out else "Статистики нет (тренировка без файла с данными)"


@mcp.tool(annotations=READ_ONLY)
async def get_training_summary(start_date: str, end_date: str, group_by: str = "week") -> str:
    """Training volume for a period: totals by sport (count, duration, distance, calories),
    plus a breakdown by group_by: "week" (default, weeks start on Monday), "month", "day" or "total" (no breakdown).
    Up to 366 days.
    """
    if group_by not in ("week", "month", "day", "total"):
        raise ValueError('group_by: "week", "month", "day" или "total"')
    s, e = date_range(start_date, end_date)
    data = await call("WorkoutHistory", {"userkey": client.user_key, "startdate": s, "enddate": e})
    return dump({"period": f"{s}..{e}", **shape.training_summary(data, group_by)})


@mcp.tool(annotations=READ_ONLY)
async def get_zones() -> str:
    """Athlete's training zones per sport (heart rate / pace / power): threshold, max and zone ranges."""
    return dump(shape.zones(await call("ZoneList", {"user_key": client.user_key})))


@mcp.tool(annotations=READ_ONLY)
async def get_zone_history(start_date: str, end_date: str) -> str:
    """Time spent in each training zone over a period, per sport and zone type (with % of total)."""
    s, e = date_range(start_date, end_date)
    entries = []
    for z in await call("ZoneList", {"user_key": client.user_key}) or []:
        if isinstance(z, dict) and z.get("zone_key"):
            h = await call("ZoneHistory", {"userkey": client.user_key, "zonekey": z["zone_key"], "startdate": s, "enddate": e})
            entries.append((z, h))
    out = shape.zone_history(entries)
    return dump(out) if out else "За период нет данных по зонам"


@mcp.tool(annotations=READ_ONLY)
async def get_calendar_labels(start_date: str, end_date: str) -> str:
    """Calendar labels between dates — races, events, training phases marked on the calendar."""
    s, e = date_range(start_date, end_date)
    data = await call("CalendarLabelList", {"scope": "USER", "scopekey": client.user_key, "startdate": s, "enddate": e})
    return dump(data) if data else "Меток в календаре за период нет"


@mcp.tool(annotations=READ_ONLY)
async def get_athlete_notes() -> str:
    """Athlete notes (subject, text, date)."""
    data = await call("AthleteNoteList", {"user_key": client.user_key})
    return dump(data) if data else "Заметок нет"


@mcp.tool(annotations=READ_ONLY)
async def get_activity_types() -> str:
    """Sports available in the account and their sub-types (e.g. Run: Long Run, Tempo, Intervals)."""
    return dump(shape.activity_types(await call("ActivityTypeList", {"user_key": client.user_key})))


# ----------------------------------------------------------------------------- workout writes

def write_user_key() -> str:
    try:
        return client.user_key
    except AuthRequired as e:
        raise login_required(e) from e


async def unverified_creation(payload: dict[str, Any], user_key: str, status: str, detail: str) -> str:
    day = payload["workout_date"][:10]
    result: dict[str, Any] = {"write_status": status, "date": day, "message": detail}
    try:
        workouts = await workout_list(day, day, user_key)
    except (RuntimeError, httpx.HTTPError):
        result["message"] += " Проверка календаря не удалась. Проверьте его перед повторной записью."
    else:
        if isinstance(workouts, list):
            matches = [
                w["key"] for w in workouts
                if isinstance(w, dict) and w.get("key") and w.get("name") == payload["name"]
            ]
            result["possible_workout_keys"] = matches
        result["message"] += " Сверьте записи в календаре перед повторным созданием."
    # Список возможных совпадений, в том числе пустой, не подтверждает результат POST.
    return json.dumps(result, ensure_ascii=False)


async def save_and_read_workout(payload: dict[str, Any], user_key: str) -> str:
    key = payload.get("key")
    try:
        data = await client.post("WorkoutSave", {"scope": "USER", "scope_key": user_key}, payload)
    except AuthRequired as e:
        raise login_required(e) from e
    except WriteOutcomeUnknown as e:
        if not key:
            return await unverified_creation(payload, user_key, "unknown", str(e))
        return dump({"write_status": "unknown", "workout_key": key,
                     "message": f"{e}. Проверьте get_workout перед повторным обновлением."})
    except FinalSurgeError as e:
        raise RuntimeError(str(e)) from e

    new_key = data.get("new_workout_key") if isinstance(data, dict) else None
    if isinstance(new_key, str) and new_key.strip():
        key = new_key
    if not key:
        return await unverified_creation(payload, user_key, "saved_unverified",
                                         "Final Surge подтвердил запись, но не вернул ключ тренировки.")
    try:
        workout = await workout_details(key, user_key)
    except (RuntimeError, httpx.HTTPError):
        workout = None
    if not isinstance(workout, dict) or workout.get("key") != key:
        return dump({"write_status": "saved_unverified", "workout_key": key,
                     "message": "Final Surge подтвердил запись. Проверьте сохранённые поля через get_workout."})
    return dump({"write_status": "saved", **shape.workout(workout)})


async def create_workout(
    workout_date: str,
    activity_type: str,
    name: str,
    description: Description = "",
    planned_distance: PlannedDistance | None = None,
    planned_duration: str | None = None,
    activity_sub_type: str | None = None,
) -> str:
    """Create a planned workout on the athlete's calendar and return its workout_key and saved values.

    Use YYYY-MM-DD for workout_date and sport/subtype names from get_activity_types. Distance takes a value and
    a unit (km, mi, m, yd). Duration is H:MM:SS. Distance and duration are independently optional.
    An uncertain write may already have created a workout. Inspect the calendar before trying again.
    """
    saved_date = workout_write.workout_date_for_save(workout_date)
    if not name.strip():
        raise ValueError("Укажите название тренировки")
    planned = workout_write.planned_fields(planned_distance, planned_duration)
    user_key = write_user_key()
    types = await call("ActivityTypeList", {"user_key": user_key}) or []
    activity = workout_write.new_activity(types, activity_type, activity_sub_type)
    return await save_and_read_workout({
        "workout_date": saved_date,
        "name": name.strip(),
        "description": description,
        "is_race": False,
        "Activity": {**activity, **planned},
    }, user_key)


async def update_workout(workout_key: str, changes: WorkoutChanges) -> str:
    """Edit a calendar workout's description, planned distance or planned duration and return saved values.

    Get the workout_key from list_workouts. Send only fields to change inside changes. Explicit null clears a
    field. Distance takes a value and a unit (km, mi, m, yd). Duration is H:MM:SS. Applies to single-activity
    workouts, including the planned fields of a completed workout.
    """
    if not workout_key.strip():
        raise ValueError("Укажите workout_key из list_workouts")
    workout_changes, activity_changes = workout_write.update_fields(changes)
    user_key = write_user_key()
    # Не даём двум правкам через этот процесс прочитать один снимок и затереть изменения друг друга.
    async with workout_write_lock:
        current = await workout_details(workout_key, user_key)
        if not isinstance(current, dict) or current.get("key") != workout_key:
            raise ValueError("Тренировка не найдена в календаре пользователя")
        payload = workout_write.existing_workout_payload(current)
        payload.update(workout_changes)
        payload["Activity"].update(activity_changes)
        return await save_and_read_workout(payload, user_key)


async def delete_workout(workout_key: str) -> str:
    """Delete one calendar workout by its exact workout_key from list_workouts.

    Deleting a completed workout also removes its recorded results from the calendar. Call this only when
    the user requested deletion of the identified workout. If the result is uncertain, inspect the calendar.
    """
    if not workout_key.strip():
        raise ValueError("Укажите workout_key из list_workouts")
    user_key = write_user_key()
    async with workout_write_lock:
        try:
            await client.delete_workout(workout_key, user_key)
        except AuthRequired as e:
            raise login_required(e) from e
        except WriteOutcomeUnknown as e:
            return dump({"write_status": "unknown", "workout_key": workout_key,
                         "message": f"{e}. Проверьте календарь перед повторным удалением."})
        except FinalSurgeError as e:
            raise RuntimeError(str(e)) from e
    return dump({"write_status": "deleted", "workout_key": workout_key})


if WRITES_ENABLED:
    mcp.add_tool(create_workout, annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True,
    ))
    mcp.add_tool(update_workout, annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True,
    ))
    mcp.add_tool(delete_workout, annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True,
    ))


# ----------------------------------------------------------------------------- http

@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    # жив процесс и есть токен; сам Final Surge не дёргаем, чтобы не ловить rate limit
    try:
        client.session
        return JSONResponse({"status": "ok", "auth": True})
    except AuthRequired:
        return JSONResponse({"status": "ok", "auth": False})


def main() -> None:
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
