"""Upload routes for CSV and Excel files (disk-staged with optional async background processing)."""
import gc
import os
import uuid
from flask import Blueprint, request, jsonify, current_app
from backend.services import session_manager as sm
from backend.services import job_manager as jm
from backend.services.file_handler import (
    read_csv_path,
    read_excel_sheets_path,
    read_excel_sheet,
    read_excel_sheet_path,
    validate_dataset_limits,
)
from backend.utils.validators import (
    allowed_file,
    safe_filename,
    DatasetTooLargeError,
    DATASET_TOO_LARGE_MESSAGE,
)

bp = Blueprint("upload", __name__, url_prefix="/api")


def _get_session_id():
    sid = (
        request.headers.get("X-Session-Id")
        or request.args.get("session_id")
        or (request.form.get("session_id") if request.form else None)
    )
    if request.is_json and request.json:
        sid = sid or request.json.get("session_id")
    if not sid or not sm.get_session(sid):
        sid = sm.new_session()
    return sid


def _is_async_requested() -> bool:
    if request.is_json and request.json:
        val = request.json.get("async")
        return val is True or str(val).lower() in ("true", "1", "yes")
    if request.form:
        val = request.form.get("async", "")
        return str(val).lower() in ("true", "1", "yes")
    val = request.args.get("async", "")
    return str(val).lower() in ("true", "1", "yes")


def _safe_remove(path: str):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _preview(df, n=10):
    from backend.utils.df_utils import df_to_records
    return df_to_records(df, max_rows=n)


def _process_csv_job(
    sid: str,
    dataset_key: str,
    saved_path: str,
    filename: str,
    size_mb: float,
    progress_cb=None,
    max_cells: int | None = None,
    max_memory_mb: float | None = None,
):
    """Parse uploaded CSV from disk, store dataset in session, and run full analysis."""
    df = None
    try:
        if progress_cb:
            progress_cb(status="parsing", progress=25, stage="parsing", message=f"Parsing CSV dataset '{filename}'...")
        df = read_csv_path(saved_path, max_cells=max_cells)
        if len(df) == 0:
            raise ValueError("The CSV file contains no data rows.")

        validate_dataset_limits(df, max_cells=max_cells, max_memory_mb=max_memory_mb)

        source_info = {
            "type": "csv",
            "filename": filename,
            "size_mb": size_mb,
            "rows": len(df),
            "cols": len(df.columns),
        }
        sm.set_original(sid, dataset_key, df, source_info, take_ownership=True)
    finally:
        # Original DataFrame is preserved compressed on disk in session_manager; temporary CSV is no longer needed
        _safe_remove(saved_path)

    if progress_cb:
        progress_cb(
            status="analyzing",
            progress=65,
            stage="analyzing",
            message=f"Analyzing {len(df):,} rows × {len(df.columns)} columns for data quality & anomalies...",
        )

    from backend.analysis import run_full_analysis
    analysis_res = run_full_analysis(df)
    sm.set_analysis(sid, dataset_key, analysis_res)
    sm.set_original_analysis(sid, dataset_key, analysis_res)
    columns = list(df.columns)
    dtypes = {c: str(df[c].dtype) for c in columns}
    preview_rows = _preview(df)
    del df

    payload = {
        "session_id": sid,
        "dataset": dataset_key,
        "file_type": "csv",
        "source_info": source_info,
        "columns": columns,
        "dtypes": dtypes,
        "analysis_ready": True,
        "preview": preview_rows,
    }
    if progress_cb:
        progress_cb(
            status="completed",
            progress=100,
            stage="completed",
            message=f"CSV dataset '{filename}' loaded and analyzed successfully.",
            result=payload,
        )
        return payload
    payload["analysis"] = sm.get_analysis(sid, dataset_key, summary=True)
    return payload


def _process_excel_inspect_job(sid: str, dataset_key: str, saved_path: str, filename: str, size_mb: float, progress_cb=None):
    """Inspect uploaded Excel workbook worksheets on disk without loading full bytes into RAM."""
    if progress_cb:
        progress_cb(
            status="parsing",
            progress=35,
            stage="inspecting",
            message=f"Inspecting worksheets in '{filename}'...",
        )
    try:
        sheets = read_excel_sheets_path(saved_path)
    except Exception:
        _safe_remove(saved_path)
        raise

    if not sheets:
        _safe_remove(saved_path)
        raise ValueError("No worksheets found in this Excel file.")

    sm.set_upload_file(sid, dataset_key, saved_path, filename, size_mb)

    payload = {
        "session_id": sid,
        "dataset": dataset_key,
        "file_type": "excel",
        "filename": filename,
        "size_mb": size_mb,
        "sheets": sheets,
    }
    if progress_cb:
        progress_cb(
            status="completed",
            progress=100,
            stage="completed",
            message=f"Found {len(sheets)} worksheet(s) in '{filename}'.",
            result=payload,
        )
    return payload


def _process_excel_sheet_job(
    sid: str,
    dataset_key: str,
    sheet: str,
    saved_path: str | None,
    legacy_bytes: bytes | None,
    filename: str,
    size_mb: float,
    progress_cb=None,
    max_cells: int | None = None,
    max_memory_mb: float | None = None,
):
    """Stream selected Excel worksheet into DataFrame, store in session, and run analysis."""
    if progress_cb:
        progress_cb(
            status="parsing",
            progress=25,
            stage="parsing",
            message=f"Reading Excel worksheet '{sheet}' from '{filename}'...",
        )

    if saved_path and os.path.exists(saved_path):
        df = read_excel_sheet_path(saved_path, sheet, max_cells=max_cells)
    elif legacy_bytes is not None:
        df = read_excel_sheet(legacy_bytes, sheet, max_cells=max_cells)
    else:
        raise ValueError("Excel file data not found on server. Please re-upload the file.")

    if len(df) == 0:
        raise ValueError(f"Worksheet '{sheet}' contains no data rows.")

    validate_dataset_limits(df, max_cells=max_cells, max_memory_mb=max_memory_mb)

    source_info = {
        "type": "excel",
        "filename": filename,
        "sheet": sheet,
        "size_mb": size_mb,
        "rows": len(df),
        "cols": len(df.columns),
    }
    sm.set_original(sid, dataset_key, df, source_info, take_ownership=True)

    if progress_cb:
        progress_cb(
            status="analyzing",
            progress=65,
            stage="analyzing",
            message=f"Analyzing {len(df):,} rows × {len(df.columns)} columns for data quality & anomalies...",
        )

    from backend.analysis import run_full_analysis
    analysis_res = run_full_analysis(df)
    sm.set_analysis(sid, dataset_key, analysis_res)
    sm.set_original_analysis(sid, dataset_key, analysis_res)
    columns = list(df.columns)
    dtypes = {c: str(df[c].dtype) for c in columns}
    preview_rows = _preview(df)
    del df

    payload = {
        "session_id": sid,
        "dataset": dataset_key,
        "file_type": "excel",
        "source_info": source_info,
        "columns": columns,
        "dtypes": dtypes,
        "analysis_ready": True,
        "preview": preview_rows,
    }
    if progress_cb:
        progress_cb(
            status="completed",
            progress=100,
            stage="completed",
            message=f"Worksheet '{sheet}' loaded and analyzed successfully.",
            result=payload,
        )
        return payload
    payload["analysis"] = sm.get_analysis(sid, dataset_key, summary=True)
    return payload


@bp.route("/session/new", methods=["POST"])
def new_session():
    sid = sm.new_session()
    return jsonify({"session_id": sid})


@bp.route("/upload/config", methods=["GET"])
def upload_config():
    return jsonify({
        "max_upload_mb": current_app.config.get("MAX_UPLOAD_MB", 50),
        "max_dataset_cells": current_app.config.get("MAX_DATASET_CELLS", 1_500_000),
        "max_dataset_memory_mb": current_app.config.get("MAX_DATASET_MEMORY_MB", 120),
        "allowed_extensions": ["csv", "xlsx", "xls"],
    })


@bp.route("/upload/file", methods=["POST"])
def upload_file():
    """Unified file upload endpoint for Excel (.xlsx/.xls) and CSV (.csv).

    Supports both synchronous mode (default for existing API tests) and asynchronous
    background processing mode when form field `async=true` is supplied.
    """
    sid = _get_session_id()
    dataset_key = request.form.get("dataset", "single")
    is_async = _is_async_requested()

    if "file" not in request.files:
        return jsonify({"error": "No file provided in request."}), 400

    file = request.files["file"]
    if not file or not file.filename:
        return jsonify({"error": "No file selected."}), 400

    filename = safe_filename(file.filename)
    if not allowed_file(filename):
        return jsonify({"error": f"Unsupported file format '{filename}'. Supported formats: XLSX, XLS, CSV."}), 400

    ext = filename.rsplit(".", 1)[1].lower()
    upload_folder = current_app.config["UPLOAD_FOLDER"]
    max_cells = current_app.config.get("MAX_DATASET_CELLS")
    max_memory_mb = current_app.config.get("MAX_DATASET_MEMORY_MB")
    os.makedirs(upload_folder, exist_ok=True)
    saved_path = os.path.join(upload_folder, f"{sid}_{dataset_key}_{uuid.uuid4().hex}.{ext}")

    try:
        # Stream upload directly to disk instead of loading large raw byte buffers in RAM
        file.save(saved_path)
        size_bytes = os.path.getsize(saved_path)
        if size_bytes == 0:
            _safe_remove(saved_path)
            return jsonify({"error": "The uploaded file is empty (0 bytes)."}), 400

        size_mb = round(size_bytes / (1024 * 1024), 2)

        if is_async:
            job_type = "excel_inspect" if ext in ("xlsx", "xls") else "csv_upload"
            job_id = jm.create_job(sid, dataset_key, job_type)
            jm.update_job(
                job_id,
                status="queued",
                progress=15,
                stage="uploaded",
                message=f"Uploaded '{filename}' ({size_mb:.2f} MB). Starting processing...",
            )

            def _worker():
                def _cb(**kwargs):
                    jm.update_job(job_id, **kwargs)
                if ext == "csv":
                    _process_csv_job(
                        sid, dataset_key, saved_path, filename, size_mb,
                        progress_cb=_cb, max_cells=max_cells, max_memory_mb=max_memory_mb,
                    )
                else:
                    _process_excel_inspect_job(sid, dataset_key, saved_path, filename, size_mb, progress_cb=_cb)

            jm.start_background_job(job_id, _worker)
            return jsonify({
                "job_id": job_id,
                "session_id": sid,
                "dataset": dataset_key,
                "file_type": "excel" if ext in ("xlsx", "xls") else "csv",
                "filename": filename,
                "size_mb": size_mb,
                "status": "queued",
            }), 202

        # Synchronous compatibility path
        if ext == "csv":
            return jsonify(
                _process_csv_job(
                    sid, dataset_key, saved_path, filename, size_mb,
                    max_cells=max_cells, max_memory_mb=max_memory_mb,
                )
            )
        return jsonify(_process_excel_inspect_job(sid, dataset_key, saved_path, filename, size_mb))

    except DatasetTooLargeError as e:
        _safe_remove(saved_path)
        gc.collect()
        return jsonify({"error": str(e), "code": "DATASET_TOO_LARGE"}), 413
    except Exception as e:
        _safe_remove(saved_path)
        current_app.logger.exception("File upload error")
        return jsonify({"error": f"Unable to parse file: {str(e)}"}), 400


@bp.route("/upload/excel/load", methods=["POST"])
def load_excel_sheet():
    """Load a specific sheet from a previously uploaded Excel workbook."""
    data = request.json or {}
    sid = data.get("session_id") or _get_session_id()
    dataset_key = data.get("dataset", "single")
    sheet = data.get("sheet")
    is_async = _is_async_requested()

    if not sheet:
        return jsonify({"error": "Sheet name is required."}), 400

    upload_info = sm.get_upload_file(sid, dataset_key)
    saved_path = upload_info.get("path")
    legacy_bytes = upload_info.get("bytes")
    if (not saved_path or not os.path.exists(saved_path)) and legacy_bytes is None:
        return jsonify({"error": "Excel file data not found in session. Please re-upload the file."}), 400

    filename = upload_info.get("filename", "workbook.xlsx")
    size_mb = upload_info.get("size_mb", 0)
    max_cells = current_app.config.get("MAX_DATASET_CELLS")
    max_memory_mb = current_app.config.get("MAX_DATASET_MEMORY_MB")

    if is_async:
        job_id = jm.create_job(sid, dataset_key, "excel_load")
        jm.update_job(
            job_id,
            status="queued",
            progress=15,
            stage="queued",
            message=f"Queued loading worksheet '{sheet}'...",
        )

        def _worker():
            def _cb(**kwargs):
                jm.update_job(job_id, **kwargs)
            _process_excel_sheet_job(
                sid, dataset_key, sheet, saved_path, legacy_bytes, filename, size_mb,
                progress_cb=_cb, max_cells=max_cells, max_memory_mb=max_memory_mb,
            )

        jm.start_background_job(job_id, _worker)
        return jsonify({
            "job_id": job_id,
            "session_id": sid,
            "dataset": dataset_key,
            "sheet": sheet,
            "status": "queued",
        }), 202

    try:
        return jsonify(
            _process_excel_sheet_job(
                sid, dataset_key, sheet, saved_path, legacy_bytes, filename, size_mb,
                max_cells=max_cells, max_memory_mb=max_memory_mb,
            )
        )
    except DatasetTooLargeError as e:
        gc.collect()
        return jsonify({"error": str(e), "code": "DATASET_TOO_LARGE"}), 413
    except Exception as e:
        current_app.logger.exception("Excel sheet load error")
        return jsonify({"error": f"Unable to load sheet '{sheet}': {str(e)}"}), 400


@bp.route("/upload/status/<job_id>", methods=["GET"])
def upload_job_status(job_id: str):
    """Return status, progress percentage, stage message, and completion payload for a job."""
    job = jm.get_job(job_id)
    if not job:
        return jsonify({"error": "Upload processing job not found or expired."}), 404
    if job["status"] == "failed" and job.get("status_code") == 413:
        return jsonify(job), 413
    return jsonify(job)
