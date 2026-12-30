"""Entry point for the Automated Data Quality & Anomaly Profiler."""
import os
from backend.app import create_app


if __name__ == "__main__":
    # Local runs have full desktop RAM available; keep generous defaults unless overridden.
    os.environ.setdefault("MAX_DATASET_CELLS", "15000000")
    os.environ.setdefault("MAX_DATASET_MEMORY_MB", "512")
    os.environ.setdefault("MAX_UPLOAD_MB", "200")
    app = create_app()
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "true").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug)
else:
    # WSGI servers (e.g. gunicorn run:app on Render 512 MB) inherit 512 MB-safe defaults in app.py.
    app = create_app()
