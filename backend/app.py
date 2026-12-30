"""Flask application factory."""
import gzip
import math
import os
import numpy as np
import pandas as pd
from flask import Flask, request, send_from_directory
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
from backend.utils.validators import DATASET_TOO_LARGE_MESSAGE
from .routes import upload, analysis, cleaning, visualization, comparison, reports


def _sanitize_for_json(obj):
    """Recursively replace non-finite floats (Inf/-Inf/NaN) and numpy/pandas scalars with JSON-safe types."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, dict):
        return {str(k): _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, (pd.Timestamp,)):
        return None if pd.isna(obj) else obj.isoformat()
    if obj is pd.NA:
        return None
    try:
        if pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    return obj


class SafeJSONProvider(DefaultJSONProvider):
    """Strict RFC-8259 JSON provider that converts NaN/Infinity to null instead of invalid JS tokens."""

    def dumps(self, obj, **kwargs):
        kwargs.setdefault("allow_nan", False)
        return super().dumps(_sanitize_for_json(obj), **kwargs)


def create_app():
    app = Flask(
        __name__,
        static_folder=os.path.join(os.path.dirname(__file__), "..", "frontend"),
        static_url_path="/static",
    )
    app.json_provider_class = SafeJSONProvider
    app.json = SafeJSONProvider(app)
    # Defaults tuned for Render 512 MB free tier; run.py overrides higher for local desktop execution.
    max_upload_mb = int(os.environ.get("MAX_UPLOAD_MB", 50))
    max_dataset_cells = int(os.environ.get("MAX_DATASET_CELLS", 1_500_000))
    max_dataset_memory_mb = float(os.environ.get("MAX_DATASET_MEMORY_MB", 120))
    app.config["MAX_UPLOAD_MB"] = max_upload_mb
    app.config["MAX_DATASET_CELLS"] = max_dataset_cells
    app.config["MAX_DATASET_MEMORY_MB"] = max_dataset_memory_mb
    app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", os.urandom(24).hex())
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    app.config["UPLOAD_FOLDER"] = os.environ.get("CLEANCORE_UPLOAD_FOLDER") or os.path.join(project_root, "uploads")
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    app.config["REPORTS_FOLDER"] = os.path.join(project_root, "generated_reports")
    os.makedirs(app.config["REPORTS_FOLDER"], exist_ok=True)

    CORS(app)

    # Register blueprints
    app.register_blueprint(upload.bp)
    app.register_blueprint(analysis.bp)
    app.register_blueprint(cleaning.bp)
    app.register_blueprint(visualization.bp)
    app.register_blueprint(comparison.bp)
    app.register_blueprint(reports.bp)

    @app.route("/")
    def index():
        return send_from_directory(
            os.path.join(os.path.dirname(__file__), "..", "frontend"),
            "index.html",
        )

    @app.errorhandler(413)
    def too_large(e):
        return {"error": DATASET_TOO_LARGE_MESSAGE, "code": "DATASET_TOO_LARGE"}, 413

    @app.errorhandler(Exception)
    def handle_unexpected_error(e):
        if isinstance(e, HTTPException):
            return {"error": e.description or "Request error."}, e.code
        app.logger.exception("Unhandled server exception")
        return {
            "error": "The server encountered an unexpected error processing this request. Please retry in a moment."
        }, 500

    @app.after_request
    def add_no_cache_and_gzip(response):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"

        accept_enc = request.headers.get("Accept-Encoding", "").lower()
        if (
            "gzip" in accept_enc
            and not response.direct_passthrough
            and "Content-Encoding" not in response.headers
            and response.mimetype in ("application/json", "text/html", "text/css", "application/javascript")
        ):
            raw = response.get_data()
            if len(raw) >= 512:
                compressed = gzip.compress(raw, compresslevel=5)
                if len(compressed) < len(raw):
                    response.set_data(compressed)
                    response.headers["Content-Encoding"] = "gzip"
                    response.headers["Vary"] = "Accept-Encoding"
                    response.headers["Content-Length"] = str(len(compressed))
        return response

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(host="127.0.0.1", port=5000, debug=True)


