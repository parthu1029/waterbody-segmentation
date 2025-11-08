import os
import logging
import numpy as np
try:
    import importlib
    tf = importlib.import_module("tensorflow")
except Exception:
    tf = None
import rasterio
from PIL import Image
import io
from time import perf_counter

logger = logging.getLogger(__name__)

def dice_coef(y_true, y_pred, smooth=1.0):
    y_true_f = tf.reshape(y_true, [-1])
    y_pred_f = tf.reshape(y_pred, [-1])
    y_pred_f = tf.cast(y_pred_f > 0.5, tf.float32)
    inter = tf.reduce_sum(y_true_f * y_pred_f)
    return (2.0 * inter + smooth) / (tf.reduce_sum(y_true_f) + tf.reduce_sum(y_pred_f) + smooth)

def iou_metric(y_true, y_pred, smooth=1.0):
    y_true_f = tf.reshape(y_true, [-1])
    y_pred_f = tf.reshape(y_pred, [-1])
    y_pred_f = tf.cast(y_pred_f > 0.5, tf.float32)
    inter = tf.reduce_sum(y_true_f * y_pred_f)
    union = tf.reduce_sum(y_true_f) + tf.reduce_sum(y_pred_f) - inter
    return (inter + smooth) / (union + smooth)

_bce = None if tf is None else tf.keras.losses.BinaryCrossentropy()
def dice_loss(y_true, y_pred, smooth=1.0):
    y_true_f = tf.reshape(y_true, [-1])
    y_pred_f = tf.reshape(y_pred, [-1])
    inter = tf.reduce_sum(y_true_f * y_pred_f)
    return 1.0 - ((2.0 * inter + smooth) / (tf.reduce_sum(y_true_f) + tf.reduce_sum(y_pred_f) + smooth))

def bce_dice_loss(y_true, y_pred):
    return (_bce(y_true, y_pred) if _bce is not None else 0.0) + dice_loss(y_true, y_pred)

class ModelInference:
    """Handles model loading and inference for water segmentation"""
    
    def __init__(self, model_path):
        """
        Initialize the model inference service.
        
        Args:
            model_path: Path to the saved TensorFlow model
        """
        self.model_path = model_path
        self.model = None
        self.input_size = (256, 256)  # Expected input size for the model
        
        # Load the model
        self._load_model()
    
    def _load_model(self):
        """Load the TensorFlow model"""
        try:
            if tf is None:
                logger.warning("TensorFlow not available; skipping model load. Falling back to NDWI threshold.")
                self.model = None
                return
            if not os.path.exists(self.model_path):
                logger.warning(f"Model not found at {self.model_path}")
                return
                
            self.model = tf.keras.models.load_model(
                self.model_path,
                custom_objects={
                    "bce_dice_loss": bce_dice_loss,
                    "dice_coef": dice_coef,
                    "iou_metric": iou_metric,
                },
                compile=False,
            )
            logger.info(f"Model loaded successfully from {self.model_path}")
            try:
                self.model.summary(print_fn=lambda s: logger.info(s))
            except Exception:
                pass
            
        except Exception as e:
            logger.exception(f"Error loading model: {e}")
            self.model = None
    
    def preprocess_image(self, image_path):
        """
        Preprocess the input image for the model.
        
        Args:
            image_path: Path to the input image (GeoTIFF)
            
        Returns:
            Preprocessed image as a numpy array
        """
        try:
            logger.info(f"preprocess open {image_path}")
            with rasterio.open(image_path) as src:
                image = src.read([1, 2, 3])
                logger.debug(f"read bands shape={image.shape}")

                # Convert to float32
                image = image.astype(np.float32)

                # If values look like 0..255, normalize to 0..1. If already 0..1, keep.
                max_val = float(image.max()) if image.size > 0 else 1.0
                if max_val > 1.5:
                    image = image / 255.0

                # Transpose to (H,W,C)
                image = np.transpose(image, (1, 2, 0))

                # Resize to model input size (requires TensorFlow)
                if tf is None:
                    raise RuntimeError("TensorFlow not available to preprocess image for model")
                image = tf.image.resize(image, self.input_size)

                # Add batch dimension
                image = tf.expand_dims(image, axis=0)

                logger.info(f"preprocess done out_shape={tuple(image.shape)}")
                return image
                
        except Exception as e:
            logger.exception(f"Error preprocessing image: {e}")
            raise
    
    def predict(self, image):
        """
        Run inference on the input image.
        
        Args:
            image: Preprocessed input image
            
        Returns:
            Segmentation mask as a numpy array
        """
        if self.model is None:
            raise ValueError("Model not loaded. Cannot perform inference.")
            
        try:
            t0 = perf_counter()
            logger.info("inference predict start")
            prediction = self.model.predict(image, verbose=1)
            logger.info(f"inference predict done in {perf_counter()-t0:.2f}s")
            
            # Remove batch dimension and get the first (and only) prediction
            mask = prediction[0]
            
            # Apply threshold to get binary mask (adjust threshold as needed)
            binary_mask = (mask > 0.5).astype(np.uint8)
            
            return binary_mask
            
        except Exception as e:
            logger.exception(f"Error during prediction: {e}")
            raise
    
    @staticmethod
    def save_mask_as_png(mask, output_path):
        """
        Save the segmentation mask as a PNG file.
        
        Args:
            mask: Segmentation mask as a numpy array
            output_path: Path to save the output PNG
        """
        try:
            # Convert to uint8 and scale to 0-255
            mask_uint8 = (mask * 255).astype(np.uint8)
            
            # Convert to PIL Image and save
            mask_image = Image.fromarray(mask_uint8.squeeze(), mode='L')
            mask_image.save(output_path, 'PNG')
            
            logger.info(f"Mask saved to {output_path}")
            
        except Exception as e:
            logger.exception(f"Error saving mask: {e}")
            raise

    @staticmethod
    def save_mask_as_overlay_png(mask, output_path, color=(0, 150, 255, 255)):
        """
        Save a binary mask as a transparent overlay PNG, coloring water pixels.

        Args:
            mask: Binary segmentation mask (H,W) or (H,W,1) with values {0,1}
            output_path: Output path for PNG
            color: RGBA tuple for water pixels
        """
        try:
            m = mask.squeeze().astype(np.uint8)
            h, w = m.shape
            rgba = np.zeros((h, w, 4), dtype=np.uint8)
            rgba[m > 0, 0] = color[0]
            rgba[m > 0, 1] = color[1]
            rgba[m > 0, 2] = color[2]
            rgba[m > 0, 3] = color[3]
            Image.fromarray(rgba, mode='RGBA').save(output_path, 'PNG')
            logger.info(f"Overlay mask saved to {output_path}")
        except Exception as e:
            logger.exception(f"Error saving overlay mask: {e}")
            raise
    
    def calculate_water_statistics(self, mask, pixel_size=10):
        """
        Calculate water statistics from the segmentation mask.
        
        Args:
            mask: Segmentation mask as a numpy array
            pixel_size: Size of each pixel in meters
            
        Returns:
            Dictionary containing water statistics
        """
        try:
            # Calculate pixel areas
            pixel_area = (pixel_size ** 2) / 1e6  # Convert to km²
            
            # Count water pixels
            water_pixels = np.sum(mask > 0)
            total_pixels = mask.size
            
            # Calculate areas
            water_area = water_pixels * pixel_area
            total_area = total_pixels * pixel_area
            water_percentage = (water_pixels / total_pixels) * 100 if total_pixels > 0 else 0
            
            return {
                'water_pixels': int(water_pixels),
                'total_pixels': int(total_pixels),
                'water_area_km2': float(water_area),
                'total_area_km2': float(total_area),
                'water_percentage': float(water_percentage)
            }
            
        except Exception as e:
            print(f"Error calculating water statistics: {str(e)}")
            return {
                'water_pixels': 0,
                'total_pixels': 0,
                'water_area_km2': 0.0,
                'total_area_km2': 0.0,
                'water_percentage': 0.0
            }
