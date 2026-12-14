
-- Migration: Add functional GiST index on rides.route_geometry cast to geography
-- Description:
-- The default GeoAlchemy2 spatial_index creates a GiST index on the geometry in degrees (SRID 4326).
-- For metre-based distance and corridor queries using ST_DWithin and ST_Distance on geography,
-- PostgreSQL performs cast(route_geometry AS geography). This functional GiST index allows PostGIS
-- to execute spatial proximity and corridor queries in milliseconds using index scans instead of seq scans.

CREATE INDEX IF NOT EXISTS idx_rides_route_geography 
ON rides USING GIST (CAST(route_geometry AS geography));
