"""Tests for Item 59: safe limits, 413 handling, single RAM DataFrame copy, caching, pagination, gzip, and job cleanup."""
import gzip
import io
import json
import os
import time
import openpyxl
import pandas as pd
import pytest

from backend.app import create_app
from backend.services import job_manager as jm
from backend.services import session_manager as sm
from backend.utils.validators import DATASET_TOO_LARGE_MESSAGE


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Route uploads/pickles into pytest tmp_path so tests leave zero artifacts in workspace."""
    monkeypatch.setenv("CLEANCORE_UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.delenv("MAX_DATASET_CELLS", raising=False)
    monkeypatch.delenv("MAX_DATASET_MEMORY_MB", raising=False)
    monkeypatch.delenv("MAX_UPLOAD_MB", raising=False)
    yield tmp_path


def _poll_until_done(client, job_id, timeout_s=15.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r = client.get(f"/api/upload/status/{job_id}")
        data = r.get_json()
        if r.status_code == 413 or data.get("status") in ("completed", "failed"):
            return r.status_code, data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish within {timeout_s}s")


def test_server_and_local_limit_defaults(isolated_env, monkeypatch):
    app_render = create_app()
    assert app_render.config["MAX_DATASET_CELLS"] == 1_500_000
    assert app_render.config["MAX_DATASET_MEMORY_MB"] == 120
    assert app_render.config["MAX_UPLOAD_MB"] == 50

    monkeypatch.setenv("MAX_DATASET_CELLS", "15000000")
    monkeypatch.setenv("MAX_DATASET_MEMORY_MB", "512")
    monkeypatch.setenv("MAX_UPLOAD_MB", "200")
    app_local = create_app()
    app_local.config["TESTING"] = True
    c = app_local.test_client()
    cfg = c.get("/api/upload/config").get_json()
    assert cfg["max_dataset_cells"] == 15_000_000
    assert cfg["max_dataset_memory_mb"] == 512
    assert cfg["max_upload_mb"] == 200


def test_oversized_csv_and_excel_rejected_with_413_clean_message(isolated_env, monkeypatch):
    monkeypatch.setenv("MAX_DATASET_CELLS", "100")
    app = create_app()
    app.config["TESTING"] = True
    app.config["UPLOAD_FOLDER"] = str(isolated_env)
    client = app.test_client()

    # 1. Sync CSV over cell limit -> HTTP 413 with clean message
    rows = "\n".join(f"{i},val_{i}" for i in range(120))
    csv_bytes = f"id,val\n{rows}\n".encode("utf-8")
    r_sync = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(csv_bytes), "big.csv"), "dataset": "single"},
        content_type="multipart/form-data",
    )
    assert r_sync.status_code == 413
    j_sync = r_sync.get_json()
    assert j_sync["error"] == DATASET_TOO_LARGE_MESSAGE
    assert "Traceback" not in r_sync.get_data(as_text=True)

    # 2. Async CSV over cell limit -> status endpoint returns HTTP 413 with clean message
    r_async = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(csv_bytes), "big_async.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
    )
    assert r_async.status_code == 202
    code, status_data = _poll_until_done(client, r_async.get_json()["job_id"])
    assert code == 413
    assert status_data["status"] == "failed"
    assert status_data["message"] == DATASET_TOO_LARGE_MESSAGE
    assert status_data["error"] == DATASET_TOO_LARGE_MESSAGE

    # 3. Excel worksheet over cell limit -> HTTP 413 on /api/upload/excel/load
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("Sheet1")
    ws.append(["id", "name"])
    for i in range(120):
        ws.append([i, f"item_{i}"])
    xls_buf = io.BytesIO()
    wb.save(xls_buf)
    wb.close()
    xls_buf.seek(0)

    r_xls = client.post(
        "/api/upload/file",
        data={"file": (xls_buf, "big.xlsx"), "dataset": "single"},
        content_type="multipart/form-data",
    )
    assert r_xls.status_code == 200
    sid = r_xls.get_json()["session_id"]
    try:
        r_sheet = client.post(
            "/api/upload/excel/load",
            json={"session_id": sid, "dataset": "single", "sheet": "Sheet1"},
        )
        assert r_sheet.status_code == 413
        assert r_sheet.get_json()["error"] == DATASET_TOO_LARGE_MESSAGE

        # Async Excel sheet load -> HTTP 413 on status endpoint
        r_sheet_async = client.post(
            "/api/upload/excel/load",
            json={"session_id": sid, "dataset": "single", "sheet": "Sheet1", "async": True},
        )
        assert r_sheet_async.status_code == 202
        sc, j_st = _poll_until_done(client, r_sheet_async.get_json()["job_id"])
        assert sc == 413
        assert j_st["error"] == DATASET_TOO_LARGE_MESSAGE
    finally:
        sm.delete_session(sid)


def test_memory_limit_rejection_returns_413(isolated_env, monkeypatch):
    monkeypatch.setenv("MAX_DATASET_CELLS", "1000000")
    monkeypatch.setenv("MAX_DATASET_MEMORY_MB", "0.002")
    app = create_app()
    app.config["TESTING"] = True
    app.config["UPLOAD_FOLDER"] = str(isolated_env)
    client = app.test_client()

    rows = "\n".join(f"{i},longer_string_payload_{i}" for i in range(150))
    csv_bytes = f"id,text\n{rows}\n".encode("utf-8")
    r = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(csv_bytes), "mem_heavy.csv"), "dataset": "single"},
        content_type="multipart/form-data",
    )
    assert r.status_code == 413
    assert r.get_json()["error"] == DATASET_TOO_LARGE_MESSAGE


def test_normal_400_row_dataset_memory_copies_cache_and_reset(isolated_env):
    app = create_app()
    app.config["TESTING"] = True
    app.config["UPLOAD_FOLDER"] = str(isolated_env)
    client = app.test_client()

    xlsx_path = os.path.join(os.path.dirname(__file__), "..", "cleancore_ds1_400rows_8cols.xlsx")
    assert os.path.exists(xlsx_path)

    with open(xlsx_path, "rb") as f:
        r_up = client.post(
            "/api/upload/file",
            data={"file": (io.BytesIO(f.read()), "ds1.xlsx"), "dataset": "single"},
            content_type="multipart/form-data",
        )
    assert r_up.status_code == 200
    sid = r_up.get_json()["session_id"]

    try:
        r_load = client.post(
            "/api/upload/excel/load",
            json={"session_id": sid, "dataset": "single", "sheet": r_up.get_json()["sheets"][0]},
        )
        assert r_load.status_code == 200
        init_score = r_load.get_json()["analysis"]["quality_score"]["score"]
        assert init_score == 75.7

        # Only 1 DataFrame copy retained in RAM; original compressed on disk
        mem_counts = sm.get_memory_copy_counts(sid, "single")
        assert mem_counts["ram_df_copies"] == 1
        assert mem_counts["working_in_ram"] is True
        assert mem_counts["original_in_ram"] is False
        assert mem_counts["finalized_in_ram"] is False
        assert mem_counts["original_on_disk"] is True

        # Repeated GET /api/analysis/result reuses cached object
        r_an1 = client.get(f"/api/analysis/result?session_id={sid}&dataset=single")
        r_an2 = client.get(f"/api/analysis/result?session_id={sid}&dataset=single")
        assert r_an1.status_code == 200
        assert r_an2.status_code == 200
        assert r_an1.get_json()["analysis"]["quality_score"]["score"] == 75.7
        assert r_an1.get_json()["version"] == r_an2.get_json()["version"]

        ds_obj = sm._sessions[sid]["single"]
        cached_ref_1 = ds_obj["cached_summary_analysis"]
        assert cached_ref_1 is not None
        assert sm.get_analysis(sid, "single", summary=True) is cached_ref_1

        # Perform a cleaning action -> invalidates cache and increments dataset version
        prev_ver = mem_counts["version"]
        r_del = client.post(
            "/api/clean/delete-rows",
            json={"session_id": sid, "dataset": "single", "row_indices": [0, 1, 2, 3, 4]},
        )
        assert r_del.status_code == 200
        assert r_del.get_json()["new_row_count"] == 395
        assert sm._sessions[sid]["single"]["version"] > prev_ver

        # Keep cell still works cleanly on optimized Categorical/downcast DataFrame
        sm.add_kept_cell(sid, "single", 0, r_load.get_json()["columns"][1])
        assert (0, r_load.get_json()["columns"][1]) in sm.get_kept_cells(sid, "single")

        # Reset to Original restores all 400 rows from compressed disk storage
        r_reset = client.post(
            "/api/clean/reset",
            json={"session_id": sid, "dataset": "single"},
        )
        assert r_reset.status_code == 200
        reset_data = r_reset.get_json()
        assert reset_data["success"] is True
        assert reset_data["analysis"]["quality_score"]["score"] == 75.7
        assert len(sm.get_working_df(sid, "single")) == 400
        mem_after_reset = sm.get_memory_copy_counts(sid, "single")
        assert mem_after_reset["ram_df_copies"] == 1
        assert mem_after_reset["original_in_ram"] is False
    finally:
        sm.delete_session(sid)


def test_paginated_affected_rows_summary_and_gzip_compression(isolated_env):
    app = create_app()
    app.config["TESTING"] = True
    app.config["UPLOAD_FOLDER"] = str(isolated_env)
    client = app.test_client()

    # Generate 1,200 rows:
    # - 260 missing 'score' rows (capped to <=200 in summary; server resolves all 260)
    # - 250 duplicate copies (> 200 summary cap) so build_analysis_summary sets indices_truncated=True
    lines = ["id,category,score"]
    for i in range(950):
        score_val = "" if i < 260 else str(50 + (i % 40))
        lines.append(f"{i},Group_{i % 4},{score_val}")
    for i in range(250):
        lines.append(f"300,Group_0,50")
    csv_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    r_up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(csv_bytes), "many_missing.csv"), "dataset": "single"},
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200
    sid = r_up.get_json()["session_id"]

    try:
        # Gzip compression enabled for JSON response
        r_an = client.get(
            f"/api/analysis/result?session_id={sid}&dataset=single",
            headers={"Accept-Encoding": "gzip"},
        )
        assert r_an.status_code == 200
        assert r_an.headers.get("Content-Encoding") == "gzip"
        payload = json.loads(gzip.decompress(r_an.data).decode("utf-8"))
        issues = payload["analysis"]["issue_center"]
        missing_score = next(i for i in issues if i["category"] == "Missing Values" and i["column"] == "score")
        assert missing_score["count"] == 260
        assert len(missing_score["affected_indices"]) <= 200

        dup_issue = next(i for i in issues if i["category"] == "Duplicate Rows")
        assert dup_issue["count"] >= 250
        assert len(dup_issue["affected_indices"]) == 200
        assert dup_issue["indices_truncated"] is True

        # Paginated affected-rows fetches full 260 records page by page from server
        r_p0 = client.post(
            "/api/dataset/affected-rows",
            json={
                "session_id": sid,
                "dataset": "single",
                "category": "Missing Values",
                "column": "score",
                "from_server": True,
                "page": 0,
                "page_size": 50,
            },
        )
        assert r_p0.status_code == 200
        p0 = r_p0.get_json()
        assert p0["total"] == 260
        assert p0["total_pages"] == 6
        assert len(p0["records"]) == 50

        r_p5 = client.post(
            "/api/dataset/affected-rows",
            json={
                "session_id": sid,
                "dataset": "single",
                "category": "Missing Values",
                "column": "score",
                "from_server": True,
                "page": 5,
                "page_size": 50,
            },
        )
        assert r_p5.status_code == 200
        p5 = r_p5.get_json()
        assert len(p5["records"]) == 10

        # Server-side delete-rows works using category/column even when summary indices were truncated
        r_del_all = client.post(
            "/api/clean/delete-rows",
            json={
                "session_id": sid,
                "dataset": "single",
                "category": "Missing Values",
                "column": "score",
                "use_server_indices": True,
            },
        )
        assert r_del_all.status_code == 200
        assert r_del_all.get_json()["new_row_count"] == 940
    finally:
        sm.delete_session(sid)


def test_job_manager_releases_result_and_holds_no_dataframe(isolated_env):
    app = create_app()
    app.config["TESTING"] = True
    app.config["UPLOAD_FOLDER"] = str(isolated_env)
    client = app.test_client()

    rows = "\n".join(f"{i},cat_{i % 3},{10 + i}" for i in range(40))
    csv_bytes = f"id,cat,val\n{rows}\n".encode("utf-8")
    r_async = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(csv_bytes), "async_ok.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
    )
    assert r_async.status_code == 202
    job_id = r_async.get_json()["job_id"]
    sid = r_async.get_json()["session_id"]

    try:
        sc, data = _poll_until_done(client, job_id)
        assert sc == 200
        assert data["status"] == "completed"

        job_rec = jm._jobs.get(job_id)
        assert job_rec is not None
        assert not any(isinstance(v, pd.DataFrame) for v in job_rec.values())
        assert not any(isinstance(v, pd.DataFrame) for v in (job_rec.get("result") or {}).values())
        assert job_rec.get("retrieved_at") is not None

        # Simulate 45 seconds after terminal retrieval -> result payload cleared from memory
        with jm._lock:
            jm._prune_old_jobs_locked(time.time() + 45)
        assert jm._jobs[job_id]["result"] is None
    finally:
        sm.delete_session(sid)
