"""FastAPI Route Propagation Service + planning API + dark UI."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .models import LatLon, Route, Task, TaskType
from .options import (
    OPTION_STORE,
    VALID_EMPHASES,
    compare_options,
    create_option_from_session,
    ensure_top_three,
    rerun_option,
    resolve_export_option_id,
    resolve_overview_plan,
)
from .planning import PlanningSession, make_demo_insert_task
from .propagator import propagate
from .region_threats import default_fixture_path
from .suppliers import list_suppliers
from . import __version__

STATIC_DIR = Path(__file__).resolve().parent / "static"
ON_VERCEL = bool(os.environ.get("VERCEL"))

session = PlanningSession()


def _ingest_gulf_eob_on_boot() -> bool:
    """Load bundled fuzzy-reconciler Gulf EOB and run an initial plan cycle.

    Defaults on so Mosul / northern Iraq emitters contribute to the weather
    field locally and on Vercel. Set ``INGEST_GULF_EOB=0`` to keep the four
    hardcoded demo threats only.
    """
    flag = os.environ.get("INGEST_GULF_EOB", "1").strip().lower()
    return flag in {"1", "true", "yes", "on"}


def _bootstrap_gulf_eob() -> dict[str, Any] | None:
    if not _ingest_gulf_eob_on_boot():
        return None
    source = default_fixture_path()
    if not source.is_file():
        return {"error": f"gulf fixture missing: {source}"}
    # Ingest the full bundled Gulf EOB so Mosul / northern Iraq emitters
    # contribute to the weather field instead of stopping at the demo four.
    ingest = session.ingest_region_threats(source, max_threats=32, replace_demo_threats=True)
    plan = session.run_plan_cycle()
    return {
        "source": str(source),
        "ingest": ingest,
        "plan_summary": plan.summary,
    }


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _bootstrap_gulf_eob()
    yield


app = FastAPI(
    title="o-my Mission Plan",
    description=(
        "Iterative mission planning (Gulf War / PSAB launch): allocate ISR/strike "
        "tasks across Kuwait & Iraq via pluggable route suppliers, propagate fuel "
        "feasibility, keep top-three Mission Options (Efficient / Synchronized / "
        "Unexpected-axis), and export GO routes for o-my-sim launch publish."
    ),
    version=__version__,
    lifespan=lifespan,
)


@app.middleware("http")
async def vercel_restore_original_path(request: Request, call_next):
    """Recover the browser path when a stale rewrite collapsed ASGI scope to /api/index."""
    if ON_VERCEL:
        path = request.scope.get("path") or ""
        if path == "/api/index" or path.startswith("/api/index/"):
            original = (
                request.headers.get("x-forwarded-uri")
                or request.headers.get("x-invoke-path")
                or request.headers.get("x-vercel-original-path")
                or request.headers.get("x-matched-path")
            )
            if original:
                raw = original if "://" in original else f"http://local{original}"
                parts = urlsplit(raw)
                new_path = parts.path or "/"
                if new_path != path:
                    request.scope["path"] = new_path
                    request.scope["raw_path"] = new_path.encode("utf-8")
                    if parts.query:
                        request.scope["query_string"] = parts.query.encode("utf-8")
    return await call_next(request)


class InsertTaskRequest(BaseModel):
    aircraft_id: str = Field(..., examples=["FTR-1"])
    task_id: str = Field(default="STK-NEW", examples=["STK-NEW"])
    type: TaskType = TaskType.STRIKE
    lat: float = Field(default=29.60, examples=[29.60])
    lon: float = Field(default=47.65, examples=[47.65])
    priority: int = 3
    label: Optional[str] = "Injected strike (dynamic) — Kuwait north"


class PropagateRequest(BaseModel):
    aircraft_id: str
    route: Route


class ExportRequest(BaseModel):
    include_nogo: bool = False
    write: bool = True
    directory: str = "data/routes"
    option_id: Optional[str] = Field(
        default=None,
        description="Export GO routes from a saved Mission Option (preferred for CONOPS).",
    )


def _export_request(body: Optional[ExportRequest]) -> ExportRequest:
    req = body or ExportRequest()
    if ON_VERCEL and body is None:
        req.write = False
    return req


class CreateOptionRequest(BaseModel):
    label: str = "Mission Option"
    emphasis: Optional[str] = Field(
        default=None,
        examples=["efficient", "synchronized", "unexpected_axis"],
    )
    archetype: Optional[str] = Field(
        default=None,
        examples=["efficient", "synchronized", "maneuver", "surprise", "shock", "attrition"],
    )
    hybrid_tags: Optional[list[str]] = None
    slot: Optional[str] = Field(default=None, examples=["A", "B", "C"])
    supplier_id: Optional[str] = None
    vias: Optional[list[str]] = None
    avoid_fix_ids: Optional[list[str]] = None
    axis_name: Optional[str] = Field(default=None, examples=["northern", "southern", "western"])
    sync_group: str = "wave-1"
    bda_lag_minutes: float = 30.0
    router_input_overrides: Optional[dict[str, Any]] = None


class PlatformOrderRequest(BaseModel):
    order: list[str]
    group_by_type: Optional[bool] = None


class SlotRequest(BaseModel):
    slot: str = Field(..., examples=["A", "B", "C"])


class RerunOptionRequest(BaseModel):
    router_input_overrides: Optional[dict[str, Any]] = None
    as_new: bool = True
    label: Optional[str] = None


class PreferOptionRequest(BaseModel):
    preferred: bool = True


class RegionIngestRequest(BaseModel):
    region: str = "gulf"
    region_file: Optional[str] = None
    sibling: bool = False
    max_threats: int = Field(default=32, ge=1, le=200)
    replace_demo_threats: bool = True
    run_plan: bool = True


class DeviationRequest(BaseModel):
    aircraft_id: str
    lat: float
    lon: float
    active_task_id: str = ""
    planned_task_id: str = ""
    in_mission_retask: bool = False
    mission_plan_id: str = "MSN-GULF-PSAB-01"


class ValidateOobRequest(BaseModel):
    order_of_battle_id: str
    changed_entity_ids: list[str] = Field(default_factory=list)
    mission_plan_id: str = "MSN-GULF-PSAB-01"


@app.get("/api/health")
def health():
    gulf_fixture = default_fixture_path()
    return {
        "status": "ok",
        "service": "o-my-mission-plan",
        "version": __version__,
        "vercel": ON_VERCEL,
        "gulf_eob_bootstrapped": bool(session.fixed_threats),
        "order_of_battle_id": session.order_of_battle_id,
        "gulf_fixture": str(gulf_fixture),
        "gulf_fixture_present": gulf_fixture.is_file(),
        "plan_ready": session.latest is not None,
    }


@app.get("/api/world")
def get_world():
    return session.snapshot()


@app.get("/api/suppliers")
def get_suppliers():
    """List pluggable route suppliers (ROUTE_SUPPLIER)."""
    return {
        "active": session.supplier_id,
        "suppliers": list_suppliers(),
        "router_inputs": session.router_inputs,
    }


@app.post("/api/reset")
def reset_world():
    session.reset()
    OPTION_STORE.clear()
    return {
        "status": "reset",
        "tasks": len(session.tasks),
        "aircraft": len(session.aircraft),
        "options_cleared": True,
    }


@app.post("/api/plan")
def run_plan():
    """Full plan cycle: allocate → supplier route → associate tasks → fuel propagate."""
    return session.run_plan_cycle()


@app.get("/api/plan")
def get_latest_plan():
    if session.latest is None:
        raise HTTPException(status_code=404, detail="No plan yet — POST /api/plan first")
    return session.latest


@app.post("/api/propagate")
def propagate_route(body: PropagateRequest):
    """Propagate fuel for an arbitrary route (Swagger / supplier use)."""
    try:
        from .allocator import aircraft_by_id

        ac = aircraft_by_id(session.aircraft, body.aircraft_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    route, fuel = propagate(body.route.model_copy(deep=True), ac)
    return {"route": route, "fuel": fuel}


@app.post("/api/tasks/insert")
def insert_task(body: InsertTaskRequest):
    """Dynamic task insertion — full re-generate + re-propagate for the aircraft."""
    task = Task(
        id=body.task_id,
        type=body.type,
        location=LatLon(lat=body.lat, lon=body.lon),
        priority=body.priority,
        label=body.label,
    )
    try:
        planned = session.insert_task(body.aircraft_id, task)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    from .uci_messages import TaskCommand, build_task_command_xml

    cmd = TaskCommand(
        command_id=f"CMD-{task.id}",
        task_id=task.id,
        platform_id=body.aircraft_id,
        role=body.type.value,
        target_entity_id=task.id,
        mission_plan_id="MSN-GULF-PSAB-01",
        latitude=body.lat,
        longitude=body.lon,
        reason=body.label or "in-mission task",
        correlation_id="MSN-GULF-PSAB-01",
    )
    payload = planned.model_dump()
    payload["uci"] = {
        "messageType": "TaskCommand",
        "xml": build_task_command_xml(cmd),
        "feedback": {
            "kind": "RETASK",
            "title": f"{body.aircraft_id} retasked in mission",
            "detail": f"{body.type.value} {task.id} accepted — re-propagating route",
        },
    }
    return payload


@app.post("/api/demo/insert-strike")
def demo_insert_strike(aircraft_id: str = "FTR-1"):
    """Convenience: inject a canned strike task and re-assess the aircraft."""
    if session.latest is None:
        session.run_plan_cycle()
    task = make_demo_insert_task(task_id=f"STK-DYN-{len(session.tasks) + 1}")
    try:
        return session.insert_task(aircraft_id, task)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/routes/export")
def export_routes(body: Optional[ExportRequest] = None):
    """
    Export final planned routes for o-my-sim.

    Uses ``option_id`` when provided; otherwise the planner's preferred
    Mission Option; otherwise the latest session plan.
    """
    req = _export_request(body)
    plan = None
    resolved_id = None
    try:
        resolved_id, plan = resolve_export_option_id(req.option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown option: {exc}") from exc
    if plan is None and session.latest is None:
        raise HTTPException(status_code=404, detail="No plan yet — POST /api/plan first")
    try:
        bundle = session.export_routes_for_sim(
            include_nogo=req.include_nogo,
            directory=req.directory,
            write=req.write,
            plan=plan,
        )
        if resolved_id:
            bundle = {
                **bundle,
                "option_id": resolved_id,
                "export_source": "preferred_option"
                if not req.option_id
                else "explicit_option",
            }
        else:
            bundle = {**bundle, "export_source": "session_latest"}
        return bundle
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/routes/export")
def get_exported_routes(include_nogo: bool = False, option_id: Optional[str] = None):
    """Return the export bundle without requiring a prior write (does not write)."""
    plan = None
    resolved_id = None
    try:
        resolved_id, plan = resolve_export_option_id(option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown option: {exc}") from exc
    if plan is None and session.latest is None:
        raise HTTPException(status_code=404, detail="No plan yet — POST /api/plan first")
    bundle = session.export_routes_for_sim(
        include_nogo=include_nogo, write=False, plan=plan
    )
    if resolved_id:
        bundle = {
            **bundle,
            "option_id": resolved_id,
            "export_source": "preferred_option" if not option_id else "explicit_option",
        }
    else:
        bundle = {**bundle, "export_source": "session_latest"}
    return bundle


@app.get("/api/routes/overview")
def routes_overview(option_id: Optional[str] = None):
    """
    Routes screen payload: top metrics, threat impact, debrief-style timelines.

    Uses the preferred Mission Option when set; pass ``option_id`` to override.
    """
    try:
        plan, coa = resolve_overview_plan(session, option_id=option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown option: {exc}") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        from .routes_overview import build_routes_overview

        payload = build_routes_overview(plan, session.aircraft, session.tasks, session.threats)
        if coa:
            payload["coa"] = coa
        return payload
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Mission Options (CONOPS top-three)
# ---------------------------------------------------------------------------


@app.post("/api/options")
def create_option(body: CreateOptionRequest):
    """Create a Mission Option in the contingency pool (optionally pin to a slot)."""
    if body.emphasis is None and body.archetype is None:
        body.emphasis = "efficient"
    if body.emphasis is not None and body.emphasis not in VALID_EMPHASES:
        raise HTTPException(
            status_code=400,
            detail=f"emphasis must be one of {sorted(VALID_EMPHASES)}",
        )
    try:
        opt = create_option_from_session(
            session,
            label=body.label,
            emphasis=body.emphasis,
            archetype=body.archetype,
            hybrid_tags=body.hybrid_tags,
            slot=body.slot,
            supplier_id=body.supplier_id,
            vias=body.vias,
            avoid_fix_ids=body.avoid_fix_ids,
            axis_name=body.axis_name,
            sync_group=body.sync_group,
            bda_lag_minutes=body.bda_lag_minutes,
            router_input_overrides=body.router_input_overrides,
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return opt.to_detail(baseline_distance_nmi=OPTION_STORE.efficient_baseline_distance())


@app.post("/api/options/top-three")
def create_top_three(force: bool = False, supplier_id: Optional[str] = None):
    """Ensure slots A/B/C hold Efficient / Synchronized / Maneuver options."""
    created = ensure_top_three(
        session, force=force, supplier_id=supplier_id or None
    )
    baseline = OPTION_STORE.efficient_baseline_distance()
    return {
        "created": [o.to_list_item(baseline_distance_nmi=baseline) for o in created],
        "slots": OPTION_STORE.slot_map(),
        "pool_size": OPTION_STORE.pool_size(),
        "options": [
            o.to_list_item(baseline_distance_nmi=baseline)
            for o in OPTION_STORE.list_options()
        ],
    }


@app.get("/api/options")
def list_options():
    baseline = OPTION_STORE.efficient_baseline_distance()
    return {
        "slots": OPTION_STORE.slot_map(),
        "pool_size": OPTION_STORE.pool_size(),
        "options": [
            o.to_list_item(baseline_distance_nmi=baseline)
            for o in OPTION_STORE.list_options()
        ],
    }


@app.get("/api/options/compare")
def options_compare(ids: Optional[str] = Query(default=None, description="Comma-separated option ids")):
    """Side-by-side comparison metrics (human-in-the-loop; no auto picker)."""
    id_list = [x.strip() for x in ids.split(",") if x.strip()] if ids else None
    try:
        return compare_options(id_list)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown option: {exc}") from exc


@app.get("/api/options/{option_id}")
def get_option(option_id: str):
    opt = OPTION_STORE.get(option_id)
    if opt is None:
        raise HTTPException(status_code=404, detail=f"Unknown option: {option_id}")
    return opt.to_detail()


@app.post("/api/options/{option_id}/slot")
def pin_option_slot(option_id: str, body: SlotRequest):
    try:
        opt = OPTION_STORE.assign_slot(option_id, body.slot.upper())
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return opt.to_list_item()


@app.post("/api/options/{option_id}/rerun")
def rerun_saved_option(option_id: str, body: Optional[RerunOptionRequest] = None):
    req = body or RerunOptionRequest()
    try:
        opt = rerun_option(
            session,
            option_id,
            router_input_overrides=req.router_input_overrides,
            as_new=req.as_new,
            label=req.label,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return opt.to_detail()


@app.post("/api/options/{option_id}/prefer")
def prefer_option(option_id: str, body: Optional[PreferOptionRequest] = None):
    """Record which option the planner prefers for the next experiment / export."""
    req = body or PreferOptionRequest()
    try:
        if req.preferred:
            opt = OPTION_STORE.set_preferred(option_id)
        else:
            opt = OPTION_STORE.get(option_id)
            if opt is None:
                raise KeyError(option_id)
            opt.preferred = False
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return opt.to_list_item()


@app.post("/api/options/{option_id}/unpin")
def unpin_option(option_id: str):
    """Remove option from A/B/C; remains in contingency pool."""
    try:
        opt = OPTION_STORE.unpin(option_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return opt.to_list_item()


@app.get("/api/options/{option_id}/gaps")
def option_gaps(option_id: str):
    """Rules-only GapReport stub (FORCE-APPROACHES §5)."""
    opt = OPTION_STORE.get(option_id)
    if opt is None:
        raise HTTPException(status_code=404, detail=f"Unknown option: {option_id}")
    pool_arch = [o.archetype for o in OPTION_STORE.list_options()]
    return opt.gap_report(pool_archetypes=pool_arch).model_dump(by_alias=True)


@app.get("/api/archetypes")
def list_archetypes():
    from .archetypes import ARCHETYPE_CATALOG

    return {"archetypes": ARCHETYPE_CATALOG}


@app.get("/api/map/costgrid")
def map_costgrid(
    cell_nmi: float = 45.0,
    cell_style: str = "hex",
    altitude_ft: Optional[float] = None,
    frequency_band: Optional[str] = None,
):
    """Solid cost field from theater threats (display only; pairs with costgrid supplier).

    ``frequency_band`` filters the all-up overlay to one RF band (e.g. S-band).
    Omit or pass ``all`` for the composite field. Bounds expand to enclose each
    threat's jam disc so northern Iraq weather is not clipped.
    """
    from .map_layers import build_hex_costgrid

    style = (cell_style or "hex").lower()
    if style not in ("hex", "square"):
        raise HTTPException(status_code=400, detail="cell_style must be hex or square")
    if cell_nmi < 15 or cell_nmi > 120:
        raise HTTPException(status_code=400, detail="cell_nmi must be between 15 and 120")
    return build_hex_costgrid(
        session.threats,
        cell_nmi=cell_nmi,
        cell_style=style,
        altitude_ft=altitude_ft,
        frequency_band=frequency_band,
    )


@app.get("/api/map/exposure")
def map_exposure(option_id: Optional[str] = None):
    """Per-platform legs that threats 'see' (jam/lethal)."""
    from .map_layers import build_exposure_report

    plan = None
    if option_id:
        opt = OPTION_STORE.get(option_id)
        if opt is None:
            raise HTTPException(status_code=404, detail=f"Unknown option: {option_id}")
        plan = opt.result
    elif session.latest is not None:
        plan = session.latest
    else:
        raise HTTPException(status_code=404, detail="No plan yet")
    return build_exposure_report(
        plan, session.threats, aircraft_order=session.platform_order
    )


@app.get("/api/timeline")
def aligned_timeline(option_id: Optional[str] = None):
    """Multi-platform time-aligned tracks for TOT analysis."""
    from .map_layers import build_aligned_timeline
    from .options import compute_sync_timing

    sync = None
    plan = None
    if option_id:
        opt = OPTION_STORE.get(option_id)
        if opt is None:
            raise HTTPException(status_code=404, detail=f"Unknown option: {option_id}")
        plan = opt.result
        if opt.archetype == "synchronized" or opt.emphasis == "synchronized":
            sync = compute_sync_timing(opt.result, opt.router_inputs)
    elif session.latest is not None:
        plan = session.latest
    else:
        raise HTTPException(status_code=404, detail="No plan yet")
    return build_aligned_timeline(
        plan, aircraft_order=session.platform_order, sync=sync
    )


@app.get("/api/map/positions")
def map_positions(t_min: float = 0.0, option_id: Optional[str] = None):
    """Aircraft positions along routes at mission time t_min (scrub sync)."""
    from .map_layers import position_along_route

    plan = None
    if option_id:
        opt = OPTION_STORE.get(option_id)
        if opt is None:
            raise HTTPException(status_code=404, detail=f"Unknown option: {option_id}")
        plan = opt.result
    elif session.latest is not None:
        plan = session.latest
    else:
        raise HTTPException(status_code=404, detail="No plan yet")
    positions = []
    for p in plan.plans:
        pos = position_along_route(p.route, t_min) if p.route else None
        positions.append(
            {
                "aircraft_id": p.aircraft_id,
                "label": p.label,
                "aircraft_type": p.aircraft_type,
                "status": p.status,
                "position": pos,
            }
        )
    return {"t_min": t_min, "positions": positions}


@app.post("/api/region/ingest")
def ingest_region(body: Optional[RegionIngestRequest] = None):
    """Load fuzzy-reconciler fixed-threat region samples into the planning session."""
    from .region_threats import resolve_region_path

    req = body or RegionIngestRequest()
    source = resolve_region_path(req.region, req.region_file, sibling=req.sibling)
    if not source.exists():
        raise HTTPException(status_code=404, detail=f"region fixture not found: {source}")
    ingested = session.ingest_region_threats(
        source, max_threats=req.max_threats, replace_demo_threats=req.replace_demo_threats
    )
    plan = session.run_plan_cycle() if req.run_plan else None
    return {
        "ingest": ingested,
        "plan": plan.model_dump() if plan is not None else None,
    }


@app.get("/api/uci/export")
def export_uci_plan(mission_plan_id: str = "MSN-GULF-PSAB-01"):
    """UCI 2.5 MissionPlan + sub-plan XML for the shared bus."""
    try:
        xml = session.export_uci_mission_plan(mission_plan_id=mission_plan_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"missionPlanId": mission_plan_id, "xml": xml}


@app.post("/api/uci/validate-oob")
def validate_oob(body: ValidateOobRequest):
    """OOB version bump → MissionPlanValidationCommand. Does not mutate RoutePlan."""
    try:
        return session.validate_against_oob(
            order_of_battle_id=body.order_of_battle_id,
            changed_entity_ids=body.changed_entity_ids,
            mission_plan_id=body.mission_plan_id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/feedback/deviation")
def plan_deviation(body: DeviationRequest):
    """Compare a live position to the planned route (IxDF plan-vs-actual)."""
    from .feedback import attention_item, execution_status
    from .uci_messages import RoutePlan, Waypoint, build_mission_plan_execution_xml

    planned = None
    if session.latest is not None:
        planned = next((p for p in session.latest.plans if p.aircraft_id == body.aircraft_id), None)
    if planned is None or planned.route is None:
        raise HTTPException(status_code=404, detail="No planned route for aircraft — POST /api/plan first")
    route = RoutePlan(
        route_plan_id=f"RP-{body.aircraft_id}",
        platform_id=body.aircraft_id,
        route_name=body.aircraft_id,
        waypoints=[
            Waypoint(wp.location.lat, wp.location.lon, name=wp.name or wp.id) for wp in planned.route.waypoints
        ],
    )
    status = execution_status(
        mission_plan_id=body.mission_plan_id,
        route=route,
        latitude=body.lat,
        longitude=body.lon,
        active_task_id=body.active_task_id,
        planned_task_id=body.planned_task_id,
        in_mission_retask=body.in_mission_retask,
    )
    return {
        "status": {
            "state": status.state,
            "deviationSeverity": status.deviation_severity,
            "crossTrackNm": status.cross_track_nm,
            "detail": status.detail,
            "inMissionRetask": status.in_mission_retask,
        },
        "attention": attention_item(status),
        "xml": build_mission_plan_execution_xml(status),
    }


@app.post("/api/platforms/order")
def set_platform_order(body: PlatformOrderRequest):
    """Persist display order for timeline / map (does not change allocation)."""
    return session.set_platform_order(body.order, group_by_type=body.group_by_type)


@app.get("/api/platforms/order")
def get_platform_order():
    return {
        "platform_order": list(session.platform_order),
        "platform_group_by_type": session.platform_group_by_type,
    }


# ---------------------------------------------------------------------------
# Static UI
# ---------------------------------------------------------------------------

if STATIC_DIR.is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")


@app.get("/")
def ui_index():
    index = STATIC_DIR / "index.html"
    if not index.is_file():
        return {
            "message": "UI not built yet — use /docs for Swagger",
            "docs": "/docs",
        }
    return FileResponse(index)
