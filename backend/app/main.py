from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import os
import logging
from logging.handlers import TimedRotatingFileHandler

from .core.config import settings
from .api.api_v1.api import api_router
from .db.connection import init_db

# Create necessary directories
os.makedirs(settings.INPUT_DIR, exist_ok=True)
os.makedirs(settings.OUTPUT_DIR, exist_ok=True)

level = logging.DEBUG if settings.DEBUG else logging.INFO
# Put logs at project root to avoid reload triggers inside backend/
logs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'logs')
os.makedirs(logs_dir, exist_ok=True)
log_file = os.path.join(logs_dir, 'app.log')
file_handler = TimedRotatingFileHandler(log_file, when='midnight', backupCount=7, encoding='utf-8')
file_handler.setLevel(level)
file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

root_logger = logging.getLogger()
root_logger.handlers.clear()
root_logger.setLevel(level)
root_logger.addHandler(file_handler)

for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    lg = logging.getLogger(name)
    lg.handlers.clear()
    lg.setLevel(level)
    lg.addHandler(file_handler)
    lg.propagate = False

# Reduce noisy third-party loggers
logging.getLogger("sentinelhub").setLevel(logging.INFO if level <= logging.INFO else level)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("watchfiles").setLevel(logging.WARNING)

app = FastAPI(
    title=settings.PROJECT_NAME,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

# Set up CORS
if settings.BACKEND_CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin) for origin in settings.BACKEND_CORS_ORIGINS],
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include API router
app.include_router(api_router, prefix=settings.API_V1_STR)

# Mount static files from configured output directory
app.mount("/static", StaticFiles(directory=settings.OUTPUT_DIR), name="static")

@app.get("/")
async def root():
    return {"message": "Waterbody Segmentation API is running"}

@app.on_event("startup")
def on_startup():
    try:
      init_db()
    except Exception as e:
      # In debug, it's useful to see this in logs, but avoid crashing startup
      logging.error(f"DB init error: {e}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
