import json

import httpx
import pytest
from pydantic import ValidationError

from finalsurge_mcp import server
from finalsurge_mcp.client import FinalSurgeClient, Session
from finalsurge_mcp.workout_write import PlannedDistance, WorkoutChanges

DAY = "2026-12-19"
ACTIVITY_TYPE = {"key": "run", "name": "Run", "activity_type_icon": 3,
                 "sub_types": [{"key": "easy", "name": "Easy"}]}


def api_response(data):
    return httpx.Response(200, json={"success": True, "error_number": 0, "data": data})


@pytest.fixture
async def use_transport(tmp_path, monkeypatch):
    path = tmp_path / "token.json"
    Session("T", "U", 1.0).save(path)
    clients = []

    def install(handler):
        def authenticated_handler(request):
            assert request.headers["Authorization"] == "Bearer T"
            return handler(request)

        client = FinalSurgeClient(path, transport=httpx.MockTransport(authenticated_handler))
        clients.append(client)
        monkeypatch.setattr(server, "client", client)

    yield install
    for client in clients:
        await client.aclose()


async def test_create_workout_posts_planned_values_and_reads_saved_key(use_transport):
    requests = []
    activity = {"activity_type_key": "run", "activity_type_name": "Run", "activity_type_icon": 3,
                "activity_sub_type_key": "easy", "activity_sub_type_name": "Easy", "planned_duration": 3000,
                "planned_amount": 8.5, "planned_amount_type": "km"}

    def handle(request):
        endpoint = request.url.path.removeprefix("/api/")
        requests.append((request.method, endpoint))
        if endpoint == "ActivityTypeList":
            assert dict(request.url.params) == {"user_key": "U"}
            return api_response([ACTIVITY_TYPE])
        if endpoint == "WorkoutSave":
            assert dict(request.url.params) == {"scope": "USER", "scope_key": "U"}
            assert json.loads(request.content) == {
                "workout_date": f"{DAY}T00:00:00", "name": "Easy run", "description": "Z2\nFlat route",
                "is_race": False, "Activity": activity,
            }
            return httpx.Response(200, json={"success": True, "error_number": 0, "new_workout_key": "new"})
        assert dict(request.url.params) == {"scope": "USER", "scopekey": "U", "key": "new"}
        return api_response({"key": "new", "workout_date": DAY, "name": "Easy run", "Activities": [activity]})

    use_transport(handle)
    arguments = {"workout_date": DAY, "activity_type": " run ", "name": "Easy run", "description": "Z2\nFlat route",
                 "planned_distance": {"value": 8.5, "unit": "km"}, "planned_duration": "0:50:00",
                 "activity_sub_type": "easy"}
    if server.WRITES_ENABLED:
        _, response = await server.mcp.call_tool("create_workout", arguments)
        result = json.loads(response["result"])
    else:
        arguments["planned_distance"] = PlannedDistance(**arguments["planned_distance"])
        result = json.loads(await server.create_workout(**arguments))
    assert requests == [("GET", "ActivityTypeList"), ("POST", "WorkoutSave"), ("GET", "WorkoutPlannedCompleted")]
    assert result["write_status"] == "saved" and result["workout_key"] == "new"
    assert result["activities"][0]["planned"] == {"duration": "50:00", "distance": "8.5 km"}


@pytest.mark.parametrize("changes, expected_workout, expected_activity", [
    ({"description": "New description"}, {"description": "New description"}, {}),
    ({"planned_duration": "1:15:00", "planned_distance": {"value": 5, "unit": "mi"}},
     {}, {"planned_duration": 4500, "planned_amount": 5, "planned_amount_type": "mi"}),
    ({"description": None, "planned_duration": None, "planned_distance": None},
     {"description": ""}, {"planned_duration": 0, "planned_amount": None}),
])
async def test_update_preserves_other_fields_in_completed_workout(use_transport, changes, expected_workout,
                                                                  expected_activity):
    activity = {"activity_type_key": "run", "activity_type_name": "Run", "activity_sub_type_key": "easy",
                "planned_duration": 3600, "planned_amount": 10.0, "planned_amount_type": "km",
                "duration": 3500, "amount": 10.2, "amount_type": "km", "hr_avg": 151,
                "pace": 5.7, "pace_display_type": "min/km", "Laps": [{"number": 1}]}
    workout = {"key": "done", "workout_date": f"{DAY}T00:00:00", "name": "Long run", "description": "Before",
               "workout_time": "07:15:00", "post_workout_notes": "Good", "has_structured_workout": True,
               "location_zip": "123456", "has_attachments": True, "workout_status_text": "Completed",
               "warm_up": {"duration": 600}, "Activities": [activity]}
    requests = []

    def handle(request):
        requests.append(request.method)
        if request.method == "POST":
            assert request.url.path == "/api/WorkoutSave"
            assert dict(request.url.params) == {"scope": "USER", "scope_key": "U"}
            payload = json.loads(request.content)
            assert payload["Activity"] == {
                **{k: v for k, v in activity.items() if k not in {"Laps", "pace_display_type"}},
                "pace_type": "km", **expected_activity,
            }
            assert {k: v for k, v in payload.items() if k != "Activity"} == {
                "key": "done", "name": "Long run", "description": "Before", "post_workout_notes": "Good",
                "location_postalcode": "123456", "has_attachments": True, "warm_up": {"duration": 600},
                "workout_date": f"{DAY}T00:00:00", "workout_time": "07:15:00", **expected_workout,
            }
            workout.update(expected_workout)
            activity.update(expected_activity)
            return api_response({})
        assert request.url.path == "/api/WorkoutPlannedCompleted"
        assert request.url.params["key"] == "done"
        return api_response(workout)

    use_transport(handle)
    if server.WRITES_ENABLED:
        _, response = await server.mcp.call_tool("update_workout", {"workout_key": "done", "changes": changes})
        result = json.loads(response["result"])
    else:
        result = json.loads(await server.update_workout("done", WorkoutChanges(**changes)))
    assert requests == ["GET", "POST", "GET"]
    assert result["write_status"] == "saved"
    assert result["status"] == "Completed" and result["structured"] is True
    assert result["activities"][0]["actual"] == {"duration": "58:20", "distance": "10.2 km", "hr_avg": 151}


@pytest.mark.parametrize("workout", [None, {"key": "target", "Activities": [{}, {}]}])
async def test_update_refuses_missing_and_multiactivity_workouts(use_transport, workout):
    def handle(request):
        assert request.method == "GET"
        return api_response(workout)

    use_transport(handle)
    with pytest.raises(ValueError, match="не найдена|одну активность"):
        await server.update_workout("target", WorkoutChanges(description="Changed"))


@pytest.mark.parametrize("response", ["timeout", "no_key"])
async def test_uncertain_create_checks_calendar_without_retrying(use_transport, response):
    requests = []

    def handle(request):
        endpoint = request.url.path.removeprefix("/api/")
        requests.append(endpoint)
        if endpoint == "ActivityTypeList":
            return api_response([ACTIVITY_TYPE])
        if endpoint == "WorkoutSave":
            if response == "timeout":
                raise httpx.ReadTimeout("no reply", request=request)
            return api_response({})
        assert endpoint == "WorkoutList"
        assert request.url.params["startdate"] == request.url.params["enddate"] == DAY
        return api_response([{"key": "candidate", "name": "Intervals"}, {"key": "other", "name": "Recovery"}])

    use_transport(handle)
    result = json.loads(await server.create_workout(DAY, "Run", "Intervals"))
    assert result["write_status"] == ("unknown" if response == "timeout" else "saved_unverified")
    assert result["possible_workout_keys"] == ["candidate"]
    assert requests == ["ActivityTypeList", "WorkoutSave", "WorkoutList"]


async def test_create_reports_saved_key_when_readback_fails(use_transport):
    def handle(request):
        if request.url.path == "/api/ActivityTypeList":
            return api_response([ACTIVITY_TYPE])
        if request.method == "POST":
            assert request.url.path == "/api/WorkoutSave"
            return api_response({"new_workout_key": "created"})
        return httpx.Response(503)

    use_transport(handle)
    result = json.loads(await server.create_workout(DAY, "Run", "Recovery"))
    assert (result["write_status"], result["workout_key"]) == ("saved_unverified", "created")


async def test_rejected_write_reports_api_error(use_transport):
    def handle(request):
        if request.url.path == "/api/ActivityTypeList":
            return api_response([ACTIVITY_TYPE])
        assert request.method == "POST"
        return httpx.Response(200, json={"success": False, "error_description": "Invalid values"})

    use_transport(handle)
    with pytest.raises(RuntimeError, match="Invalid values"):
        await server.create_workout(DAY, "Run", "Intervals")


async def test_invalid_workout_changes_are_rejected_before_io(use_transport):
    use_transport(lambda _: pytest.fail("Validation must run before API requests"))
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await server.create_workout("20261219", "Run", "Easy run")
    with pytest.raises(ValueError, match="changes"):
        await server.update_workout("target", WorkoutChanges())
    with pytest.raises(ValueError, match="H:MM:SS"):
        await server.update_workout("target", WorkoutChanges(planned_duration="1:75:00"))
    with pytest.raises(ValidationError):
        WorkoutChanges(planned_distance={"value": 0, "unit": "km"})
    with pytest.raises(ValidationError):
        WorkoutChanges.model_validate({"duration": "0:30:00"})


async def test_delete_uses_exact_workout_key_and_requires_api_success(use_transport):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/api/WorkoutDelete"
        assert dict(request.url.params) == {"scope": "USER", "scopekey": "U", "workout_key": "target"}
        return api_response(None)

    use_transport(handle)
    if server.WRITES_ENABLED:
        _, response = await server.mcp.call_tool("delete_workout", {"workout_key": "target"})
        result = json.loads(response["result"])
    else:
        result = json.loads(await server.delete_workout("target"))
    assert result == {"write_status": "deleted", "workout_key": "target"}
    assert len(requests) == 1


@pytest.mark.parametrize("response", ["timeout", "missing_success"])
async def test_uncertain_delete_reports_unknown_without_retrying(use_transport, response):
    requests = []

    def handle(request):
        requests.append(request)
        if response == "timeout":
            raise httpx.ReadTimeout("no reply", request=request)
        return httpx.Response(200, json={"data": None})

    use_transport(handle)
    result = json.loads(await server.delete_workout("target"))
    assert (result["write_status"], result["workout_key"]) == ("unknown", "target")
    assert len(requests) == 1


async def test_rejected_delete_reports_api_error(use_transport):
    def handle(request):
        assert request.url.path == "/api/WorkoutDelete"
        return httpx.Response(200, json={"success": False, "error_description": "Workout not found"})

    use_transport(handle)
    with pytest.raises(RuntimeError, match="Workout not found"):
        await server.delete_workout("target")


async def test_delete_rejects_empty_key_before_io(use_transport):
    use_transport(lambda _: pytest.fail("Validation must run before API requests"))
    with pytest.raises(ValueError, match="workout_key"):
        await server.delete_workout(" ")
