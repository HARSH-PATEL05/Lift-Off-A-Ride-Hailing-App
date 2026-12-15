"""
Route Matching Service for LiftOff.

Implements spatial corridor matching between traveller routes and host community rides.
Features:
- Step A: Database candidate pre-filtering (status, seats, vehicle, preferences, time window).
- Step B: PostGIS coarse spatial filtering on metre-based geography using spatial indexes.
- Step C & D: Direction constraint validation (loc_pickup < loc_drop) and host sub-route extraction.
- Step E: Traveller route sampling (500m step) and corridor coverage calculation (300m buffer).
- Step F: Composite match scoring (route match % + pickup/drop curb proximity) and ranking.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Sequence

from geoalchemy2 import Geography
from geoalchemy2.shape import to_shape
from shapely import from_wkb
from shapely.geometry import LineString, Point
from shapely.ops import substring
from sqlalchemy import cast, func, select
from sqlalchemy.orm import Session, selectinload

from app.db.models.ride import Ride
from app.db.models.user import User
from app.db.models.vehicle import Vehicle
from app.db.schemas.ride import GeoPoint, RideMatchRequest, RouteMatchFilters
from app.services.geo_service import _validate_point


# ═════════════════════════════════════════════════════════════════════════════
# CONFIGURABLE CONSTANTS
# ═════════════════════════════════════════════════════════════════════════════

DEFAULT_PICKUP_TOLERANCE_METERS: float = 1000.0    # 1 km max walk/pickup distance
DEFAULT_DROPOFF_TOLERANCE_METERS: float = 1000.0   # 1 km max drop-off distance
DEFAULT_SAMPLE_INTERVAL_METERS: float = 500.0     # sampling step along traveller route
DEFAULT_CORRIDOR_TOLERANCE_METERS: float = 300.0  # corridor buffer for matching points
EARTH_RADIUS_METERS: float = 6371000.0


# ═════════════════════════════════════════════════════════════════════════════
# DATA STRUCTURES
# ═════════════════════════════════════════════════════════════════════════════


@dataclass
class RideMatchResult:
    """
    Holds a candidate ride along with its calculated matching metrics.
    """

    ride: Ride
    route_match_percentage: float
    match_score: float
    pickup_distance_meters: float
    dropoff_distance_meters: float
    matched_sample_points: int
    total_sample_points: int


# ═════════════════════════════════════════════════════════════════════════════
# COORDINATE PROJECTION & METRIC HELPERS
# ═════════════════════════════════════════════════════════════════════════════


def _as_utc(value: datetime) -> datetime:
    """
    Ensure datetime is timezone-aware in UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_local_metric(
    lng: float,
    lat: float,
    origin_lng: float,
    origin_lat: float,
) -> tuple[float, float]:
    """
    Project (longitude, latitude) in degrees into local Cartesian (x, y) coordinates
    in meters using an equirectangular metric projection centered at (origin_lng, origin_lat).
    """
    lat_rad = math.radians(origin_lat)
    scale_x = EARTH_RADIUS_METERS * math.cos(lat_rad) * (math.pi / 180.0)
    scale_y = EARTH_RADIUS_METERS * (math.pi / 180.0)

    x = (lng - origin_lng) * scale_x
    y = (lat - origin_lat) * scale_y
    return x, y


def to_geographic(
    x: float,
    y: float,
    origin_lng: float,
    origin_lat: float,
) -> tuple[float, float]:
    """
    Inverse projection: convert local Cartesian (x, y) in meters back to (longitude, latitude).
    """
    lat_rad = math.radians(origin_lat)
    scale_x = EARTH_RADIUS_METERS * math.cos(lat_rad) * (math.pi / 180.0)
    scale_y = EARTH_RADIUS_METERS * (math.pi / 180.0)

    lng = origin_lng + (x / scale_x)
    lat = origin_lat + (y / scale_y)
    return lng, lat


def haversine_distance(
    lng1: float,
    lat1: float,
    lng2: float,
    lat2: float,
) -> float:
    """
    Calculate the great-circle distance between two geographic points in meters.
    """
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_METERS * c


# ═════════════════════════════════════════════════════════════════════════════
# TRAVELLER ROUTE SAMPLING (Step E)
# ═════════════════════════════════════════════════════════════════════════════


def sample_traveller_route(
    traveller_line_m: LineString,
    interval_meters: float = DEFAULT_SAMPLE_INTERVAL_METERS,
) -> list[Point]:
    """
    Generate sample points along a traveller's route LineString (in meters).

    - Spaced every interval_meters (default 500m).
    - For short routes (< 500m), samples at least origin, midpoint, and destination.
    - Always ensures origin and destination endpoints are included.
    """
    total_length = traveller_line_m.length
    if total_length <= 0.0:
        return [traveller_line_m.interpolate(0.0)]

    # Short route edge case: < interval_meters (e.g. < 500m)
    if total_length < interval_meters:
        return [
            traveller_line_m.interpolate(0.0),
            traveller_line_m.interpolate(total_length / 2.0),
            traveller_line_m.interpolate(total_length),
        ]

    samples: list[Point] = []
    d = 0.0
    while d < total_length:
        samples.append(traveller_line_m.interpolate(d))
        d += interval_meters

    # Ensure destination endpoint is covered if not already placed within 1 meter
    dest_pt = traveller_line_m.interpolate(total_length)
    if not samples or samples[-1].distance(dest_pt) > 1.0:
        samples.append(dest_pt)

    return samples


# ═════════════════════════════════════════════════════════════════════════════
# SCORING (Step F)
# ═════════════════════════════════════════════════════════════════════════════


def calculate_match_scores(
    route_match_percentage: float,
    pickup_dist: float,
    drop_dist: float,
    pickup_tolerance: float = DEFAULT_PICKUP_TOLERANCE_METERS,
    drop_tolerance: float = DEFAULT_DROPOFF_TOLERANCE_METERS,
) -> tuple[float, float, float]:
    """
    Calculate normalized scores (0 to 100):
    pickup_score = max(0, 100 * (1 - pickup_dist / pickup_tolerance))
    drop_score   = max(0, 100 * (1 - drop_dist / drop_tolerance))
    match_score  = 0.60 * route_match_percentage + 0.20 * pickup_score + 0.20 * drop_score

    Returns:
        (pickup_score, drop_score, match_score)
    """
    pickup_score = max(0.0, 100.0 * (1.0 - (pickup_dist / max(pickup_tolerance, 1.0))))
    drop_score = max(0.0, 100.0 * (1.0 - (drop_dist / max(drop_tolerance, 1.0))))

    match_score = (
        0.60 * route_match_percentage
        + 0.20 * pickup_score
        + 0.20 * drop_score
    )

    return (
        round(pickup_score, 2),
        round(drop_score, 2),
        round(match_score, 2),
    )


# ═════════════════════════════════════════════════════════════════════════════
# CORE GEOMETRIC MATCHING EVALUATOR
# ═════════════════════════════════════════════════════════════════════════════


def evaluate_ride_match(
    ride: Ride,
    traveller_source: GeoPoint,
    traveller_destination: GeoPoint,
    traveller_coords: Sequence[GeoPoint],
    min_match_percentage: float = 50.0,
    pickup_tolerance: float = DEFAULT_PICKUP_TOLERANCE_METERS,
    drop_tolerance: float = DEFAULT_DROPOFF_TOLERANCE_METERS,
    corridor_tolerance: float = DEFAULT_CORRIDOR_TOLERANCE_METERS,
    sample_interval: float = DEFAULT_SAMPLE_INTERVAL_METERS,
    host_subroute_geom: Optional[LineString] = None,
    pickup_dist_override: Optional[float] = None,
    drop_dist_override: Optional[float] = None,
) -> Optional[RideMatchResult]:
    """
    Evaluates whether a candidate Ride matches the traveller route and computes
    coverage percentage and composite score.

    Parameters:
        ride: The candidate Ride ORM instance.
        traveller_source: Traveller pickup location.
        traveller_destination: Traveller drop-off location.
        traveller_coords: Decoded route points of traveller.
        min_match_percentage: Minimum acceptable route match % (default 50.0).
        host_subroute_geom: Precomputed subroute geometry from PostGIS (optional).
        pickup_dist_override: Precomputed pickup distance from PostGIS (optional).
        drop_dist_override: Precomputed drop distance from PostGIS (optional).

    Returns:
        RideMatchResult if the ride qualifies, or None if disqualified.
    """
    origin_lng = float(traveller_source.longitude)
    origin_lat = float(traveller_source.latitude)

    # ── 1. Host LineString ──────────────────────────────────────────────────
    if ride.route_geometry is None:
        return None

    try:
        host_shape = to_shape(ride.route_geometry)
        if host_shape.is_empty:
            return None
    except Exception:
        return None

    # Project host coordinates into local metric coordinates
    host_metric_coords = [
        to_local_metric(lng, lat, origin_lng, origin_lat)
        for lng, lat in host_shape.coords
    ]
    if len(host_metric_coords) < 2:
        return None
    host_line_m = LineString(host_metric_coords)

    # ── 2. Traveller Pickup & Dropoff in Metric Space ────────────────────────
    pickup_x, pickup_y = to_local_metric(
        float(traveller_source.longitude),
        float(traveller_source.latitude),
        origin_lng,
        origin_lat,
    )
    drop_x, drop_y = to_local_metric(
        float(traveller_destination.longitude),
        float(traveller_destination.latitude),
        origin_lng,
        origin_lat,
    )

    pickup_pt_m = Point(pickup_x, pickup_y)
    drop_pt_m = Point(drop_x, drop_y)

    # ── 3. Exact Pickup & Drop Distances to Host Line ───────────────────────
    if pickup_dist_override is not None:
        pickup_dist = pickup_dist_override
    else:
        pickup_dist = host_line_m.distance(pickup_pt_m)

    if drop_dist_override is not None:
        drop_dist = drop_dist_override
    else:
        drop_dist = host_line_m.distance(drop_pt_m)

    # Coarse tolerance check
    if pickup_dist > pickup_tolerance or drop_dist > drop_tolerance:
        return None

    # ── 4. Direction & Sub-Route Leg Check (Step C & D) ──────────────────────
    loc_pickup = host_line_m.project(pickup_pt_m, normalized=True)
    loc_drop = host_line_m.project(drop_pt_m, normalized=True)

    # Reverse direction constraint: pickup must be before drop along host line
    if loc_pickup >= loc_drop:
        return None

    # Subroute extraction
    if host_subroute_geom is not None and not host_subroute_geom.is_empty:
        subroute_metric_coords = [
            to_local_metric(lng, lat, origin_lng, origin_lat)
            for lng, lat in host_subroute_geom.coords
        ]
        host_subroute_m = LineString(subroute_metric_coords)
    else:
        host_subroute_m = substring(
            host_line_m,
            loc_pickup,
            loc_drop,
            normalized=True,
        )

    if host_subroute_m.is_empty:
        return None

    # ── 5. Traveller Route Sampling (Step E) ─────────────────────────────────
    traveller_metric_coords = [
        to_local_metric(float(pt.longitude), float(pt.latitude), origin_lng, origin_lat)
        for pt in traveller_coords
    ]
    if len(traveller_metric_coords) < 2:
        return None
    traveller_line_m = LineString(traveller_metric_coords)

    sample_points = sample_traveller_route(
        traveller_line_m,
        interval_meters=sample_interval,
    )
    total_sample_points = len(sample_points)
    if total_sample_points == 0:
        return None

    # ── 6. Corridor Matching Check ───────────────────────────────────────────
    matched_sample_points = sum(
        1
        for pt in sample_points
        if host_subroute_m.distance(pt) <= corridor_tolerance
    )

    route_match_percentage = (matched_sample_points / total_sample_points) * 100.0

    if route_match_percentage < min_match_percentage:
        return None

    # ── 7. Composite Match Scoring (Step F) ──────────────────────────────────
    _, _, match_score = calculate_match_scores(
        route_match_percentage=route_match_percentage,
        pickup_dist=pickup_dist,
        drop_dist=drop_dist,
        pickup_tolerance=pickup_tolerance,
        drop_tolerance=drop_tolerance,
    )

    return RideMatchResult(
        ride=ride,
        route_match_percentage=round(route_match_percentage, 2),
        match_score=round(match_score, 2),
        pickup_distance_meters=round(pickup_dist, 2),
        dropoff_distance_meters=round(drop_dist, 2),
        matched_sample_points=matched_sample_points,
        total_sample_points=total_sample_points,
    )


# ═════════════════════════════════════════════════════════════════════════════
# DATABASE QUERY & MATCHING ORCHESTRATOR
# ═════════════════════════════════════════════════════════════════════════════


def find_matching_rides(
    db: Session,
    request: RideMatchRequest,
    current_user: Optional[User] = None,
) -> list[RideMatchResult]:
    """
    Finds and ranks community rides matching a traveller route.

    Execution Pipeline:
    1. Step A: DB Candidate Filtering (status != cancelled, seats, vehicle, features, departure window).
    2. Step B: PostGIS Spatial Coarse Filter (ST_DWithin on metre-based geography using functional GiST index).
    3. Step C & D: Direction constraint (loc_pickup < loc_drop) and host sub-route extraction.
    4. Step E: Traveller route 500m sampling & corridor coverage calculation (300m buffer).
    5. Step F: Composite match scoring, ranking, and pagination.
    """
    filters: RouteMatchFilters = request.filters
    source = request.source
    destination = request.destination

    # Check if database supports PostgreSQL / PostGIS
    bind = db.get_bind()
    is_postgres = bind is not None and bind.dialect.name == "postgresql"

    candidates: list[RideMatchResult] = []

    if is_postgres:
        # ─── PostGIS Optimized Branch ─────────────────────────────────────────
        pickup_geom = func.ST_SetSRID(
            func.ST_MakePoint(source.longitude, source.latitude),
            4326,
        )
        drop_geom = func.ST_SetSRID(
            func.ST_MakePoint(destination.longitude, destination.latitude),
            4326,
        )

        pickup_geog = cast(pickup_geom, Geography)
        drop_geog = cast(drop_geom, Geography)
        route_geog = cast(Ride.route_geometry, Geography)

        loc_pickup_expr = func.ST_LineLocatePoint(Ride.route_geometry, pickup_geom)
        loc_drop_expr = func.ST_LineLocatePoint(Ride.route_geometry, drop_geom)
        pickup_dist_expr = func.ST_Distance(route_geog, pickup_geog)
        drop_dist_expr = func.ST_Distance(route_geog, drop_geog)
        subroute_wkb_expr = func.ST_AsBinary(
            func.ST_LineSubstring(Ride.route_geometry, loc_pickup_expr, loc_drop_expr)
        )

        stmt = (
            select(
                Ride,
                loc_pickup_expr.label("loc_pickup"),
                loc_drop_expr.label("loc_drop"),
                pickup_dist_expr.label("pickup_dist"),
                drop_dist_expr.label("drop_dist"),
                subroute_wkb_expr.label("subroute_wkb"),
            )
            .options(
                selectinload(Ride.host).selectinload(User.host_stat),
                selectinload(Ride.vehicle),
                selectinload(Ride.stops),
                selectinload(Ride.route_legs),
            )
        )

        # ── Step A: Basic SQL Filtering (DB-Side) ───────────────────────────
        stmt = stmt.where(Ride.status.notin_(["cancelled", "completed"]))
        stmt = stmt.where(Ride.available_seats >= filters.min_seats)

        if filters.exclude_own_rides and current_user is not None:
            stmt = stmt.where(Ride.host_user_id != current_user.id)

        if filters.vehicle_category:
            stmt = stmt.where(
                Ride.vehicle.has(Vehicle.vehicle_category == filters.vehicle_category)
            )

        if filters.vehicle_subtype:
            stmt = stmt.where(
                Ride.vehicle.has(Vehicle.vehicle_subtype == filters.vehicle_subtype)
            )

        if filters.women_only:
            stmt = stmt.where(Ride.is_women_only.is_(True))

        if filters.flexible_pickup:
            stmt = stmt.where(Ride.flexible_pickup.is_(True))

        if filters.allow_luggage:
            stmt = stmt.where(Ride.allow_luggage.is_(True))

        if filters.allow_pets:
            stmt = stmt.where(Ride.allow_pets.is_(True))

        if filters.allow_music:
            stmt = stmt.where(Ride.allow_music.is_(True))

        if filters.ac:
            stmt = stmt.where(Ride.is_ac.is_(True))

        if filters.departure_from:
            stmt = stmt.where(Ride.departure_time >= _as_utc(filters.departure_from))

        if filters.departure_to:
            stmt = stmt.where(Ride.departure_time <= _as_utc(filters.departure_to))

        # ── Step B & C: PostGIS Spatial Coarse Filter ───────────────────────
        stmt = stmt.where(
            func.ST_DWithin(route_geog, pickup_geog, DEFAULT_PICKUP_TOLERANCE_METERS),
            func.ST_DWithin(route_geog, drop_geog, DEFAULT_DROPOFF_TOLERANCE_METERS),
            loc_pickup_expr < loc_drop_expr,
        )

        rows = db.execute(stmt).all()

        for row in rows:
            ride = row[0]
            pickup_dist = float(row[3]) if row[3] is not None else None
            drop_dist = float(row[4]) if row[4] is not None else None
            subroute_raw = row[5]

            subroute_geom: Optional[LineString] = None
            if subroute_raw is not None:
                try:
                    subroute_geom = from_wkb(bytes(subroute_raw))
                except Exception:
                    subroute_geom = None

            result = evaluate_ride_match(
                ride=ride,
                traveller_source=source,
                traveller_destination=destination,
                traveller_coords=request.route_coordinates,
                min_match_percentage=filters.minimum_route_match_percentage,
                pickup_tolerance=DEFAULT_PICKUP_TOLERANCE_METERS,
                drop_tolerance=DEFAULT_DROPOFF_TOLERANCE_METERS,
                corridor_tolerance=DEFAULT_CORRIDOR_TOLERANCE_METERS,
                sample_interval=DEFAULT_SAMPLE_INTERVAL_METERS,
                host_subroute_geom=subroute_geom,
                pickup_dist_override=pickup_dist,
                drop_dist_override=drop_dist,
            )
            if result is not None:
                candidates.append(result)

    else:
        # ─── Fallback / In-Memory (SQLite / Test Mock) Branch ─────────────────
        stmt = (
            select(Ride)
            .options(
                selectinload(Ride.host).selectinload(User.host_stat),
                selectinload(Ride.vehicle),
                selectinload(Ride.stops),
                selectinload(Ride.route_legs),
            )
            .where(Ride.status.notin_(["cancelled", "completed"]))
            .where(Ride.available_seats >= filters.min_seats)
        )

        if filters.exclude_own_rides and current_user is not None:
            stmt = stmt.where(Ride.host_user_id != current_user.id)

        if filters.vehicle_category:
            stmt = stmt.where(
                Ride.vehicle.has(Vehicle.vehicle_category == filters.vehicle_category)
            )

        if filters.vehicle_subtype:
            stmt = stmt.where(
                Ride.vehicle.has(Vehicle.vehicle_subtype == filters.vehicle_subtype)
            )

        if filters.women_only:
            stmt = stmt.where(Ride.is_women_only.is_(True))

        if filters.flexible_pickup:
            stmt = stmt.where(Ride.flexible_pickup.is_(True))

        if filters.allow_luggage:
            stmt = stmt.where(Ride.allow_luggage.is_(True))

        if filters.allow_pets:
            stmt = stmt.where(Ride.allow_pets.is_(True))

        if filters.allow_music:
            stmt = stmt.where(Ride.allow_music.is_(True))

        if filters.ac:
            stmt = stmt.where(Ride.is_ac.is_(True))

        if filters.departure_from:
            stmt = stmt.where(Ride.departure_time >= _as_utc(filters.departure_from))

        if filters.departure_to:
            stmt = stmt.where(Ride.departure_time <= _as_utc(filters.departure_to))

        rides = db.scalars(stmt).all()

        for ride in rides:
            result = evaluate_ride_match(
                ride=ride,
                traveller_source=source,
                traveller_destination=destination,
                traveller_coords=request.route_coordinates,
                min_match_percentage=filters.minimum_route_match_percentage,
                pickup_tolerance=DEFAULT_PICKUP_TOLERANCE_METERS,
                drop_tolerance=DEFAULT_DROPOFF_TOLERANCE_METERS,
                corridor_tolerance=DEFAULT_CORRIDOR_TOLERANCE_METERS,
                sample_interval=DEFAULT_SAMPLE_INTERVAL_METERS,
            )
            if result is not None:
                candidates.append(result)

    # ── Step F: Composite Match Scoring & Ranking ────────────────────────────
    candidates.sort(
        key=lambda res: (
            res.match_score,
            res.route_match_percentage,
            -(res.ride.departure_time.timestamp() if res.ride.departure_time else 0.0),
        ),
        reverse=True,
    )

    # Pagination
    return candidates[request.offset : request.offset + request.limit]
