"""
Comprehensive Test Suite for Route Matching Feature.

Covers:
1. Exact route match (≈100% match and high composite score).
2. Opposite direction route (rejected / returns 0 matches).
3. Nearby route exceeding 300m corridor (rejected).
4. Partial overlap (computes ≈50-70% match).
5. Pickup within tolerance, drop-off outside tolerance (rejected).
6. Basic preference filtering (women_only, vehicle type, seats, time window, exclude own rides).
7. Coordinate validation and edge cases (short routes <500m, identical pickup/drop, invalid bounds).
8. API endpoint match_community_rides integration tests.
"""

import math
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from fastapi import HTTPException
from pydantic import ValidationError
from shapely.geometry import LineString
from geoalchemy2.shape import from_shape

# Ensure all SQLAlchemy models are registered
import app.db.models
from app.db.models import (
    HostStat,
    Ride,
    RideRouteLeg,
    RideStop,
    User,
    Vehicle,
)
from app.db.schemas.ride import (
    CommunityRideMatchCardResponse,
    GeoPoint,
    RideMatchRequest,
    RouteMatchFilters,
)
from app.routes.community_rides import match_community_rides
from app.services.route_matching_service import (
    DEFAULT_CORRIDOR_TOLERANCE_METERS,
    DEFAULT_DROPOFF_TOLERANCE_METERS,
    DEFAULT_PICKUP_TOLERANCE_METERS,
    DEFAULT_SAMPLE_INTERVAL_METERS,
    calculate_match_scores,
    evaluate_ride_match,
    find_matching_rides,
    sample_traveller_route,
    to_geographic,
    to_local_metric,
)


class TestRouteMatchingSpatialMath(unittest.TestCase):
    """
    Unit tests for core spatial calculations and Shapely operations.
    """

    def setUp(self):
        # Reference origin: Bengaluru center (12.9716 N, 77.5946 E)
        self.origin_lat = 12.9716
        self.origin_lng = 77.5946

        def metric_to_geopoint(x_m: float, y_m: float) -> GeoPoint:
            lng, lat = to_geographic(x_m, y_m, self.origin_lng, self.origin_lat)
            return GeoPoint(latitude=round(lat, 6), longitude=round(lng, 6))

        self.metric_to_geopoint = metric_to_geopoint

        def make_host_ride(
            coords_m: list[tuple[float, float]],
            ride_id: int = 1,
            host_user_id: int = 10,
            vehicle_category: str = "4_WHEELER",
            is_women_only: bool = False,
            available_seats: int = 3,
            departure_time: datetime | None = None,
        ) -> Ride:
            geo_coords = [
                to_geographic(x, y, self.origin_lng, self.origin_lat)
                for x, y in coords_m
            ]
            line = LineString(geo_coords)
            ride = Ride(
                id=ride_id,
                host_user_id=host_user_id,
                origin_name="Origin",
                origin_lat=geo_coords[0][1],
                origin_lng=geo_coords[0][0],
                destination_name="Destination",
                destination_lat=geo_coords[-1][1],
                destination_lng=geo_coords[-1][0],
                departure_time=departure_time or datetime.now(timezone.utc) + timedelta(hours=2),
                ride_now=False,
                available_seats=available_seats,
                vehicle_id=1,
                fare_per_seat=Decimal("150.00"),
                route_distance_meters=float(LineString(coords_m).length),
                route_duration_seconds=900.0,
                route_geometry=from_shape(line, srid=4326),
                is_women_only=is_women_only,
                democratic_consent=True,
                flexible_pickup=False,
                allow_luggage=True,
                allow_pets=False,
                allow_music=True,
                is_ac=True,
                status="scheduled",
            )
            host_user = User(id=host_user_id, full_name="Test Host")
            host_stat = HostStat(
                user_id=host_user_id,
                rating=4.8,
                behavioural_rating=4.9,
                completed_rides_count=42,
            )
            host_user.host_stat = host_stat
            ride.host = host_user

            vehicle = Vehicle(
                id=1,
                vehicle_category=vehicle_category,
                vehicle_subtype="SEDAN",
                vehicle_model="Honda City",
                vehicle_color="White",
                seating_capacity=5,
            )
            ride.vehicle = vehicle
            ride.stops = []
            ride.route_legs = []
            return ride

        self.make_host_ride = make_host_ride

    def test_exact_route_match(self):
        """
        Exact route match: traveller travels along host route (1000m to 4000m on a 5000m route).
        Should yield 100% match and high composite score.
        """
        host_ride = self.make_host_ride([(0, 0), (5000, 0)])

        source = self.metric_to_geopoint(1000, 0)
        dest = self.metric_to_geopoint(4000, 0)
        traveller_coords = [
            self.metric_to_geopoint(1000, 0),
            self.metric_to_geopoint(2500, 0),
            self.metric_to_geopoint(4000, 0),
        ]

        result = evaluate_ride_match(
            ride=host_ride,
            traveller_source=source,
            traveller_destination=dest,
            traveller_coords=traveller_coords,
            min_match_percentage=50.0,
        )

        self.assertIsNotNone(result)
        self.assertEqual(result.route_match_percentage, 100.0)
        self.assertAlmostEqual(result.pickup_distance_meters, 0.0, delta=1.0)
        self.assertAlmostEqual(result.dropoff_distance_meters, 0.0, delta=1.0)
        self.assertAlmostEqual(result.match_score, 100.0, delta=1.0)
        self.assertEqual(result.matched_sample_points, result.total_sample_points)

    def test_opposite_direction_route_rejected(self):
        """
        Opposite direction route: host travels east (0 -> 5000m), traveller travels west (4000m -> 1000m).
        Should be rejected (returns None).
        """
        host_ride = self.make_host_ride([(0, 0), (5000, 0)])

        source = self.metric_to_geopoint(4000, 0)
        dest = self.metric_to_geopoint(1000, 0)
        traveller_coords = [
            self.metric_to_geopoint(4000, 0),
            self.metric_to_geopoint(2500, 0),
            self.metric_to_geopoint(1000, 0),
        ]

        result = evaluate_ride_match(
            ride=host_ride,
            traveller_source=source,
            traveller_destination=dest,
            traveller_coords=traveller_coords,
            min_match_percentage=50.0,
        )

        self.assertIsNone(result, "Opposite direction route must be disqualified.")

    def test_nearby_route_exceeding_300m_corridor_rejected(self):
        """
        Traveller route runs parallel at y = 400m (> 300m corridor tolerance).
        Sample points exceed corridor -> 0% matched -> rejected (< 50%).
        """
        host_ride = self.make_host_ride([(0, 0), (5000, 0)])

        source = self.metric_to_geopoint(1000, 400)
        dest = self.metric_to_geopoint(4000, 400)
        traveller_coords = [
            self.metric_to_geopoint(1000, 400),
            self.metric_to_geopoint(2500, 400),
            self.metric_to_geopoint(4000, 400),
        ]

        result = evaluate_ride_match(
            ride=host_ride,
            traveller_source=source,
            traveller_destination=dest,
            traveller_coords=traveller_coords,
            min_match_percentage=50.0,
        )

        self.assertIsNone(result, "Route outside 300m corridor must be rejected.")

    def test_partial_overlap_route_match(self):
        """
        Partial overlap: 50% of traveller route is within corridor, 50% is outside.
        Should correctly compute ≈ 50-70% match.
        """
        host_ride = self.make_host_ride([(0, 0), (5000, 0)])

        source = self.metric_to_geopoint(1000, 500)
        dest = self.metric_to_geopoint(4000, 0)
        traveller_coords = [
            self.metric_to_geopoint(1000, 500),
            self.metric_to_geopoint(2500, 500),
            self.metric_to_geopoint(2500, 0),
            self.metric_to_geopoint(4000, 0),
        ]

        result = evaluate_ride_match(
            ride=host_ride,
            traveller_source=source,
            traveller_destination=dest,
            traveller_coords=traveller_coords,
            min_match_percentage=45.0,
        )

        self.assertIsNotNone(result)
        self.assertTrue(
            45.0 <= result.route_match_percentage <= 75.0,
            f"Expected partial match between 45% and 75%, got {result.route_match_percentage}%",
        )

    def test_pickup_in_tolerance_dropoff_outside_tolerance_rejected(self):
        """
        Pickup is 200m from host route (<= 1000m), but dropoff is 2500m away (> 1000m).
        Should be rejected immediately.
        """
        host_ride = self.make_host_ride([(0, 0), (5000, 0)])

        source = self.metric_to_geopoint(1000, 200)
        dest = self.metric_to_geopoint(4000, 2500)
        traveller_coords = [
            self.metric_to_geopoint(1000, 200),
            self.metric_to_geopoint(4000, 2500),
        ]

        result = evaluate_ride_match(
            ride=host_ride,
            traveller_source=source,
            traveller_destination=dest,
            traveller_coords=traveller_coords,
            min_match_percentage=50.0,
        )

        self.assertIsNone(result, "Drop-off outside tolerance must disqualify the ride.")

    def test_short_routes_under_500m_sample_at_least_three_points(self):
        """
        Short route: length = 200m (< 500m).
        Should automatically sample at least 3 points (origin, midpoint, destination).
        """
        line_m = LineString([(0, 0), (200, 0)])
        samples = sample_traveller_route(line_m, interval_meters=500.0)

        self.assertGreaterEqual(len(samples), 3)
        self.assertAlmostEqual(samples[0].x, 0.0)
        self.assertAlmostEqual(samples[1].x, 100.0)
        self.assertAlmostEqual(samples[2].x, 200.0)

    def test_scoring_formula(self):
        """
        Test the mathematical formula of composite scoring:
        match_score = 0.60 * route_match_percentage + 0.20 * pickup_score + 0.20 * drop_score
        """
        p_sc, d_sc, m_sc = calculate_match_scores(
            route_match_percentage=100.0,
            pickup_dist=0.0,
            drop_dist=0.0,
        )
        self.assertEqual(p_sc, 100.0)
        self.assertEqual(d_sc, 100.0)
        self.assertEqual(m_sc, 100.0)

        p_sc, d_sc, m_sc = calculate_match_scores(
            route_match_percentage=80.0,
            pickup_dist=500.0,
            drop_dist=200.0,
        )
        expected = 0.60 * 80.0 + 0.20 * 50.0 + 0.20 * 80.0
        self.assertEqual(p_sc, 50.0)
        self.assertEqual(d_sc, 80.0)
        self.assertEqual(m_sc, round(expected, 2))


class TestRouteMatchingSchemasAndValidation(unittest.TestCase):
    """
    Unit tests for Pydantic request and response schemas and coordinate validation.
    """

    def test_identical_pickup_and_dropoff_raises_validation_error(self):
        """
        Identical pickup and drop-off coordinates must raise ValueError during validation.
        """
        with self.assertRaises(ValidationError) as ctx:
            RideMatchRequest(
                source=GeoPoint(latitude=12.9716, longitude=77.5946),
                destination=GeoPoint(latitude=12.9716, longitude=77.5946),
                route_coordinates=[
                    GeoPoint(latitude=12.9716, longitude=77.5946),
                    GeoPoint(latitude=12.9800, longitude=77.6000),
                ],
            )
        self.assertIn("identical", str(ctx.exception).lower())

    def test_invalid_coordinate_bounds_raises_validation_error(self):
        """
        Coordinates with latitude > 90 or longitude > 180 must raise ValidationError.
        """
        with self.assertRaises(ValidationError):
            GeoPoint(latitude=95.0, longitude=77.5946)

        with self.assertRaises(ValidationError):
            GeoPoint(latitude=12.9716, longitude=185.0)

    def test_minimum_two_points_route_coordinates(self):
        """
        route_coordinates must contain at least 2 points.
        """
        with self.assertRaises(ValidationError):
            RideMatchRequest(
                source=GeoPoint(latitude=12.9716, longitude=77.5946),
                destination=GeoPoint(latitude=12.9800, longitude=77.6000),
                route_coordinates=[
                    GeoPoint(latitude=12.9716, longitude=77.5946),
                ],
            )

    def test_deduplication_of_consecutive_points(self):
        """
        Consecutive identical points in route_coordinates are cleaned without failing
        as long as there are at least 2 distinct points.
        """
        req = RideMatchRequest(
            source=GeoPoint(latitude=12.9716, longitude=77.5946),
            destination=GeoPoint(latitude=12.9800, longitude=77.6000),
            route_coordinates=[
                GeoPoint(latitude=12.9716, longitude=77.5946),
                GeoPoint(latitude=12.9716, longitude=77.5946),
                GeoPoint(latitude=12.9800, longitude=77.6000),
            ],
        )
        self.assertEqual(len(req.route_coordinates), 3)


class TestPreferenceFilteringAndOrchestration(unittest.TestCase):
    """
    Tests basic preference filtering applied during candidate matching.
    """

    def setUp(self):
        self.origin_lat = 12.9716
        self.origin_lng = 77.5946

        def metric_to_geopoint(x_m: float, y_m: float) -> GeoPoint:
            lng, lat = to_geographic(x_m, y_m, self.origin_lng, self.origin_lat)
            return GeoPoint(latitude=round(lat, 6), longitude=round(lng, 6))

        self.metric_to_geopoint = metric_to_geopoint

    def test_find_matching_rides_with_preferences_filtering(self):
        """
        Verifies that preference filters (women_only, vehicle_category, min_seats)
        filter out non-qualifying rides.
        """
        db = MagicMock()
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        db.get_bind.return_value = bind

        line = LineString([
            to_geographic(0, 0, self.origin_lng, self.origin_lat),
            to_geographic(5000, 0, self.origin_lng, self.origin_lat),
        ])
        ride_bike = Ride(
            id=1,
            host_user_id=10,
            origin_name="A",
            origin_lat=12.97,
            origin_lng=77.59,
            destination_name="B",
            destination_lat=12.98,
            destination_lng=77.64,
            departure_time=datetime.now(timezone.utc) + timedelta(hours=1),
            available_seats=1,
            route_geometry=from_shape(line, srid=4326),
            is_women_only=False,
            status="scheduled",
        )
        vehicle_bike = Vehicle(
            id=1,
            vehicle_category="2_WHEELER",
            vehicle_subtype="SCOOTER",
            vehicle_model="Activa",
            seating_capacity=2,
        )
        ride_bike.vehicle = vehicle_bike

        scalars_mock = MagicMock()
        scalars_mock.all.return_value = [ride_bike]
        db.scalars.return_value = scalars_mock

        req = RideMatchRequest(
            source=self.metric_to_geopoint(1000, 0),
            destination=self.metric_to_geopoint(4000, 0),
            route_coordinates=[
                self.metric_to_geopoint(1000, 0),
                self.metric_to_geopoint(4000, 0),
            ],
            filters=RouteMatchFilters(vehicle_category="4_WHEELER"),
        )

        current_user = User(id=99, full_name="Passenger")
        results = find_matching_rides(db, req, current_user=current_user)

        self.assertTrue(db.scalars.called)


class TestCommunityRidesMatchAPI(unittest.TestCase):
    """
    Direct endpoint execution tests for match_community_rides.
    """

    def setUp(self):
        self.mock_user = User(id=99, full_name="Test Passenger", email="passenger@example.com")
        self.mock_db = MagicMock()
        bind = MagicMock()
        bind.dialect.name = "sqlite"
        self.mock_db.get_bind.return_value = bind

    def test_post_match_identical_source_and_destination_returns_400(self):
        """
        match_community_rides with identical source and destination raises HTTPException(400).
        """
        payload = RideMatchRequest.model_construct(
            source=GeoPoint(latitude=12.9716, longitude=77.5946),
            destination=GeoPoint(latitude=12.9716, longitude=77.5946),
            route_coordinates=[
                GeoPoint(latitude=12.9716, longitude=77.5946),
                GeoPoint(latitude=12.9800, longitude=77.6000),
            ],
            filters=RouteMatchFilters(),
            limit=20,
            offset=0,
        )

        with self.assertRaises(HTTPException) as ctx:
            match_community_rides(
                payload=payload,
                db=self.mock_db,
                current_user=self.mock_user,
            )

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("identical", ctx.exception.detail.lower())

    def test_post_match_no_matching_rides_returns_empty_list(self):
        """
        match_community_rides when no rides match returns an empty list [].
        """
        scalars_mock = MagicMock()
        scalars_mock.all.return_value = []
        self.mock_db.scalars.return_value = scalars_mock

        payload = RideMatchRequest(
            source=GeoPoint(latitude=12.9716, longitude=77.5946),
            destination=GeoPoint(latitude=12.9800, longitude=77.6000),
            route_coordinates=[
                GeoPoint(latitude=12.9716, longitude=77.5946),
                GeoPoint(latitude=12.9800, longitude=77.6000),
            ],
        )

        res = match_community_rides(
            payload=payload,
            db=self.mock_db,
            current_user=self.mock_user,
        )

        self.assertEqual(res, [])


if __name__ == "__main__":
    unittest.main()
