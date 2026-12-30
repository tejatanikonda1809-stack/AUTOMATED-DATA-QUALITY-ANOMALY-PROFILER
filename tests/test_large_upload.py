"""Comprehensive tests for async background upload, large Excel & CSV handling, and error cases."""
import io
import os
import time
import numpy as np
import pandas as pd
import pytest
from backend.services import session_manager as sm


@pytest.fixture
def tracked_session(client):
    """Create sessions and clean up session state + temp disk files after each test."""
    sids = []

    def _new():
        sid = client.post("/api/session/new").get_json()["session_id"]
        sids.append(sid)
        return sid

    yield _new
    for sid in sids:
        sm.delete_session(sid)


def _build_retail_df(n_rows: int, include_mixed: bool = True) -> pd.DataFrame:
    """Create a realistic dataset with dates, numerics, blanks, categories, and optional mixed types."""
    rng = np.random.default_rng(123)
    cats = ["Electronics", "Books", "Home & Kitchen", "Apparel"]
    pay = ["Credit Card", "UPI", "Debit Card", "Net Banking"]
    dates = pd.date_range("2025-01-01", periods=n_rows, freq="min").strftime("%Y-%m-%d").tolist()

    qty = rng.integers(1, 6, size=n_rows).astype(object)
    amt = np.round(rng.uniform(15.0, 450.0, size=n_rows), 2).astype(object)
    cat_vals = rng.choice(cats, size=n_rows).astype(object)
    pay_vals = rng.choice(pay, size=n_rows).astype(object)

    if n_rows >= 10:
        # Inject blanks and mixed types cleanly without losing row/column count
        amt[2] = None
        cat_vals[4] = None
        if include_mixed:
            qty[3] = "two"
    return pd.DataFrame({
        "Order_ID": [f"ORD-{i + 1:06d}" for i in range(n_rows)],
        "Order_Date": dates,
        "Product_Category": cat_vals,
        "Quantity": qty,
        "Unit_Price": np.round(rng.uniform(10.0, 120.0, size=n_rows), 2),
        "Order_Amount": amt,
        "Payment_Method": pay_vals,
        "Order_Status": rng.choice(["Delivered", "Shipped", "Processing"], size=n_rows),
    })


def _df_to_xlsx_bytes(df: pd.DataFrame, sheet_name: str = "Orders") -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=sheet_name)
    return buf.getvalue()


def _poll_until_done(client, job_id: str, timeout_s: float = 120.0) -> dict:
    deadline = time.perf_counter() + timeout_s
    seen_statuses = []
    while time.perf_counter() < deadline:
        res = client.get(f"/api/upload/status/{job_id}")
        assert res.status_code == 200
        data = res.get_json()
        seen_statuses.append(data["status"])
        if data["status"] in ("completed", "failed"):
            data["_seen_statuses"] = seen_statuses
            return data
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not complete within {timeout_s}s; last statuses={seen_statuses[-5:]}")


def test_small_excel_async_upload_preserves_data(client, tracked_session):
    df_src = _build_retail_df(25, include_mixed=True)
    xlsx_bytes = _df_to_xlsx_bytes(df_src, sheet_name="MainSheet")

    sid = tracked_session()
    up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(xlsx_bytes), "small_orders.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up.status_code == 202
    job_id = up.get_json()["job_id"]

    inspect_done = _poll_until_done(client, job_id)
    assert inspect_done["status"] == "completed"
    inspect_res = inspect_done["result"]
    assert inspect_res["file_type"] == "excel"
    assert inspect_res["sheets"] == ["MainSheet"]

    load_res = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "MainSheet", "async": True},
    )
    assert load_res.status_code == 202
    load_done = _poll_until_done(client, load_res.get_json()["job_id"])
    assert load_done["status"] == "completed"
    res = load_done["result"]

    assert res["source_info"]["rows"] == 25
    assert res["source_info"]["cols"] == 8
    assert res["columns"] == list(df_src.columns)
    assert res["analysis_ready"] is True
    an_res = client.get(f"/api/analysis/result?session_id={sid}&dataset=single").get_json()["analysis"]
    assert an_res["schema"]["row_count"] == 25
    # Verify blanks & mixed values preserved without silent truncation
    loaded_df = sm.get_original_df(sid, "single")
    assert len(loaded_df) == 25
    assert loaded_df.iloc[0]["Order_ID"] == "ORD-000001"
    assert pd.isna(loaded_df.iloc[2]["Order_Amount"])
    assert str(loaded_df.iloc[3]["Quantity"]) == "two"


def test_medium_excel_async_upload(client, tracked_session):
    df_src = _build_retail_df(15000, include_mixed=True)
    xlsx_bytes = _df_to_xlsx_bytes(df_src, sheet_name="MediumOrders")

    sid = tracked_session()
    up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(xlsx_bytes), "medium_orders.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up.status_code == 202
    inspect_done = _poll_until_done(client, up.get_json()["job_id"])
    assert inspect_done["status"] == "completed"

    load_res = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "MediumOrders", "async": True},
    )
    assert load_res.status_code == 202
    load_done = _poll_until_done(client, load_res.get_json()["job_id"])
    assert load_done["status"] == "completed"
    res = load_done["result"]
    assert res["source_info"]["rows"] == 15000
    assert res["source_info"]["cols"] == 8
    assert res["preview"]["total"] == 15000


def test_large_excel_async_upload_preserves_rows_and_original(client, tracked_session):
    # 55,000 rows x 8 cols exceeds the old 20s timeout synchronously in pre-fix runs
    n_rows = 55000
    df_src = _build_retail_df(n_rows, include_mixed=True)
    xlsx_bytes = _df_to_xlsx_bytes(df_src, sheet_name="LargeOrders")

    sid = tracked_session()
    up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(xlsx_bytes), "large_orders_55k.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up.status_code == 202
    inspect_done = _poll_until_done(client, up.get_json()["job_id"], timeout_s=120.0)
    assert inspect_done["status"] == "completed"

    load_res = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "LargeOrders", "async": True},
    )
    assert load_res.status_code == 202
    load_done = _poll_until_done(client, load_res.get_json()["job_id"], timeout_s=180.0)
    assert load_done["status"] == "completed"

    res = load_done["result"]
    assert res["source_info"]["rows"] == n_rows
    assert res["source_info"]["cols"] == 8
    assert res["analysis_ready"] is True
    an_res = client.get(f"/api/analysis/result?session_id={sid}&dataset=single").get_json()["analysis"]
    assert an_res["schema"]["row_count"] == n_rows
    loaded_orig = sm.get_original_df(sid, "single")
    assert loaded_orig.iloc[0]["Order_ID"] == "ORD-000001"
    assert loaded_orig.iloc[-1]["Order_ID"] == f"ORD-{n_rows:06d}"

    # Verify reset & export preserve all rows cleanly
    reset_res = client.post("/api/clean/reset", json={"session_id": sid, "dataset": "single"})
    assert reset_res.status_code == 200
    assert len(sm.get_working_df(sid, "single")) == n_rows


def test_multi_sheet_excel_selection(client, tracked_session):
    df_s1 = pd.DataFrame({"A": [1, 2], "B": ["x", "y"]})
    df_s2 = pd.DataFrame({"Order_ID": ["O1", "O2", "O3"], "Amount": [10.5, 20.5, 30.5], "Status": ["OK", "OK", "Hold"]})
    df_s3 = pd.DataFrame({"Return_ID": ["R1"], "Reason": ["Damaged"]})

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df_s1.to_excel(writer, index=False, sheet_name="Summary")
        df_s2.to_excel(writer, index=False, sheet_name="Orders_Data")
        df_s3.to_excel(writer, index=False, sheet_name="Returns")

    sid = tracked_session()
    up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(buf.getvalue()), "multisheet.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up.status_code == 202
    done = _poll_until_done(client, up.get_json()["job_id"])
    assert done["status"] == "completed"
    assert done["result"]["sheets"] == ["Summary", "Orders_Data", "Returns"]

    # Load second worksheet
    load2 = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "Orders_Data", "async": True},
    )
    done2 = _poll_until_done(client, load2.get_json()["job_id"])
    assert done2["status"] == "completed"
    assert done2["result"]["columns"] == ["Order_ID", "Amount", "Status"]
    assert done2["result"]["source_info"]["rows"] == 3

    # Switch to third worksheet from the same disk-staged workbook
    load3 = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "Returns", "async": True},
    )
    done3 = _poll_until_done(client, load3.get_json()["job_id"])
    assert done3["status"] == "completed"
    assert done3["result"]["columns"] == ["Return_ID", "Reason"]
    assert done3["result"]["source_info"]["rows"] == 1


def test_small_and_large_csv_async_upload(client, tracked_session):
    # Small CSV
    small_csv = _build_retail_df(30).to_csv(index=False).encode("utf-8")
    sid = tracked_session()
    up_s = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(small_csv), "small.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up_s.status_code == 202
    done_s = _poll_until_done(client, up_s.get_json()["job_id"])
    assert done_s["status"] == "completed"
    assert done_s["result"]["source_info"]["rows"] == 30
    assert done_s["result"]["source_info"]["cols"] == 8

    # Large CSV (100,000 rows x 8 cols)
    n_large = 100000
    large_csv = _build_retail_df(n_large).to_csv(index=False).encode("utf-8")
    sid2 = tracked_session()
    up_l = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(large_csv), "large_100k.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid2},
    )
    assert up_l.status_code == 202
    done_l = _poll_until_done(client, up_l.get_json()["job_id"], timeout_s=180.0)
    assert done_l["status"] == "completed"
    res_l = done_l["result"]
    assert res_l["source_info"]["rows"] == n_large
    assert res_l["source_info"]["cols"] == 8
    orig_l = sm.get_original_df(sid2, "single")
    assert len(orig_l) == n_large
    assert orig_l.iloc[-1]["Order_ID"] == f"ORD-{n_large:06d}"


def test_invalid_excel_and_corrupted_csv_errors(client, tracked_session):
    sid = tracked_session()

    # Invalid .xlsx
    bad_xlsx = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(b"not-a-valid-zip-excel-workbook"), "broken.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert bad_xlsx.status_code == 202
    done_x = _poll_until_done(client, bad_xlsx.get_json()["job_id"])
    assert done_x["status"] == "failed"
    assert "corrupt" in done_x["error"].lower() or "invalid" in done_x["error"].lower()

    # Invalid .xls
    bad_xls = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(b"corrupted-biff-xls-content"), "broken.xls"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert bad_xls.status_code == 202
    done_xls = _poll_until_done(client, bad_xls.get_json()["job_id"])
    assert done_xls["status"] == "failed"
    assert "xls" in done_xls["error"].lower() or "corrupt" in done_xls["error"].lower()

    # Corrupted binary CSV
    bad_csv = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(b"\x00\x01\x02\xff\xfe\x00binarygarbage"), "corrupt.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert bad_csv.status_code == 202
    done_c = _poll_until_done(client, bad_csv.get_json()["job_id"])
    assert done_c["status"] == "failed"
    assert "corrupt" in done_c["error"].lower() or "binary" in done_c["error"].lower()


def test_file_size_limit_error_413(app):
    app.config["MAX_UPLOAD_MB"] = 1
    app.config["MAX_CONTENT_LENGTH"] = 1024  # 1 KB limit for test
    c = app.test_client()
    big_payload = b"ID,Name\n" + (b"1,Alice\n" * 300)
    res = c.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(big_payload), "too_big.csv"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
    )
    assert res.status_code == 413
    data = res.get_json()
    assert "too large" in data["error"].lower()


def test_infinity_and_scientific_overflow_strict_json(client, tracked_session):
    """Ensure scientific-notation overflow strings (e.g. '202342E123456') and raw Inf/-Inf floats
    never trigger OverflowError or emit non-standard Infinity/NaN tokens in JSON responses.
    """
    import json

    df = pd.DataFrame({
        "collision_ref": ["202301001", "202301002", "202301003", "202301004", "202342E123456"],
        "severity_score": [1.0, 2.0, 3.0, 4.0, float("inf")],
        "category": ["Urban", "Rural", "Urban", "Urban", "Rural"],
    })
    xlsx_bytes = _df_to_xlsx_bytes(df, sheet_name="RoadStats")
    sid = tracked_session()

    up = client.post(
        "/api/upload/file",
        data={"file": (io.BytesIO(xlsx_bytes), "road_inf.xlsx"), "dataset": "single", "async": "true"},
        content_type="multipart/form-data",
        headers={"X-Session-Id": sid},
    )
    assert up.status_code == 202
    done_up = _poll_until_done(client, up.get_json()["job_id"])
    assert done_up["status"] == "completed"

    ld = client.post(
        "/api/upload/excel/load",
        json={"session_id": sid, "dataset": "single", "sheet": "RoadStats", "async": True},
    )
    assert ld.status_code == 202
    ld_job_id = ld.get_json()["job_id"]
    done_ld = _poll_until_done(client, ld_job_id)
    assert done_ld["status"] == "completed"

    # Strict JSON validation on status, analysis, and preview endpoints (rejects Infinity/NaN tokens)
    for url in (
        f"/api/upload/status/{ld_job_id}",
        f"/api/analysis/result?session_id={sid}&dataset=single",
        f"/api/dataset/preview?session_id={sid}&dataset=single&page=0&page_size=10",
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        raw_text = resp.get_data(as_text=True)
        assert "Infinity" not in raw_text and "NaN" not in raw_text
        parsed = json.loads(raw_text)
        assert isinstance(parsed, dict)

