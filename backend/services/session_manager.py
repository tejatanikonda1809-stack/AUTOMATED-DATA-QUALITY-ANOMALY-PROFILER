"""In-memory session manager keeping only the working DataFrame in RAM and spilling original/finalized compressed to disk."""
import copy
import gc
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import Optional
import pandas as pd
from backend.utils.df_utils import optimize_dataframe_dtypes

_lock = threading.Lock()
_sessions: dict[str, dict] = {}
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _storage_dir() -> str:
    d = os.environ.get("CLEANCORE_UPLOAD_FOLDER") or os.path.join(_PROJECT_ROOT, "uploads")
    os.makedirs(d, exist_ok=True)
    return d


def _safe_remove_file(path: Optional[str]):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def new_session() -> str:
    sid = str(uuid.uuid4())
    with _lock:
        _sessions[sid] = _empty_session()
    return sid


def _empty_dataset_state():
    return {
        "original_df": None,
        "original_path": None,
        "working_df": None,
        "finalized_df": None,
        "finalized_path": None,
        "source_info": {},
        "analysis": None,
        "original_analysis": None,
        "change_history": [],
        "kept_cells": set(),
        "resolved_outliers": [],
        "resolved_suspicious": [],
        "state": "empty",  # empty | uploaded | analyzed | finalized
        "version": 0,
        "filter_version": 0,
        "cached_filtered_analysis": None,
        "cached_filtered_key": None,
        "cached_summary_analysis": None,
        "cached_summary_key": None,
    }


def _empty_session():
    return {
        "mode": None,  # single | compare
        "single": _empty_dataset_state(),
        "ref": _empty_dataset_state(),
        "cur": _empty_dataset_state(),
        "comparison_result": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


def _invalidate_analysis_cache_locked(ds: dict, bump_filter: bool = False):
    if bump_filter:
        ds["filter_version"] = ds.get("filter_version", 0) + 1
    ds["cached_filtered_analysis"] = None
    ds["cached_filtered_key"] = None
    ds["cached_summary_analysis"] = None
    ds["cached_summary_key"] = None


def get_session(sid: str) -> Optional[dict]:
    with _lock:
        return _sessions.get(sid)


def set_session(sid: str, data: dict):
    with _lock:
        _sessions[sid] = data


def normalize_key(key: str) -> str:
    if not key:
        return "single"
    k = str(key).lower().strip()
    if k in ("ref", "reference"):
        return "ref"
    if k in ("cur", "current"):
        return "cur"
    return k


def get_ds(sid: str, dataset_key: str) -> Optional[dict]:
    """Get dataset state (single/ref/cur)."""
    dataset_key = normalize_key(dataset_key)
    sess = get_session(sid)
    if not sess:
        return None
    return sess.get(dataset_key)


def set_ds(sid: str, dataset_key: str, ds: dict):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        if sid in _sessions:
            _sessions[sid][dataset_key] = ds


def set_original(sid: str, dataset_key: str, df: pd.DataFrame, source_info: dict, take_ownership: bool = False):
    """Optimize dtypes, persist original compressed on disk, and keep ONLY the working copy in RAM."""
    dataset_key = normalize_key(dataset_key)
    work_df = optimize_dataframe_dtypes(df if take_ownership else df.copy())

    orig_path = os.path.join(_storage_dir(), f"{sid}_{dataset_key}_orig.pkl.gz")
    work_df.to_pickle(orig_path, compression="gzip")

    old_orig_path = None
    old_final_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            _safe_remove_file(orig_path)
            return
        ds = sess[dataset_key]
        old_orig_path = ds.get("original_path")
        old_final_path = ds.get("finalized_path")

        ds["original_df"] = None  # Never keep duplicate original DataFrame in memory
        ds["original_path"] = orig_path
        ds["working_df"] = work_df
        ds["finalized_df"] = None
        ds["finalized_path"] = None
        ds["source_info"] = source_info
        ds["analysis"] = None
        ds["original_analysis"] = None
        ds["change_history"] = []
        ds["kept_cells"] = set()
        ds["resolved_outliers"] = []
        ds["resolved_suspicious"] = []
        ds["state"] = "uploaded"
        ds["version"] = ds.get("version", 0) + 1
        _invalidate_analysis_cache_locked(ds, bump_filter=True)

    if old_orig_path and old_orig_path != orig_path:
        _safe_remove_file(old_orig_path)
    if old_final_path:
        _safe_remove_file(old_final_path)


def set_upload_file(sid: str, dataset_key: str, filepath: str, filename: str, size_mb: float):
    """Store uploaded workbook disk path on session, removing any replaced file safely."""
    dataset_key = normalize_key(dataset_key)
    old_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        old_path = sess.pop(f"_upload_path_{dataset_key}", None)
        sess.pop(f"_excel_bytes_{dataset_key}", None)
        sess[f"_upload_path_{dataset_key}"] = filepath
        sess[f"_excel_filename_{dataset_key}"] = filename
        sess[f"_excel_sizemb_{dataset_key}"] = size_mb
    if old_path and old_path != filepath:
        _safe_remove_file(old_path)


def get_upload_file(sid: str, dataset_key: str) -> dict:
    """Return uploaded file metadata ({path, bytes, filename, size_mb}) if present."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return {}
        return {
            "path": sess.get(f"_upload_path_{dataset_key}"),
            "bytes": sess.get(f"_excel_bytes_{dataset_key}"),
            "filename": sess.get(f"_excel_filename_{dataset_key}", "workbook.xlsx"),
            "size_mb": sess.get(f"_excel_sizemb_{dataset_key}", 0),
        }


def get_working_df(sid: str, dataset_key: str) -> Optional[pd.DataFrame]:
    dataset_key = normalize_key(dataset_key)
    final_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        ds = sess[dataset_key]
        if ds.get("working_df") is not None:
            return ds["working_df"]
        if ds.get("finalized_df") is not None:
            return ds["finalized_df"]
        final_path = ds.get("finalized_path")
    if final_path and os.path.exists(final_path):
        return pd.read_pickle(final_path, compression="gzip")
    return None


def set_working_df(sid: str, dataset_key: str, df: pd.DataFrame):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        ds["working_df"] = df
        ds["analysis"] = None
        ds["version"] = ds.get("version", 0) + 1
        _invalidate_analysis_cache_locked(ds)


def get_original_df(sid: str, dataset_key: str) -> Optional[pd.DataFrame]:
    """Load the original dataset on demand from compressed disk storage (never kept in RAM)."""
    dataset_key = normalize_key(dataset_key)
    orig_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        ds = sess[dataset_key]
        if ds.get("original_df") is not None:
            return ds["original_df"]
        orig_path = ds.get("original_path")
    if orig_path and os.path.exists(orig_path):
        return pd.read_pickle(orig_path, compression="gzip")
    return None


def add_history(sid: str, dataset_key: str, entry: dict):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        entry["timestamp"] = datetime.now(timezone.utc).isoformat()
        entry["sequence"] = len(sess[dataset_key]["change_history"]) + 1
        sess[dataset_key]["change_history"].append(entry)


def get_history(sid: str, dataset_key: str) -> list:
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return []
        return sess[dataset_key].get("change_history", [])


def add_kept_cell(sid: str, dataset_key: str, row_index: int, column: str):
    """Record a cell user chose to Keep / Leave Unchanged in the shared cross-category registry."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        if "kept_cells" not in ds:
            ds["kept_cells"] = set()
        ds["kept_cells"].add((int(row_index), str(column)))
        _invalidate_analysis_cache_locked(ds, bump_filter=True)


def get_kept_cells(sid: str, dataset_key: str) -> set:
    """Get the set of kept (row_index, column) tuples."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return set()
        return set(sess[dataset_key].get("kept_cells", set()))


def clear_kept_cells(sid: str, dataset_key: str):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        ds["kept_cells"] = set()
        _invalidate_analysis_cache_locked(ds, bump_filter=True)


def add_resolved_outlier(sid: str, dataset_key: str, column: str, row_index: int, value=None):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        if "resolved_outliers" not in ds:
            ds["resolved_outliers"] = []
        ds["resolved_outliers"].append({
            "column": column, "row_index": row_index, "value": value
        })
        if "kept_cells" not in ds:
            ds["kept_cells"] = set()
        ds["kept_cells"].add((int(row_index), str(column)))
        _invalidate_analysis_cache_locked(ds, bump_filter=True)


def add_resolved_suspicious(sid: str, dataset_key: str, column: str, row_index: int, value=None):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        if "resolved_suspicious" not in ds:
            ds["resolved_suspicious"] = []
        ds["resolved_suspicious"].append({
            "column": column, "row_index": row_index, "value": value
        })
        if "kept_cells" not in ds:
            ds["kept_cells"] = set()
        ds["kept_cells"].add((int(row_index), str(column)))
        _invalidate_analysis_cache_locked(ds, bump_filter=True)


def adjust_resolved_indices(sid: str, dataset_key: str, deleted_indices: list):
    """Adjust row indices of previously resolved issues when rows are deleted."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        del_set = set(deleted_indices)
        for key in ("resolved_outliers", "resolved_suspicious"):
            current = ds.get(key, [])
            updated = []
            for item in current:
                r = item.get("row_index")
                if r is None or r in del_set:
                    continue
                shift = sum(1 for d in deleted_indices if d < r)
                item_copy = dict(item)
                item_copy["row_index"] = r - shift
                updated.append(item_copy)
            ds[key] = updated
        _invalidate_analysis_cache_locked(ds, bump_filter=True)


def filter_resolved_issues(analysis: dict, resolved_outliers: list, resolved_suspicious: list) -> dict:
    """Filter out resolved outliers and suspicious values so resolved columns drop out of dropdowns."""
    if not analysis:
        return analysis

    filtered = copy.deepcopy(analysis)

    # 1. Filter outliers
    if "outliers" in filtered and "outlier_details" in filtered["outliers"]:
        resolved_out_map = {}
        for r in resolved_outliers:
            col = r.get("column")
            if col:
                resolved_out_map.setdefault(col, set()).add(r.get("row_index"))

        new_outlier_details = []
        for item in filtered["outliers"]["outlier_details"]:
            col = item.get("column")
            resolved_rows = resolved_out_map.get(col, set())

            remaining_indices = [idx for idx in item.get("combined_indices", []) if idx not in resolved_rows]
            remaining_values = [
                v for v in item.get("outlier_values", [])
                if (v.get("row") if v.get("row") is not None else v.get("index")) not in resolved_rows
            ]

            if len(remaining_indices) > 0:
                item["combined_indices"] = remaining_indices
                item["combined_count"] = len(remaining_indices)
                item["outlier_values"] = remaining_values
                new_outlier_details.append(item)

        filtered["outliers"]["outlier_details"] = new_outlier_details
        filtered["outliers"]["columns_with_outliers"] = len(new_outlier_details)
        filtered["outliers"]["has_outliers"] = len(new_outlier_details) > 0

    # 2. Filter suspicious
    resolved_susp_map = {}
    if "suspicious" in filtered and "suspicious_issues" in filtered["suspicious"]:
        for r in resolved_suspicious:
            col = r.get("column")
            if col:
                resolved_susp_map.setdefault(col, set()).add(r.get("row_index"))

        new_susp_issues = []
        for iss in filtered["suspicious"]["suspicious_issues"]:
            col = iss.get("column")
            resolved_rows = resolved_susp_map.get(col, set())

            if "indices" in iss and iss["indices"]:
                remaining_indices = [idx for idx in iss["indices"] if idx not in resolved_rows]
                resolved_in_issue = len([idx for idx in iss["indices"] if idx in resolved_rows])
                new_count = max(0, iss.get("count", len(iss["indices"])) - resolved_in_issue)
                if len(remaining_indices) > 0 and new_count > 0:
                    iss["indices"] = remaining_indices
                    iss["count"] = new_count
                    if "row_details" in iss:
                        iss["row_details"] = [d for d in iss["row_details"] if d.get("row") not in resolved_rows]
                    new_susp_issues.append(iss)
            else:
                if col not in resolved_susp_map:
                    new_susp_issues.append(iss)

        filtered["suspicious"]["suspicious_issues"] = new_susp_issues
        filtered["suspicious"]["has_suspicious"] = len(new_susp_issues) > 0
        filtered["suspicious"]["total_suspicious_count"] = sum(i.get("count", 1) for i in new_susp_issues)

    # 3. Filter issue_center
    if "issue_center" in filtered:
        active_outlier_cols = {d["column"] for d in filtered.get("outliers", {}).get("outlier_details", [])}
        active_susp_cols = {i.get("column") for i in filtered.get("suspicious", {}).get("suspicious_issues", [])}

        filtered_issue_center = []
        for issue in filtered["issue_center"]:
            cat = issue.get("category", "")
            col = issue.get("column", "")
            if "Outlier" in cat and col and col not in active_outlier_cols:
                continue
            if ("Suspicious" in cat or "Invalid" in cat or "Inconsisten" in cat) and col and col not in active_susp_cols:
                continue
            if ("Suspicious" in cat or "Invalid" in cat or "Inconsisten" in cat) and col in resolved_susp_map:
                resolved_rows = resolved_susp_map.get(col, set())
                rem_idx = [idx for idx in issue.get("affected_indices", []) if idx not in resolved_rows]
                issue["affected_indices"] = rem_idx
                issue["count"] = len(rem_idx)
                if "row_details" in issue:
                    issue["row_details"] = [d for d in issue["row_details"] if d.get("row") not in resolved_rows]
            if issue.get("count", 0) <= 0:
                continue
            if isinstance(issue.get("affected_indices"), list) and len(issue.get("affected_indices")) == 0 and issue.get("category") in ("Data-Type Issues", "Missing Values", "Duplicate Rows", "Suspicious Values", "Category Inconsistencies", "Potential Outliers"):
                continue
            if issue.get("category") in ("Schema Problems", "Schema Issues"):
                continue
            filtered_issue_center.append(issue)
        filtered["issue_center"] = filtered_issue_center

    return filtered


def build_analysis_summary(analysis: dict, max_indices: int = 200) -> dict:
    """Return lightweight summary/count-focused analysis payload for /api/analysis/result."""
    if not analysis:
        return analysis

    summary = {}
    for key in ("schema", "missing", "stats", "quality_score", "recommendations"):
        if key in analysis:
            summary[key] = copy.deepcopy(analysis[key])

    # Duplicates summary: keep counts and at most max_indices groups
    dups = analysis.get("duplicates")
    if isinstance(dups, dict):
        dup_copy = dict(dups)
        groups = dup_copy.get("duplicate_groups", [])
        if len(groups) > max_indices:
            dup_copy["duplicate_groups"] = [
                {
                    "indices": g.get("indices", [])[:20],
                    "count": g.get("count", 0),
                    "row_values": g.get("row_values", {}),
                }
                for g in groups[:max_indices]
            ]
            dup_copy["groups_truncated"] = True
            dup_copy["total_groups"] = len(groups)
        summary["duplicates"] = dup_copy

    # Outliers summary: preserve all stats/counts, cap multi-thousand index arrays
    outs = analysis.get("outliers")
    if isinstance(outs, dict):
        out_copy = {
            "columns_with_outliers": outs.get("columns_with_outliers", 0),
            "has_outliers": outs.get("has_outliers", False),
            "note": outs.get("note", ""),
            "outlier_details": [],
        }
        for item in outs.get("outlier_details", []):
            it = dict(item)
            comb = it.get("combined_indices", [])
            if len(comb) > max_indices:
                it["combined_indices"] = comb[:max_indices]
                it["indices_truncated"] = True
            for method_key in ("iqr", "zscore"):
                if isinstance(it.get(method_key), dict) and len(it[method_key].get("indices", [])) > max_indices:
                    sub = dict(it[method_key])
                    sub["indices"] = sub["indices"][:max_indices]
                    sub["indices_truncated"] = True
                    it[method_key] = sub
            out_copy["outlier_details"].append(it)
        summary["outliers"] = out_copy

    # Types summary
    types = analysis.get("types")
    if isinstance(types, dict):
        t_copy = {
            "has_type_issues": types.get("has_type_issues", False),
            "columns_with_issues": types.get("columns_with_issues", 0),
            "type_issues": [],
            "column_details": [],
        }
        def _trim_type_issue(iss):
            c = dict(iss)
            for k in ("affected_indices", "unconvertible_indices", "rounding_indices"):
                vals = c.get(k)
                if isinstance(vals, list) and len(vals) > max_indices:
                    c[k] = vals[:max_indices]
                    c["indices_truncated"] = True
            return c
        t_copy["type_issues"] = [_trim_type_issue(iss) for iss in types.get("type_issues", [])]
        for col_d in types.get("column_details", []):
            cd = dict(col_d)
            cd["issues"] = [_trim_type_issue(iss) for iss in cd.get("issues", [])]
            t_copy["column_details"].append(cd)
        summary["types"] = t_copy

    # Suspicious summary
    susp = analysis.get("suspicious")
    if isinstance(susp, dict):
        s_copy = {
            "has_suspicious": susp.get("has_suspicious", False),
            "total_suspicious_count": susp.get("total_suspicious_count", 0),
            "suspicious_issues": [],
        }
        for iss in susp.get("suspicious_issues", []):
            si = dict(iss)
            ind = si.get("indices", [])
            if len(ind) > max_indices:
                si["indices"] = ind[:max_indices]
                si["indices_truncated"] = True
            rd = si.get("row_details")
            if isinstance(rd, list) and len(rd) > max_indices:
                si["row_details"] = rd[:50]
            s_copy["suspicious_issues"].append(si)
        summary["suspicious"] = s_copy

    # Issue center summary
    if "issue_center" in analysis:
        ic_list = []
        for iss in analysis.get("issue_center", []):
            ci = dict(iss)
            aff = ci.get("affected_indices", [])
            if len(aff) > max_indices:
                ci["affected_indices"] = aff[:max_indices]
                ci["indices_truncated"] = True
                ci["total_affected"] = ci.get("count", len(aff))
            rd = ci.get("row_details")
            if isinstance(rd, list) and len(rd) > max_indices:
                ci["row_details"] = rd[:50]
            ic_list.append(ci)
        summary["issue_center"] = ic_list

    return summary


def set_analysis(sid: str, dataset_key: str, result: dict):
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        ds["analysis"] = result
        if ds.get("state") != "finalized":
            ds["state"] = "analyzed"
        _invalidate_analysis_cache_locked(ds)


def get_analysis(sid: str, dataset_key: str, summary: bool = False) -> Optional[dict]:
    """Return cached filtered analysis (full or summary view) keyed by (version, filter_version)."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        ds = sess[dataset_key]
        raw = ds.get("analysis")
        if not raw:
            return None

        cache_key = (ds.get("version", 0), ds.get("filter_version", 0))
        if summary and ds.get("cached_summary_key") == cache_key and ds.get("cached_summary_analysis") is not None:
            return ds["cached_summary_analysis"]
        if not summary and ds.get("cached_filtered_key") == cache_key and ds.get("cached_filtered_analysis") is not None:
            return ds["cached_filtered_analysis"]

        if ds.get("cached_filtered_key") == cache_key and ds.get("cached_filtered_analysis") is not None:
            filtered = ds["cached_filtered_analysis"]
        else:
            res_out = ds.get("resolved_outliers", [])
            res_susp = ds.get("resolved_suspicious", [])
            filtered = filter_resolved_issues(raw, res_out, res_susp)
            ds["cached_filtered_analysis"] = filtered
            ds["cached_filtered_key"] = cache_key

        if summary:
            sum_payload = build_analysis_summary(filtered)
            ds["cached_summary_analysis"] = sum_payload
            ds["cached_summary_key"] = cache_key
            return sum_payload
        return filtered


def resolve_issue_indices(
    sid: str,
    dataset_key: str,
    category: Optional[str] = None,
    column: Optional[str] = None,
    issue_type: Optional[str] = None,
) -> list[int]:
    """Resolve full affected row indices from server-side cached analysis."""
    analysis = get_analysis(sid, dataset_key, summary=False)
    if not analysis:
        return []

    target_cat = (category or "").strip()
    target_col = column if column not in ("", None) else None

    matched = []
    # Check missing first if category matches Missing Values (since missing_analyzer caps preview at 50!)
    if target_cat == "Missing Values" and target_col:
        df = get_working_df(sid, dataset_key)
        if df is not None and target_col in df.columns:
            from backend.utils.df_utils import get_missing_mask
            mask = get_missing_mask(df[target_col])
            return [int(i) for i in df[mask].index.tolist()]

    if target_cat == "Duplicate Rows":
        dups = analysis.get("duplicates", {})
        return [int(i) for g in dups.get("duplicate_groups", []) for i in g.get("indices", [])]

    if target_cat == "Potential Outliers":
        for d in analysis.get("outliers", {}).get("outlier_details", []):
            if target_col is None or d.get("column") == target_col:
                matched.extend(int(i) for i in d.get("combined_indices", []))
        return matched

    for iss in analysis.get("issue_center", []):
        if target_cat and iss.get("category") != target_cat:
            continue
        if target_col is not None and iss.get("column") != target_col:
            continue
        if issue_type and iss.get("type") and iss.get("type") != issue_type:
            continue
        matched.extend(int(i) for i in iss.get("affected_indices", []))
    # Preserve order while deduplicating
    seen = set()
    return [i for i in matched if not (i in seen or seen.add(i))]


def set_original_analysis(sid: str, dataset_key: str, result: dict):
    dataset_key = normalize_key(dataset_key)
    slim = build_analysis_summary(result) if result else None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        sess[dataset_key]["original_analysis"] = slim


def get_original_analysis(sid: str, dataset_key: str) -> Optional[dict]:
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        return sess[dataset_key].get("original_analysis")


def finalize_dataset(sid: str, dataset_key: str):
    """Persist finalized snapshot compressed to disk without duplicating working DataFrame in RAM."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        working = ds.get("working_df")
        old_final_path = ds.get("finalized_path")

    if working is None:
        return

    final_path = os.path.join(_storage_dir(), f"{sid}_{dataset_key}_final.pkl.gz")
    working.to_pickle(final_path, compression="gzip")

    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            _safe_remove_file(final_path)
            return
        ds = sess[dataset_key]
        ds["finalized_df"] = None
        ds["finalized_path"] = final_path
        ds["state"] = "finalized"
        ds["version"] = ds.get("version", 0) + 1
        _invalidate_analysis_cache_locked(ds)

    if old_final_path and old_final_path != final_path:
        _safe_remove_file(old_final_path)


def get_finalized_df(sid: str, dataset_key: str) -> Optional[pd.DataFrame]:
    dataset_key = normalize_key(dataset_key)
    final_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        ds = sess[dataset_key]
        if ds.get("finalized_df") is not None:
            return ds["finalized_df"]
        final_path = ds.get("finalized_path")
    if final_path and os.path.exists(final_path):
        return pd.read_pickle(final_path, compression="gzip")
    return None


def reset_working(sid: str, dataset_key: str):
    """Restore working copy from compressed original on disk and clear cached analysis."""
    dataset_key = normalize_key(dataset_key)
    orig = get_original_df(sid, dataset_key)
    if orig is None:
        return

    old_final_path = None
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        ds = sess[dataset_key]
        old_final_path = ds.get("finalized_path")
        # If an old test stored original_df in memory directly, keep a copy; otherwise take ownership of loaded pickle
        ds["working_df"] = orig.copy() if ds.get("original_df") is not None else orig
        ds["finalized_df"] = None
        ds["finalized_path"] = None
        ds["analysis"] = None
        ds["kept_cells"] = set()
        ds["resolved_outliers"] = []
        ds["resolved_suspicious"] = []
        ds["state"] = "uploaded"
        ds["version"] = ds.get("version", 0) + 1
        _invalidate_analysis_cache_locked(ds, bump_filter=True)
        ds["change_history"].append({
            "action": "RESET",
            "description": "Working dataset reset to original uploaded state.",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "sequence": len(ds["change_history"]) + 1,
        })
    if old_final_path:
        _safe_remove_file(old_final_path)
    gc.collect()


def get_memory_copy_counts(sid: str, dataset_key: str = "single") -> dict:
    """Report live DataFrame instances retained in memory for diagnostics/testing."""
    dataset_key = normalize_key(dataset_key)
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return {"working_in_ram": False, "original_in_ram": False, "finalized_in_ram": False, "ram_df_copies": 0}
        ds = sess[dataset_key]
        w = ds.get("working_df") is not None
        o = ds.get("original_df") is not None
        f = ds.get("finalized_df") is not None
        return {
            "working_in_ram": w,
            "original_in_ram": o,
            "finalized_in_ram": f,
            "original_on_disk": bool(ds.get("original_path") and os.path.exists(ds["original_path"])),
            "finalized_on_disk": bool(ds.get("finalized_path") and os.path.exists(ds["finalized_path"])),
            "ram_df_copies": int(w) + int(o) + int(f),
            "version": ds.get("version", 0),
        }


def set_comparison(sid: str, result: dict):
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return
        sess["comparison_result"] = result


def get_comparison(sid: str) -> Optional[dict]:
    with _lock:
        sess = _sessions.get(sid)
        if not sess:
            return None
        return sess.get("comparison_result")


def delete_session(sid: str):
    paths_to_remove = []
    with _lock:
        sess = _sessions.pop(sid, None)
    if sess:
        for dk in ("single", "ref", "cur"):
            paths_to_remove.append(sess.get(f"_upload_path_{dk}"))
            ds = sess.get(dk, {})
            if isinstance(ds, dict):
                paths_to_remove.append(ds.get("original_path"))
                paths_to_remove.append(ds.get("finalized_path"))
                ds["working_df"] = None
                ds["original_df"] = None
                ds["finalized_df"] = None
                ds["analysis"] = None
                ds["cached_filtered_analysis"] = None
                ds["cached_summary_analysis"] = None
        for p in paths_to_remove:
            _safe_remove_file(p)
        gc.collect()
