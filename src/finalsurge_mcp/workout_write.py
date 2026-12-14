"""Преобразование полей MCP в формат WorkoutSave веб-клиента Final Surge."""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .shape import ymd

Description = Annotated[str, Field(max_length=3000)]


class PlannedDistance(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Annotated[float, Field(gt=0, allow_inf_nan=False, strict=True)]
    unit: Literal["km", "mi", "m", "yd"]


class WorkoutChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: Description | None = None
    planned_distance: PlannedDistance | None = None
    planned_duration: str | None = None


# WorkoutPlannedCompleted и WorkoutSave используют разные схемы. Сохраняем поля,
# которые веб-форма отправляет при редактировании, без статистики и прочих полей только для чтения.
WORKOUT_FIELDS = (
    "key", "workout_time", "order", "name", "description", "is_race", "race_age_group", "race_place_overall",
    "felt", "effort", "post_workout_notes", "weather_temperature", "weather_humidity", "weather_is_celsius",
    "weather_sunny", "weather_partly_sunny", "weather_cloudy", "weather_lightrain", "weather_rain", "weather_snow",
    "weather_windy", "has_routes", "has_attachments", "location_city", "location_state", "location_name",
    "location_street", "location_country", "has_pain_point_records", "pain_point_records",
)
ACTIVITY_FIELDS = (
    "activity_type_key", "activity_type_name", "activity_type_icon", "activity_sub_type_key", "activity_sub_type_name",
    "equipment_key", "equipment", "route_key", "route", "planned_duration", "planned_amount", "planned_amount_type",
    "duration", "amount", "amount_type", "speed_avg", "speed_max", "speed_type", "temp_avg", "temp_max", "power_avg",
    "power_max", "cadence_avg", "cadence_max", "hr_avg", "hr_max", "rpm_avg", "calories", "pace", "elevation_gain",
    "elevation_gain_type", "elevation_loss", "elevation_loss_type",
)
PACE_TYPES = {"min/mi": "mi", "min/km": "km", "mph": "mp", "kph": "kp", "min/100m": "me",
              "min/100y": "yd", "min/1500m": "mm"}


def workout_date_for_save(value: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Дата тренировки в формате YYYY-MM-DD") from exc
    if value != parsed.isoformat():
        raise ValueError("Дата тренировки в формате YYYY-MM-DD")
    return f"{value}T00:00:00"


def _duration_seconds(duration: str) -> int:
    match = re.fullmatch(r"([0-9]+):([0-5][0-9]):([0-5][0-9])", duration)
    if not match:
        raise ValueError("planned_duration должна быть в формате H:MM:SS")
    hours, minutes, seconds = map(int, match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    if total == 0:
        raise ValueError("planned_duration должна быть больше нуля. Для удаления передайте null.")
    return total


def planned_fields(distance: PlannedDistance | None, duration: str | None) -> dict[str, Any]:
    fields = {}
    if distance is not None:
        fields.update(planned_amount=distance.value, planned_amount_type=distance.unit)
    if duration is not None:
        fields["planned_duration"] = _duration_seconds(duration)
    return fields


def _activity_type(types: list[dict[str, Any]], name: str) -> dict[str, Any]:
    normalized_name = name.strip().casefold()
    matches = [item for item in types if isinstance(item, dict)
               and str(item.get("name") or "").strip().casefold() == normalized_name]
    if len(matches) != 1 or not matches[0].get("key"):
        raise ValueError(f"Вид или подвид спорта {name!r} не найден однозначно. Используйте get_activity_types.")
    return matches[0]


def new_activity(types: list[dict[str, Any]], name: str, subtype: str | None) -> dict[str, Any]:
    sport = _activity_type(types, name)
    activity = {"activity_type_key": sport["key"], "activity_type_name": sport["name"]}
    if "activity_type_icon" in sport:
        activity["activity_type_icon"] = sport["activity_type_icon"]
    if subtype is not None:
        item = _activity_type(sport.get("sub_types") or [], subtype)
        activity.update(activity_sub_type_key=item["key"], activity_sub_type_name=item["name"])
    return activity


def update_fields(changes: WorkoutChanges) -> tuple[dict[str, Any], dict[str, Any]]:
    provided = changes.model_fields_set
    if not provided:
        raise ValueError("Передайте description, planned_distance или planned_duration в changes")
    workout = {"description": changes.description or ""} if "description" in provided else {}
    activity = planned_fields(changes.planned_distance, changes.planned_duration)
    if "planned_distance" in provided and changes.planned_distance is None:
        activity["planned_amount"] = None
    if "planned_duration" in provided and changes.planned_duration is None:
        activity["planned_duration"] = 0
    return workout, activity


def _select(obj: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {field: obj[field] for field in fields if field in obj}


def existing_workout_payload(workout: dict[str, Any]) -> dict[str, Any]:
    activities = workout.get("Activities")
    if not isinstance(activities, list) or len(activities) != 1 or not isinstance(activities[0], dict):
        raise ValueError("WorkoutSave поддерживает одну активность. Эту тренировку нужно изменить в Final Surge.")
    raw_activity = activities[0]
    if not raw_activity.get("activity_type_key"):
        raise ValueError("Final Surge не вернул ключ вида спорта для этой тренировки")
    activity = _select(raw_activity, ACTIVITY_FIELDS)
    for field in ("equipment", "route"):
        item = activity.get(field)
        key = f"{field}_key"
        if isinstance(item, dict) and item.get(key):
            activity[key] = item[key]
    pace_type = raw_activity.get("pace_display_type") or raw_activity.get("pace_type")
    if pace_type:
        pace_type = pace_type.strip()
        activity["pace_type"] = PACE_TYPES.get(pace_type, pace_type)
    for field in ("elevation_gain_type", "elevation_loss_type"):
        if (unit := activity.get(field)) and unit.strip() in ("m", "me"):
            activity[field] = "me"

    day = ymd(workout.get("workout_date"))
    if day is None:
        raise ValueError("Final Surge не вернул дату этой тренировки")
    payload = _select(workout, WORKOUT_FIELDS)
    payload["workout_date"] = workout_date_for_save(day)
    payload["name"] = workout.get("name") or ""
    payload["description"] = workout.get("description") or ""
    postal_code = workout.get("location_postalcode") or workout.get("location_zip")
    if postal_code:
        payload["location_postalcode"] = postal_code
    for field in ("warm_up", "cool_down"):
        if isinstance(sub_activity := workout.get(field), dict):
            payload[field] = _select(sub_activity, ("amount", "amount_type", "duration", "Equipment"))
            equipment = sub_activity.get("Equipment")
            if isinstance(equipment, dict) and equipment.get("equipment_key"):
                payload[field]["equipment_key"] = equipment["equipment_key"]
    payload["Activity"] = activity
    return payload
