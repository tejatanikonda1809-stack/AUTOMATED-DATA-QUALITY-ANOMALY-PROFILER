"""Flask application factory."""
import math
import os
import numpy as np
import pandas as pd
from flask import Flask, send_from_directory
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS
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
    max_upload_mb = int(os.environ.get("MAX_UPLOAD_MB", 100))
    app.config["MAX_UPLOAD_MB"] = max_upload_mb
    app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", os.urandom(24).hex())
    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    app.config["UPLOAD_FOLDER"] = os.path.join(project_root, "uploads")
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
        limit_mb = app.config.get("MAX_UPLOAD_MB", 100)
        return {"error": f"File is too large. Maximum supported upload size is {limit_mb} MB."}, 413

    @app.after_request
    def add_no_cache_headers(response):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    return app


if __name__ == "__main__":
    app = create_app()
    app.run(host="127.0.0.1", port=5000, debug=True)


