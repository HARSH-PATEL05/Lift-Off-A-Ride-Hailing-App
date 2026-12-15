import 'package:google_maps_flutter/google_maps_flutter.dart';

import '../../../core/api/api_client.dart';
import '../../../core/api/api_endpoints.dart';
import '../../../core/data/mock_data.dart';

enum RideSort {
  none,
  ratingHighToLow,
  fareHighToLow,
}

/// Filters selected by the traveller while searching for a community ride.
///
/// Vehicle category and vehicle features follow the same conceptual contract
/// used by Module 3.
class RideSearchFilters {
  final DateTime? departureDateTime;
  final String? vehicleCategory;
  final bool womenOnly;
  final List<String> vehicleFeatures;
  final RideSort sort;
  final double minimumRouteMatchPercentage;

  const RideSearchFilters({
    this.departureDateTime,
    this.vehicleCategory,
    this.womenOnly = false,
    this.vehicleFeatures = const [],
    this.sort = RideSort.none,
    this.minimumRouteMatchPercentage = 50,
  });

  static String? _mapVehicleCategory(String? category) {
    return switch (category) {
      '2 Wheeler' => '2_WHEELER',
      '3 Wheeler' => '3_WHEELER',
      '4 Wheeler' => '4_WHEELER',
      _ => category,
    };
  }

  Map<String, dynamic> toJson() {
    final mappedCategory = _mapVehicleCategory(vehicleCategory);
    return {
      if (departureDateTime != null)
        'departure_from': departureDateTime!.toUtc().toIso8601String(),
      if (mappedCategory != null) 'vehicle_category': mappedCategory,
      'women_only': womenOnly,
      'flexible_pickup': vehicleFeatures.contains('Flexible Pickup'),
      'allow_luggage': vehicleFeatures.contains('Luggage Allowed'),
      'allow_pets': vehicleFeatures.contains('Pets Allowed'),
      'ac': vehicleFeatures.contains('AC'),
      'minimum_route_match_percentage': minimumRouteMatchPercentage,
    };
  }
}

/// Connects the Flutter ride-discovery UI to `POST /community-rides/match`.
class RideSearchService {
  const RideSearchService._();

  static Future<List<CommunityRide>> searchRides({
    required LatLng? source,
    required LatLng? destination,
    required List<LatLng> routeCoordinates,
    required List<LatLng> stopCoordinates,
    required RideSearchFilters filters,
  }) async {
    // Wait until the traveller has searched a route with at least 2 points.
    if (source == null ||
        destination == null ||
        routeCoordinates.length < 2) {
      return const [];
    }

    final body = <String, dynamic>{
      'source': {
        'latitude': source.latitude,
        'longitude': source.longitude,
      },
      'destination': {
        'latitude': destination.latitude,
        'longitude': destination.longitude,
      },
      'route_coordinates': [
        for (final point in routeCoordinates)
          {
            'latitude': point.latitude,
            'longitude': point.longitude,
          },
      ],
      'filters': filters.toJson(),
      'limit': 20,
      'offset': 0,
    };

    final response = await ApiClient.instance.post(
      ApiEndpoints.communityRidesMatch,
      body: body,
    );

    final rawList = response is List ? response : const <dynamic>[];
    final result = rawList
        .whereType<Map<String, dynamic>>()
        .map(_rideFromMatchJson)
        .toList();

    switch (filters.sort) {
      case RideSort.ratingHighToLow:
        result.sort((a, b) => b.host.rating.compareTo(a.host.rating));
        break;
      case RideSort.fareHighToLow:
        result.sort(
          (a, b) => b.fuelSharePerSeat.compareTo(a.fuelSharePerSeat),
        );
        break;
      case RideSort.none:
        break;
    }

    return result;
  }

  static CommunityRide _rideFromMatchJson(Map<String, dynamic> json) {
    final hostJson = (json['host'] as Map<String, dynamic>?) ?? const {};
    final vehicleJson = (json['vehicle'] as Map<String, dynamic>?) ?? const {};

    final vehicleModel = (vehicleJson['model'] as String?) ?? 'Vehicle';
    final vehicleColor = vehicleJson['color'] as String?;
    final vehicleLabel = (vehicleColor != null && vehicleColor.trim().isNotEmpty)
        ? '$vehicleModel • ${vehicleColor.trim()}'
        : vehicleModel;

    final pickupMeters = (json['pickup_distance_meters'] as num?)?.round() ?? 0;
    final matchPct = (json['route_match_percentage'] as num?)?.round() ?? 0;
    final fare = double.tryParse(json['fare_per_seat']?.toString() ?? '0') ?? 0.0;

    final preferences = <String>[
      if (json['is_women_only'] == true) 'Women Only 👩',
      if (json['is_ac'] == true) 'AC',
      if (json['allow_luggage'] == true) 'Luggage Allowed',
      if (json['allow_pets'] == true) 'Pets Allowed',
      if (json['allow_music'] == true) 'Music Allowed',
      if (json['flexible_pickup'] == true) 'Flexible Pickup',
    ];

    return CommunityRide(
      id: json['ride_id'].toString(),
      host: CommuterProfile(
        id: 'host_${json['ride_id']}',
        name: (hostJson['name'] as String?) ?? 'Unknown Host',
        avatarUrl: (hostJson['avatar_url'] as String?) ?? '',
        rating: (hostJson['rating'] as num?)?.toDouble() ?? 0.0,
        sharedTripsCount:
            (hostJson['completed_rides_count'] as num?)?.toInt() ?? 0,
        co2SavedKg: 0,
        verification: VerificationStatus(
          femaleVerified: json['is_women_only'] == true,
        ),
        workPlace: '',
      ),
      origin: (json['origin_name'] as String?) ?? '',
      destination: (json['destination_name'] as String?) ?? '',
      departureTime: _formatDepartureTime(
        json['departure_time'] as String?,
        rideNow: json['ride_now'] == true,
      ),
      vehicleModel: vehicleLabel,
      vehicleNumber: '',
      totalSeats: (vehicleJson['seating_capacity'] as num?)?.toInt() ?? 1,
      availableSeats: (json['available_seats'] as num?)?.toInt() ?? 0,
      routeMatchPercentage: matchPct.clamp(0, 100),
      meetingNodeName: (json['origin_name'] as String?) ?? 'Pickup Corridor',
      meetingNodeDistance: '${pickupMeters}m from pickup',
      fuelSharePerSeat: fare,
      isWomenOnly: json['is_women_only'] == true,
      strictPassengerConsent: true,
      preferences: preferences,
      additionalNotes: (json['additional_notes'] as String?)?.trim() ?? '',
    );
  }

  static String _formatDepartureTime(String? iso, {bool rideNow = false}) {
    if (rideNow) return 'Leaving Now';
    if (iso == null || iso.isEmpty) return '';
    final parsed = DateTime.tryParse(iso)?.toLocal();
    if (parsed == null) return iso;

    final hour12 = parsed.hour % 12 == 0 ? 12 : parsed.hour % 12;
    final minute = parsed.minute.toString().padLeft(2, '0');
    final period = parsed.hour >= 12 ? 'PM' : 'AM';
    return '${parsed.day}/${parsed.month} • $hour12:$minute $period';
  }
}
