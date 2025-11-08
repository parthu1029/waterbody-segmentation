import os
import uuid
import hashlib
import logging
from time import perf_counter
from datetime import datetime
from fastapi import APIRouter, HTTPException, status
from typing import Dict, Any
from shapely.geometry import shape as shp_shape
import numpy as np
import rasterio
from fastapi.responses import FileResponse

from ....core.config import settings
from ....services.sentinel import SentinelHubService
from ....services.inference import ModelInference

logger = logging.getLogger(__name__)

router = APIRouter()

# Initialize services
sentinel_service = SentinelHubService()
model_inference = ModelInference(model_path=settings.MODEL_PATH)

@router.post("/predict")
async def predict_waterbody(geojson: Dict[str, Any]):
    """
    Process a GeoJSON polygon and return water segmentation results.
    
    Args:
        geojson: GeoJSON containing a polygon feature
        
    Returns:
        Dictionary containing paths to the results
    """
    try:
        # Parse GeoJSON and get coordinates
        geometry = geojson.get('geometry') if isinstance(geojson, dict) and 'geometry' in geojson else geojson
        if not geometry or geometry.get('type') not in ('Polygon', 'MultiPolygon'):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="GeoJSON must contain a Polygon or MultiPolygon geometry"
            )
        jpg_only = False
        try:
            jpg_only = bool(geojson.get('jpg_only')) if isinstance(geojson, dict) else False
        except Exception:
            jpg_only = False
        fast_jpg = False
        try:
            fast_jpg = bool(geojson.get('fast_jpg')) if isinstance(geojson, dict) else False
        except Exception:
            fast_jpg = False
        requested_date = None
        requested_max_cloud = None
        requested_max_px = None
        if isinstance(geojson, dict):
            requested_date = geojson.get('date')
            requested_max_cloud = geojson.get('max_cloud')
            try:
                requested_max_cloud = int(requested_max_cloud) if requested_max_cloud is not None else None
            except Exception:
                requested_max_cloud = None
            try:
                requested_max_px = geojson.get('max_px')
                requested_max_px = int(requested_max_px) if requested_max_px is not None else None
            except Exception:
                requested_max_px = None
        if jpg_only and fast_jpg and (requested_max_px is None or requested_max_px <= 0):
            requested_max_px = 1500

        resolution = 10

        cache_id = None
        try:
            g = shp_shape(geometry)
            m = hashlib.sha1()
            m.update(g.wkb)
            m.update(("|" + str(requested_date or "")).encode())
            m.update(("|" + str(requested_max_cloud if requested_max_cloud is not None else "")).encode())
            m.update(("|" + str(resolution)).encode())
            m.update(("|" + str(requested_max_px if requested_max_px is not None else "")).encode())
            cache_id = m.hexdigest()[:24]
        except Exception:
            cache_id = str(uuid.uuid4())

        request_id = cache_id if jpg_only else str(uuid.uuid4())
        output_dir = os.path.join(settings.OUTPUT_DIR, request_id)
        os.makedirs(output_dir, exist_ok=True)

        logger.info(
            f"/predict start jpg_only={jpg_only} fast_jpg={fast_jpg} date={requested_date} "
            f"max_cloud={requested_max_cloud} max_px={requested_max_px} cache_id={cache_id} request_id={request_id}"
        )

        if jpg_only:
            rgb_jpg_path = os.path.join(output_dir, 'sentinel_rgb.jpg')
            rgb_png_path = os.path.join(output_dir, 'sentinel_rgb.png')
            rgb_tif_path = os.path.join(output_dir, 'sentinel_rgb.tif')
            ndwi_tif_path = os.path.join(output_dir, 'ndwi.tif')
            bounds = None
            acquisition_date = None
            if not os.path.exists(rgb_jpg_path):
                t0 = perf_counter()
                logger.info("jpg_only cache miss, fetching from Sentinel Hub")
                dl = await sentinel_service.download_sentinel_data(
                    geometry_geojson=geometry,
                    output_dir=output_dir,
                    date_iso=requested_date,
                    max_cloud=requested_max_cloud,
                    max_px=requested_max_px
                )
                logger.info(f"jpg_only fetch done in {perf_counter()-t0:.2f}s")
                rgb_tif_path = dl['rgb_tif_path']
                ndwi_tif_path = dl['ndwi_tif_path']
                rgb_png_path = dl['rgb_png_path']
                rgb_jpg_path = os.path.join(output_dir, 'sentinel_rgb.jpg')
                bounds = dl['bounds']
                acquisition_date = dl.get('acquisition_date')
            else:
                logger.info("jpg_only cache hit, reusing existing files")
                try:
                    with rasterio.open(rgb_tif_path) as src:
                        b = src.bounds
                        bounds = [[b.bottom, b.left], [b.top, b.right]]
                except Exception:
                    bounds = None
            rgb_url = f"/static/{request_id}/sentinel_rgb.png"
            rgb_jpg_url = f"/static/{request_id}/sentinel_rgb.jpg"
            rgb_tif_url = f"/static/{request_id}/sentinel_rgb.tif"
            ndwi_tif_url = f"/static/{request_id}/ndwi.tif"
            logger.info(f"jpg_only returning urls jpg={rgb_jpg_url} png={rgb_url} tif={rgb_tif_url}")
            return {
                'status': 'success',
                'request_id': request_id,
                'timestamp': datetime.utcnow().isoformat(),
                'results': {
                    'rgb_url': rgb_url,
                    'rgb_jpg_url': rgb_jpg_url,
                    'rgb_tif_url': rgb_tif_url,
                    'ndwi_tif_url': ndwi_tif_url,
                    'bounds': bounds,
                    'acquisition_date': acquisition_date,
                }
            }

        # 1. Download Sentinel-2 data
        logger.info("Downloading Sentinel-2 data…")

        try:
            t0 = perf_counter()
            # Use a lower default max_px to speed up the analyze path unless explicitly overridden
            max_px_for_analyze = requested_max_px if (isinstance(requested_max_px, int) and requested_max_px > 0) else 1500
            dl = await sentinel_service.download_sentinel_data(
                geometry_geojson=geometry,
                output_dir=output_dir,
                date_iso=requested_date,
                max_cloud=requested_max_cloud,
                max_px=max_px_for_analyze
            )
            logger.info(f"Sentinel download done in {perf_counter()-t0:.2f}s")
        except ValueError as ve:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(ve)
            )

        rgb_tif_path = dl['rgb_tif_path']
        ndwi_tif_path = dl['ndwi_tif_path']
        rgb_png_path = dl['rgb_png_path']
        bounds = dl['bounds']
        acquisition_date = dl.get('acquisition_date')
        resolution = 10

        # 2. Try model inference if model is available
        mask = None
        if model_inference.model is not None:
            logger.info("Preprocessing image for model…")
            processed_image = model_inference.preprocess_image(rgb_tif_path)
            logger.info("Running model inference…")
            mask = model_inference.predict(processed_image)
            mask = (mask.squeeze() > 0).astype(np.uint8)
        else:
            logger.info("Model not loaded, using NDWI threshold fallback…")
            # Read NDWI and threshold (e.g., > 0.2)
            with rasterio.open(ndwi_tif_path) as src:
                ndwi = src.read(1)
                # -1 marks invalid from evalscript; ignore negatives by thresholding > 0.2
                mask = (ndwi > 0.2).astype(np.uint8)

        # 3. Save mask overlay PNG (transparent background)
        mask_overlay_path = os.path.join(output_dir, 'water_mask.png')
        model_inference.save_mask_as_overlay_png(mask, mask_overlay_path, color=(0, 150, 255, 255))

        # 4. Compute statistics
        # Water area from mask pixel count and pixel size
        water_pixels = int(mask.sum())
        total_pixels = int(mask.size)
        pixel_area_km2 = (resolution * resolution) / 1e6
        water_area_km2 = water_pixels * pixel_area_km2
        total_mask_area_km2 = total_pixels * pixel_area_km2

        # Total polygon area using geodesic area
        try:
            from pyproj import Geod
            geom = shp_shape(geometry)
            geod = Geod(ellps="WGS84")
            lon, lat = geom.exterior.coords.xy if geom.geom_type == 'Polygon' else geom.geoms[0].exterior.coords.xy
            area, _ = geod.polygon_area_perimeter(lon, lat)
            total_area_km2 = abs(area) / 1e6
        except Exception:
            # Fallback to mask-area estimate
            total_area_km2 = total_mask_area_km2

        water_percentage = (water_area_km2 / total_area_km2) * 100 if total_area_km2 > 0 else 0.0
        logger.info(
            f"stats total_km2={total_area_km2:.4f} water_km2={water_area_km2:.4f} pct={water_percentage:.2f}"
        )

        # 5. Build URLs for frontend
        rgb_url = f"/static/{request_id}/sentinel_rgb.png"
        rgb_jpg_url = f"/static/{request_id}/sentinel_rgb.jpg"
        mask_url = f"/static/{request_id}/water_mask.png"
        rgb_tif_url = f"/static/{request_id}/sentinel_rgb.tif"
        ndwi_tif_url = f"/static/{request_id}/ndwi.tif"

        result_payload = {
            'status': 'success',
            'request_id': request_id,
            'timestamp': datetime.utcnow().isoformat(),
            'results': {
                'rgb_url': rgb_url,
                'rgb_jpg_url': rgb_jpg_url,
                'mask_url': mask_url,
                'rgb_tif_url': rgb_tif_url,
                'ndwi_tif_url': ndwi_tif_url,
                'bounds': bounds,
                'total_area_km2': float(total_area_km2),
                'water_area_km2': float(water_area_km2),
                'water_percentage': float(water_percentage),
                'acquisition_date': acquisition_date,
            }
        }
        logger.info(f"/predict done request_id={request_id}")
        return result_payload
        
    except HTTPException as he:
        # Pass through HTTP errors like 404 for no imagery
        logger.warning(f"/predict http_error {he.status_code}: {he.detail}")
        raise he
    except Exception as e:
        logger.exception(f"/predict error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error processing request: {str(e)}"
        )

@router.get("/result/{request_id}")
async def get_result(request_id: str):
    """
    Get the result of a previous prediction by request ID.
    """
    mask_path = os.path.join(settings.OUTPUT_DIR, request_id, 'water_mask.png')
    logger.info(f"/result request request_id={request_id} path={mask_path}")
    if not os.path.exists(mask_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Request ID not found or results not available"
        )
    
    return FileResponse(mask_path, media_type="image/png")
