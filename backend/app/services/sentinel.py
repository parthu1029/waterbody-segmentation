import os
import logging
import numpy as np
import rasterio
from rasterio.transform import from_bounds
from sentinelhub import (
    CRS,
    BBox,
    DataCollection,
    MimeType,
    MosaickingOrder,
    SentinelHubRequest,
    bbox_to_dimensions,
    SHConfig
)
from shapely.geometry import shape as shp_shape
from datetime import datetime, timedelta
from PIL import Image

logger = logging.getLogger(__name__)
class SentinelHubService:
    """Service for interacting with Sentinel Hub API"""

    def __init__(self):
        self.config = self._get_config()

    def _get_config(self):
        """Initialize Sentinel Hub configuration with credentials"""
        config = SHConfig()
        config.sh_client_id = os.getenv('SENTINEL_HUB_CLIENT_ID', '')
        config.sh_client_secret = os.getenv('SENTINEL_HUB_CLIENT_SECRET', '')

        if not config.sh_client_id or not config.sh_client_secret:
            print("Warning: Sentinel Hub credentials not found. Please set SENTINEL_HUB_CLIENT_ID and SENTINEL_HUB_CLIENT_SECRET environment variables.")

        return config

    async def download_sentinel_data(self, geometry_geojson, time_interval_days=(-30, 0), resolution=10, output_dir='.', date_iso: str | None = None, max_cloud: int | None = None, max_px: int | None = None):
        """
        Download Sentinel-2 data for the given GeoJSON geometry.

        Args:
            geometry_geojson: GeoJSON geometry (Polygon) in EPSG:4326
            time_interval_days: Tuple of (days_from, days_to) relative to current date
            resolution: Pixel resolution in meters
            output_dir: Directory to save the output

        Returns:
            dict containing paths and bounds for overlay
        """
        # Convert geojson to shapely geometry
        geom = shp_shape(geometry_geojson)
        minx, miny, maxx, maxy = geom.bounds

        # Convert to Sentinel Hub BBox
        bbox_sh = BBox(bbox=(minx, miny, maxx, maxy), crs=CRS.WGS84)

        # Calculate image size in pixels
        dims = bbox_to_dimensions(bbox_sh, resolution=resolution)
        limit = 2500 if (max_px is None or int(max_px) <= 0) else int(max_px)
        scale = (max(dims) / float(limit)) if max(dims) > limit else 1.0
        size_px = (max(1, int(round(dims[0] / scale))), max(1, int(round(dims[1] / scale))))
        logger.info(f"Sentinel request bbox=({minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}) res={resolution} dims={dims} size_px={size_px} max_px={limit} date={date_iso} max_cloud={max_cloud}")

        # Define the evalscript for true color RGB + NDWI
        evalscript = """
        //VERSION=3
        function setup() {
            return {
                input: ["B02", "B03", "B04", "B08", "SCL", "dataMask"],
                output: [
                    { id: "default", bands: 4, sampleType: "FLOAT32" },
                    { id: "ndwi", bands: 1, sampleType: "FLOAT32" }
                ]
            };
        }

        function evaluatePixel(sample) {
            // Calculate NDWI
            let ndwi = (sample.B03 - 0.5 * sample.B08) / (sample.B03 + sample.B08 + 0.0001);

            // Valid where dataMask is 1 (covered by a scene)
            let valid = sample.dataMask === 1;

            // Return RGB + NDWI + mask
            let gain = 2.5;
            let r = Math.min(1.0, sample.B04 * gain);
            let g = Math.min(1.0, sample.B03 * gain);
            let b = Math.min(1.0, sample.B02 * gain);
            return {
                default: [r, g, b, valid ? 1 : 0],
                ndwi: [valid ? ndwi : -1]
            };
        }
        """

        # Helper to build request for a given time interval and cloud threshold
        def build_request(time_interval, cloud_value):
            max_cc_fraction = None
            if cloud_value is not None:
                try:
                    v = max(0, min(100, int(cloud_value)))
                    max_cc_fraction = v / 100.0
                except Exception:
                    max_cc_fraction = None
            return SentinelHubRequest(
                evalscript=evalscript,
                input_data=[
                    SentinelHubRequest.input_data(
                        data_collection=DataCollection.SENTINEL2_L2A,
                        time_interval=time_interval,
                        mosaicking_order=MosaickingOrder.MOST_RECENT,
                        other_args={
                            'dataFilter': {
                                'maxCloudCoverage': max_cc_fraction
                            }
                        } if (max_cc_fraction is not None) else None,
                    )
                ],
                responses=[
                    SentinelHubRequest.output_response('default', MimeType.TIFF),
                    SentinelHubRequest.output_response('ndwi', MimeType.TIFF)
                ],
                bbox=bbox_sh,
                size=size_px,
                config=self.config
            )

        acquisition_date = None
        data = None

        if date_iso:
            # Preferred end date is the provided date
            try:
                base_dt = datetime.fromisoformat(date_iso[:10])
            except Exception:
                base_dt = datetime.utcnow()

            window_days_candidates = [30, 60]
            cloud_candidates = []
            if max_cloud is not None:
                try:
                    cloud_candidates.append(int(max_cloud))
                except Exception:
                    pass
            # Only try the requested cloud threshold (or 100 if not provided)
            # Remove dups, clamp to 0..100 preserving order
            seen = set()
            cc_list = []
            for v in cloud_candidates:
                if v is None:
                    continue
                vv = max(0, min(100, int(v)))
                if vv not in seen:
                    seen.add(vv)
                    cc_list.append(vv)

            # Try progressively wider windows and looser clouds
            data = None
            for wd in window_days_candidates:
                start_dt = base_dt - timedelta(days=wd)
                time_interval_tuple = (start_dt.strftime('%Y-%m-%d'), base_dt.strftime('%Y-%m-%d'))
                logger.debug(f"Trying time_interval_tuple={time_interval_tuple}")
                # If user didn't supply a cloud limit, try with 100 only
                tries = cc_list if cc_list else [100]
                for cc in tries:
                    try:
                        logger.debug(f"SH try date_window={time_interval_tuple} cc={cc}")
                        request = build_request(time_interval_tuple, cc)
                        logger.debug(f"Request parameters prepared for SH")
                        dd = request.get_data()
                        try:
                            logger.debug(f"Request output summary: count={len(dd)} types={[type(x).__name__ for x in dd]}")
                        except Exception:
                            logger.debug("Request output received (summary unavailable)")
                        if isinstance(dd, list) and len(dd) >= 1 and isinstance(dd[0], dict):
                            d0 = dd[0]
                            try:
                                logger.debug(f"Response keys: {list(d0.keys())}")
                            except Exception:
                                pass
                            rgb = d0.get('default.tif') if d0.get('default.tif') is not None else d0.get('default')
                            ndw = d0.get('ndwi.tif') if d0.get('ndwi.tif') is not None else d0.get('ndwi')
                            valid_fraction = 0.0
                            if rgb is not None and hasattr(rgb, 'ndim'):
                                try:
                                    if rgb.ndim == 3:
                                        if rgb.shape[-1] >= 4:
                                            alpha = rgb[:, :, 3]
                                        elif rgb.shape[0] >= 4:
                                            alpha = rgb[3, :, :]
                                        else:
                                            alpha = None
                                        if alpha is not None and alpha.size > 0:
                                            valid_fraction = float((alpha > 0).sum()) / float(alpha.size)
                                except Exception:
                                    valid_fraction = 0.0
                            if rgb is not None and ndw is not None and valid_fraction > 0.001:
                                data = d0
                                acquisition_date = base_dt.strftime('%Y-%m-%d')
                                try:
                                    s = getattr(rgb, 'shape', None)
                                except Exception:
                                    s = None
                                logger.info(f"SH found imagery date={acquisition_date} vf={valid_fraction:.4f} shape={s if s else 'n/a'}")
                            break
                    except Exception as e:
                        logger.debug(f"SH attempt failed: {e}")
                        continue
                if data is not None:
                    break
            if data is None:
                tries = cc_list if cc_list else [100]
                for d in range(1, 22):
                    for sign in (-1, 1):
                        test_dt = base_dt + timedelta(days=sign * d)
                        time_interval_tuple = (test_dt.strftime('%Y-%m-%d'), test_dt.strftime('%Y-%m-%d'))
                        logger.debug(f"Trying time_interval_tuple={time_interval_tuple}")
                        for cc in tries:
                            try:
                                logger.debug(f"SH try nearest date={time_interval_tuple} cc={cc}")
                                request = build_request(time_interval_tuple, cc)
                                logger.debug(f"Request parameters prepared for SH")
                                dd = request.get_data()
                                try:
                                    logger.debug(f"Request output summary: count={len(dd)} types={[type(x).__name__ for x in dd]}")
                                except Exception:
                                    logger.debug("Request output received (summary unavailable)")
                                if isinstance(dd, list) and len(dd) >= 1 and isinstance(dd[0], dict):
                                    d0 = dd[0]
                                    try:
                                        logger.debug(f"Response keys: {list(d0.keys())}")
                                    except Exception:
                                        pass
                                    rgb = d0.get('default.tif') if d0.get('default.tif') is not None else d0.get('default')
                                    ndw = d0.get('ndwi.tif') if d0.get('ndwi.tif') is not None else d0.get('ndwi')
                                    valid_fraction = 0.0
                                    if rgb is not None and hasattr(rgb, 'ndim'):
                                        try:
                                            if rgb.ndim == 3:
                                                if rgb.shape[-1] >= 4:
                                                    alpha = rgb[:, :, 3]
                                                elif rgb.shape[0] >= 4:
                                                    alpha = rgb[3, :, :]
                                                else:
                                                    alpha = None
                                                if alpha is not None and alpha.size > 0:
                                                    valid_fraction = float((alpha > 0).sum()) / float(alpha.size)
                                        except Exception:
                                            valid_fraction = 0.0
                                    if rgb is not None and ndw is not None and valid_fraction > 0.001:
                                        data = d0
                                        acquisition_date = test_dt.strftime('%Y-%m-%d')
                                        try:
                                            s = getattr(rgb, 'shape', None)
                                        except Exception:
                                            s = None
                                        logger.info(f"SH selected nearest date={acquisition_date} vf={valid_fraction:.4f} shape={s if s else 'n/a'}")
                                        break
                            except Exception as e:
                                logger.debug(f"SH attempt failed: {e}")
                                continue
                        if data is not None:
                            break
        else:
            # No specific date: use now as end and try windows 30 then 60 days
            end_date = datetime.utcnow()
            window_days_candidates = [30, 60]
            cloud_candidates = []
            if max_cloud is not None:
                try:
                    cloud_candidates.append(int(max_cloud))
                except Exception:
                    pass
            cloud_candidates += []
            seen = set()
            cc_list = []
            for v in cloud_candidates:
                if v is None:
                    continue
                vv = max(0, min(100, int(v)))
                if vv not in seen:
                    seen.add(vv)
                    cc_list.append(vv)

            data = None
            for wd in window_days_candidates:
                start_date = end_date - timedelta(days=wd)
                time_interval_tuple = (start_date.strftime('%Y-%m-%d'), end_date.strftime('%Y-%m-%d'))
                tries = cc_list if cc_list else [100]
                for cc in tries:
                    try:
                        logger.debug(f"SH try date_window={time_interval_tuple} cc={cc}")
                        request = build_request(time_interval_tuple, cc)
                        dd = request.get_data()
                        if isinstance(dd, list) and len(dd) >= 1 and isinstance(dd[0], dict):
                            d0 = dd[0]
                            rgb = d0.get('default.tif') if d0.get('default.tif') is not None else d0.get('default')
                            ndw = d0.get('ndwi.tif') if d0.get('ndwi.tif') is not None else d0.get('ndwi')
                            valid_fraction = 0.0
                            if rgb is not None and hasattr(rgb, 'ndim'):
                                try:
                                    if rgb.ndim == 3:
                                        if rgb.shape[-1] >= 4:
                                            alpha = rgb[:, :, 3]
                                        elif rgb.shape[0] >= 4:
                                            alpha = rgb[3, :, :]
                                        else:
                                            alpha = None
                                        if alpha is not None and alpha.size > 0:
                                            valid_fraction = float((alpha > 0).sum()) / float(alpha.size)
                                except Exception:
                                    valid_fraction = 0.0
                            if rgb is not None and ndw is not None and valid_fraction > 0.001:
                                data = d0
                                acquisition_date = end_date.strftime('%Y-%m-%d')
                                try:
                                    s = getattr(rgb, 'shape', None)
                                except Exception:
                                    s = None
                                logger.info(f"SH found imagery date={acquisition_date} vf={valid_fraction:.4f} shape={s if s else 'n/a'}")
                            break
                    except Exception as e:
                        logger.debug(f"SH attempt failed: {e}")
                        continue
                if data is not None:
                    break
            if data is None:
                tries = cc_list if cc_list else [100]
                for d in range(1, 4):
                    test_dt = end_date - timedelta(days=d)
                    time_interval_tuple = (test_dt.strftime('%Y-%m-%d'), test_dt.strftime('%Y-%m-%d'))
                    for cc in tries:
                        try:
                            logger.debug(f"SH try nearest date={time_interval_tuple} cc={cc}")
                            request = build_request(time_interval_tuple, cc)
                            dd = request.get_data()
                            if isinstance(dd, list) and len(dd) >= 1 and isinstance(dd[0], dict):
                                d0 = dd[0]
                                rgb = d0.get('default.tif') if d0.get('default.tif') is not None else d0.get('default')
                                ndw = d0.get('ndwi.tif') if d0.get('ndwi.tif') is not None else d0.get('ndwi')
                                valid_fraction = 0.0
                                if rgb is not None and hasattr(rgb, 'ndim'):
                                    try:
                                        if rgb.ndim == 3:
                                            if rgb.shape[-1] >= 4:
                                                alpha = rgb[:, :, 3]
                                            elif rgb.shape[0] >= 4:
                                                alpha = rgb[3, :, :]
                                            else:
                                                alpha = None
                                            if alpha is not None and alpha.size > 0:
                                                valid_fraction = float((alpha > 0).sum()) / float(alpha.size)
                                    except Exception:
                                        valid_fraction = 0.0
                                if rgb is not None and ndw is not None and valid_fraction > 0.001:
                                    data = d0
                                    acquisition_date = test_dt.strftime('%Y-%m-%d')
                                    try:
                                        s = getattr(rgb, 'shape', None)
                                    except Exception:
                                        s = None
                                    logger.info(f"SH selected nearest date={acquisition_date} vf={valid_fraction:.4f} shape={s if s else 'n/a'}")
                                break
                        except Exception as e:
                            logger.debug(f"SH attempt failed: {e}")
                            continue
                    if data is not None:
                        break

        # Validate data before proceeding
        if not isinstance(data, dict):
            raise ValueError("No imagery found for the selected time window and cloud coverage filter.")
        rgb_present = (data.get('default.tif') is not None) or (data.get('default') is not None)
        ndwi_present = (data.get('ndwi.tif') is not None) or (data.get('ndwi') is not None)
        if not rgb_present or not ndwi_present:
            raise ValueError("No imagery found for the selected time window and cloud coverage filter.")


        try:
            os.makedirs(output_dir, exist_ok=True)
            logger.info(f"Saving outputs to {output_dir}")

            rgb_data = data.get('default.tif') if data.get('default.tif') is not None else data.get('default')
            ndwi_data = data.get('ndwi.tif') if data.get('ndwi.tif') is not None else data.get('ndwi')
            try:
                rgb_shape_before = getattr(rgb_data, 'shape', None)
            except Exception:
                rgb_shape_before = None
            if rgb_data.ndim == 3 and rgb_data.shape[0] == 4 and (rgb_data.shape[-1] != 4):
                rgb_data = np.transpose(rgb_data, (1, 2, 0))
            try:
                rgb_shape_after = getattr(rgb_data, 'shape', None)
            except Exception:
                rgb_shape_after = None
            logger.debug(f"RGB shape before={rgb_shape_before} after={rgb_shape_after}")

            # Write GeoTIFFs with georeferencing
            transform = from_bounds(minx, miny, maxx, maxy, width=rgb_data.shape[1], height=rgb_data.shape[0])

            rgb_tif_path = os.path.join(output_dir, 'sentinel_rgb.tif')
            with rasterio.open(
                rgb_tif_path,
                'w',
                driver='GTiff',
                height=rgb_data.shape[0],
                width=rgb_data.shape[1],
                count=4,
                dtype='float32',
                crs='EPSG:4326',
                transform=transform,
            ) as dst:
                # R,G,B
                dst.write(rgb_data[:, :, 0], 1)
                dst.write(rgb_data[:, :, 1], 2)
                dst.write(rgb_data[:, :, 2], 3)
                # Alpha as 0..1, store as float32 as well
                dst.write(rgb_data[:, :, 3], 4)

            ndwi_tif_path = os.path.join(output_dir, 'ndwi.tif')
            try:
                ndwi_shape_before = getattr(ndwi_data, 'shape', None)
            except Exception:
                ndwi_shape_before = None
            if ndwi_data.ndim == 3:
                if ndwi_data.shape[2] >= 1:
                    ndwi_2d = ndwi_data[:, :, 0]
                elif ndwi_data.shape[0] == 1:
                    ndwi_2d = ndwi_data[0, :, :]
                else:
                    ndwi_2d = np.squeeze(ndwi_data)
            else:
                ndwi_2d = ndwi_data
            try:
                ndwi_shape_after = getattr(ndwi_2d, 'shape', None)
            except Exception:
                ndwi_shape_after = None
            logger.debug(f"NDWI shape before={ndwi_shape_before} after={ndwi_shape_after}")
            with rasterio.open(
                ndwi_tif_path,
                'w',
                driver='GTiff',
                height=ndwi_2d.shape[0],
                width=ndwi_2d.shape[1],
                count=1,
                dtype='float32',
                crs='EPSG:4326',
                transform=transform,
            ) as dst:
                dst.write(ndwi_2d, 1)

            rgb_png_path = os.path.join(output_dir, 'sentinel_rgb.png')
            rgb = rgb_data[:, :, :3]
            alpha = rgb_data[:, :, 3]
            m = alpha > 0
            rgb_adj = rgb.copy()
            try:
                stats = []
                for c in range(3):
                    vals = rgb[:, :, c][m]
                    if vals.size > 0:
                        p2 = float(np.percentile(vals, 2))
                        p98 = float(np.percentile(vals, 98))
                        if p98 > p2 + 1e-6:
                            rgb_adj[:, :, c] = np.clip((rgb[:, :, c] - p2) / (p98 - p2), 0.0, 1.0)
                        stats.append((p2, p98))
                if len(stats) == 3:
                    logger.debug(f"auto_contrast p2,p98 R={stats[0]} G={stats[1]} B={stats[2]}")
            except Exception as e:
                logger.debug(f"auto_contrast skipped: {e}")
            try:
                gamma = 0.9
                rgb_adj = np.clip(rgb_adj, 0.0, 1.0) ** gamma
            except Exception:
                pass
            rgb_uint8 = np.clip(rgb_adj * 255.0, 0, 255).astype(np.uint8)
            alpha_uint8 = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
            rgba = np.dstack([rgb_uint8, alpha_uint8])
            Image.fromarray(rgba, mode='RGBA').save(rgb_png_path)

            rgb_jpg_path = os.path.join(output_dir, 'sentinel_rgb.jpg')
            try:
                alpha_f = np.clip(alpha, 0.0, 1.0)
                rgb_blend = rgb_adj * alpha_f[:, :, None] + (1.0 - alpha_f[:, :, None]) * 1.0  # white background
                rgb_jpg_uint8 = np.clip(rgb_blend * 255.0, 0, 255).astype(np.uint8)
            except Exception:
                rgb_jpg_uint8 = rgb_uint8
            Image.fromarray(rgb_jpg_uint8, mode='RGB').save(rgb_jpg_path, format='JPEG', quality=95, subsampling=0, optimize=True)
            logger.info(f"Saved files rgb_tif={rgb_tif_path} ndwi_tif={ndwi_tif_path} rgb_png={rgb_png_path} rgb_jpg={rgb_jpg_path} bounds={minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}")

            bounds = [[miny, minx], [maxy, maxx]]  # for Leaflet imageOverlay

            return {
                'rgb_tif_path': rgb_tif_path,
                'ndwi_tif_path': ndwi_tif_path,
                'rgb_png_path': rgb_png_path,
                'rgb_jpg_path': rgb_jpg_path,
                'bounds': bounds,
                'acquisition_date': acquisition_date,
            }

        except Exception as e:
            logger.exception(f"Error downloading Sentinel-2 data: {e}")
            raise
