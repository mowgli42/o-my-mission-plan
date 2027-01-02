"""Gherkin functional scenarios (tagged @functional) against real planning code."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest_bdd import given, parsers, scenario, then, when

from omy_mission_plan import demo_world
from omy_mission_plan.allocator import allocate
from omy_mission_plan.app import app, session
from omy_mission_plan.export_routes import SCHEMA_ID
from omy_mission_plan.models import AircraftType, TaskType

FEATURE = Path(__file__).resolve().parent.parent / "features" / "o-my-mission-plan.feature"


@scenario(
    str(FEATURE),
    "Simple regional allocation with unallocated feedback",
)
def test_simple_regional_allocation():
    """Allocator covers or reports every task."""


@scenario(str(FEATURE), "Fuel feasibility check via Route Propagation Service")
def test_fuel_feasibility():
    """Propagator sets per-leg fuel and GO/NO-GO."""


@scenario(str(FEATURE), "Final GO routes are exported for o-my-sim")
def test_export_go_routes():
    """Export bundle matches o-my-sim contract."""


@pytest.fixture
def bdd_context():
    return {}


@pytest.fixture(autouse=True)
def _reset_session():
    session.reset()
    yield
    session.reset()


@given("a Gulf War demo world with launch base OEPS (Prince Sultan AB / PSAB)")
def gulf_demo_world(bdd_context):
    bdd_context["launch_base"] = demo_world.LAUNCH_BASE_ID
    assert bdd_context["launch_base"] == "OEPS"
    assert demo_world.SCENARIO_ID == "gulf-war-psab-001"


@given(
    "published airbases, commercial navaids, and fixed mission waypoints in Kuwait / Iraq"
)
def published_fixes(bdd_context):
    bdd_context["airbases"] = demo_world.AIRBASES
    bdd_context["navaids"] = demo_world.NAVAIDS
    bdd_context["mission_waypoints"] = demo_world.MISSION_WAYPOINTS
    assert len(bdd_context["airbases"]) >= 4
    assert len(bdd_context["navaids"]) >= 5
    assert len(bdd_context["mission_waypoints"]) >= 5


@given("2 ISR, 3 fighter, and 2 bomber aircraft all home-based at OEPS")
def aircraft_roster(bdd_context):
    aircraft = demo_world.AIRCRAFT
    bdd_context["aircraft"] = aircraft
    counts = {AircraftType.ISR: 0, AircraftType.FIGHTER: 0, AircraftType.BOMBER: 0}
    for ac in aircraft:
        assert ac.home_base_id == "OEPS"
        counts[ac.type] += 1
    assert counts == {
        AircraftType.ISR: 2,
        AircraftType.FIGHTER: 3,
        AircraftType.BOMBER: 2,
    }


@given("a pool of unassigned ISR and strike tasks across Kuwait and Iraq")
def task_pool(bdd_context):
    tasks = demo_world.TASKS
    bdd_context["tasks"] = tasks
    types = {t.type for t in tasks}
    assert TaskType.ISR in types
    assert TaskType.STRIKE in types
    assert len(tasks) >= 7


@when("the allocator groups tasks by region and assigns them to suitable aircraft")
def run_allocator(bdd_context):
    result = allocate(
        bdd_context["tasks"],
        bdd_context["aircraft"],
        bdd_context["airbases"],
    )
    bdd_context["allocation"] = result


@then("each assigned group is given to a capable aircraft")
def assert_capable_assignments(bdd_context):
    capable = {
        TaskType.ISR: {AircraftType.ISR, AircraftType.FIGHTER},
        TaskType.STRIKE: {AircraftType.FIGHTER, AircraftType.BOMBER},
    }
    tasks_by_id = {t.id: t for t in bdd_context["tasks"]}
    ac_by_id = {a.id: a for a in bdd_context["aircraft"]}
    for ac_id, tids in bdd_context["allocation"].assignments.items():
        if not tids:
            continue
        ac_type = ac_by_id[ac_id].type
        for tid in tids:
            need = capable[tasks_by_id[tid].type]
            assert ac_type in need, f"{ac_id} cannot fly {tid}"


@then("any tasks that could not be allocated are explicitly reported")
def assert_unallocated_reported(bdd_context):
    assigned = {
        tid for tids in bdd_context["allocation"].assignments.values() for tid in tids
    }
    unalloc = set(bdd_context["allocation"].unallocated_task_ids)
    assert assigned.isdisjoint(unalloc)
    all_ids = {t.id for t in bdd_context["tasks"]}
    assert assigned | unalloc == all_ids


@given("an aircraft with an initial route and starting fuel")
def aircraft_with_tasks(bdd_context):
    plan = session.run_plan_cycle()
    bdd_context["plan"] = plan
    active = [p for p in plan.plans if p.assigned_task_ids and p.route]
    assert active, "expected at least one routed aircraft with tasks"
    bdd_context["sample_plan"] = active[0]


@when(
    "the Route Propagation Service computes fuel remaining after each leg using constant burn rate"
)
def fuel_propagation_done(bdd_context):
    sample = bdd_context["sample_plan"]
    assert sample.fuel is not None
    assert sample.route is not None
    assert len(sample.fuel.remaining_after_legs) == len(sample.route.legs)


@then("it reports remaining fuel per leg")
def fuel_per_leg(bdd_context):
    fuel = bdd_context["sample_plan"].fuel
    route = bdd_context["sample_plan"].route
    assert fuel is not None and route is not None
    assert len(fuel.remaining_after_legs) == len(route.legs)
    for leg, rem in zip(route.legs, fuel.remaining_after_legs, strict=True):
        assert leg.fuel_remaining_after == rem


@then(
    parsers.re(
        r"it reports overall feasibility \(GO if end fuel ≥ fixed reserve, otherwise NO-GO / unexecutable\)"
    )
)
def overall_feasibility(bdd_context):
    sample = bdd_context["sample_plan"]
    assert sample.fuel is not None
    assert sample.fuel.feasible == (sample.status == "GO")


@then("unexecutable routes due to fuel constraints are clearly flagged")
def nogo_flagged(bdd_context):
    for plan in bdd_context["plan"].plans:
        if plan.status == "NO-GO":
            assert plan.fuel is not None
            assert plan.fuel.feasible is False
            assert plan.route is not None
            assert plan.route.feasible is False


@given("a completed plan cycle with one or more GO routes")
def completed_go_routes(bdd_context):
    client = TestClient(app)
    r = client.post("/api/plan")
    assert r.status_code == 200
    summary = r.json()["summary"]
    assert summary["go"] >= 1
    bdd_context["client"] = client


@when("the planner exports routes for simulation")
def export_routes(bdd_context):
    client = bdd_context["client"]
    r = client.post("/api/routes/export", json={"include_nogo": False, "write": False})
    assert r.status_code == 200
    bdd_context["export"] = r.json()


@then(parsers.parse("a JSON bundle with schema {schema} is produced"))
def export_schema(bdd_context, schema: str):
    assert bdd_context["export"]["schema"] == schema
    assert schema == SCHEMA_ID


@then("each GO route lists ordered published waypoints starting and ending at OEPS")
def go_routes_oerp(bdd_context):
    for route in bdd_context["export"]["routes"]:
        assert route["status"] == "GO"
        wps = route["waypoints"]
        assert wps[0]["id"] == "OEPS"
        assert wps[-1]["id"] == "OEPS"
        for wp in wps:
            assert not wp["id"].startswith("PROX-")


@then("each route is marked for publish on uci.route when the aircraft launches")
def uci_route_launch(bdd_context):
    for route in bdd_context["export"]["routes"]:
        launch = route["launch"]
        assert launch["publish"] is True
        assert launch["when"] == "on_aircraft_launch"
        assert route["uci_topic"] == "uci.route"