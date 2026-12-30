"""DataFrame utility helpers and centralized missing value detection."""
import math
import pandas as pd
import numpy as np
import re
from typing import Any, Union

NULL_STRINGS = {"", "nan", "null", "none", "<na>", "n/a", "na"}


def _series_missing_mask(series: pd.Series) -> pd.Series:
    """Compute boolean missing mask for a single Series.
    Recognizes pd.isna(val), None, np.nan, pd.NA, empty strings '', whitespace-only strings,
    and standard null representations ('nan', 'null', 'none', '<na>', 'n/a', 'na').
    """
    mask = series.isna().copy()
    if (
        (pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series))
        or pd.api.types.is_datetime64_any_dtype(series)
    ):
        return mask
    if isinstance(series.dtype, pd.CategoricalDtype):
        bad_cats = [c for c in series.cat.categories if str(c).strip().lower() in NULL_STRINGS]
        return mask | series.isin(bad_cats) if bad_cats else mask
    s_str = series.fillna("").astype(str).str.strip().str.lower()
    return mask | s_str.isin(NULL_STRINGS)


def get_missing_mask(data: Union[pd.Series, pd.DataFrame]) -> Union[pd.Series, pd.DataFrame]:
    """Centralized missing-value detection for a Series or DataFrame."""
    if isinstance(data, pd.DataFrame):
        mask = pd.DataFrame(False, index=data.index, columns=data.columns)
        for col in data.columns:
            mask[col] = _series_missing_mask(data[col])
        return mask
    else:
        return _series_missing_mask(data)


def clean_numeric_series(series: pd.Series) -> pd.Series:
    """Strip currency symbols ($) and commas from string series and return finite numeric float Series."""
    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        num = pd.to_numeric(series, errors="coerce")
        arr = num.to_numpy(dtype="float64", copy=False)
        if np.isinf(arr).any():
            num = num.astype("float64").copy()
            num[np.isinf(num.to_numpy(dtype="float64"))] = np.nan
        return num
    col_mask = get_missing_mask(series)
    base_series = series.astype(object) if isinstance(series.dtype, pd.CategoricalDtype) else series
    cleaned_str = (
        base_series.fillna("")
        .astype(str)
        .str.replace("$", "", regex=False)
        .str.replace(",", "", regex=False)
        .str.strip()
    )
    num = pd.to_numeric(cleaned_str, errors="coerce")
    num[col_mask] = np.nan
    arr = num.to_numpy(dtype="float64", na_value=np.nan)
    if np.isinf(arr).any():
        # Guard alphanumeric IDs like '202342E123456' from overflowing pd.to_numeric into Infinity
        num = num.mask(np.isinf(arr), np.nan)
    return num


def can_be_numeric(series: pd.Series) -> bool:
    """Check if a series is numeric or can be safely parsed as numeric (e.g. stripping currency symbols)."""
    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        return True
    if pd.api.types.is_datetime64_any_dtype(series) or pd.api.types.is_bool_dtype(series):
        return False
    col_mask = get_missing_mask(series)
    non_null = series[~col_mask]
    total_nn = len(non_null)
    if total_nn == 0:
        return False
    # Exact frequency-weighted check avoids scanning huge repetitive columns row-by-row
    if total_nn > 500:
        vc = non_null.value_counts(dropna=False)
        if len(vc) <= total_nn * 0.5:
            uniq_num = clean_numeric_series(pd.Series(vc.index))
            valid_count = int(vc.to_numpy()[uniq_num.notna().to_numpy()].sum())
            return (valid_count / total_nn) > 0.8
    num = clean_numeric_series(non_null)
    return float(num.notna().mean()) > 0.8


def is_numeric_col(series: pd.Series) -> bool:
    return can_be_numeric(series)


def is_categorical_col(series: pd.Series) -> bool:
    if is_numeric_col(series):
        return False
    return (
        pd.api.types.is_object_dtype(series)
        or pd.api.types.is_string_dtype(series)
        or isinstance(series.dtype, pd.CategoricalDtype)
    )


def is_datetime_col(series: pd.Series) -> bool:
    return pd.api.types.is_datetime64_any_dtype(series)


import decimal


def round_half_up(val):
    """Round float to nearest integer using round-half-up (e.g. 2.5 -> 3, -2.5 -> -3)."""
    if val is None or pd.isna(val):
        return None
    try:
        f = float(val)
        d = decimal.Decimal(str(f))
        return int(d.quantize(decimal.Decimal('1'), rounding=decimal.ROUND_HALF_UP))
    except Exception:
        try:
            f = float(val)
            return int(np.floor(f + 0.5) if f >= 0 else np.ceil(f - 0.5))
        except Exception:
            return None


def df_to_records(df: pd.DataFrame, max_rows: int = 500, page: int = 0) -> dict:
    """Serialize a DataFrame slice to JSON-safe records with stable row IDs."""
    total = len(df)
    start = page * max_rows
    end = start + max_rows
    slice_df = df.iloc[start:end]
    mask_df = get_missing_mask(slice_df)

    records = []
    for idx, row in slice_df.iterrows():
        rec = {"_row_id": int(idx)}
        for col in slice_df.columns:
            val = row[col]
            is_miss = mask_df.at[idx, col] if col in mask_df.columns else pd.isna(val)
            if is_miss:
                rec[col] = None
            elif isinstance(val, (bool, np.bool_)):
                rec[col] = bool(val)
            elif isinstance(val, (np.integer,)):
                rec[col] = int(val)
            elif isinstance(val, (float, np.floating)):
                f = float(val)
                rec[col] = f if math.isfinite(f) else None
            elif isinstance(val, (pd.Timestamp,)):
                rec[col] = None if pd.isna(val) else val.isoformat()
            else:
                rec[col] = str(val)
        records.append(rec)
    return {
        "records": records,
        "row_indices": [int(i) for i in slice_df.index],
        "total": total,
        "page": page,
        "page_size": max_rows,
        "total_pages": max(1, (total + max_rows - 1) // max_rows),
        "columns": list(df.columns),
        "dtypes": {c: str(df[c].dtype) for c in df.columns},
    }


def safe_numeric(series: pd.Series) -> pd.Series:
    """Attempt to coerce a series to numeric, returning NaN for failures."""
    return clean_numeric_series(series)


def safe_json_val(val: Any) -> Any:
    """Convert numpy/pandas types to JSON-safe Python values (non-finite floats -> None)."""
    if val is None or val is pd.NA:
        return None
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    if isinstance(val, (np.integer,)):
        return int(val)
    if isinstance(val, (float, np.floating)):
        f = float(val)
        return f if math.isfinite(f) else None
    if isinstance(val, (pd.Timestamp,)):
        return None if pd.isna(val) else val.isoformat()
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    return val


def is_identifier_col(series: pd.Series, col_name: str = "") -> bool:
    """Check if a column is an identifier (e.g. ID, code, UUID, index-like)."""
    c_lower = col_name.lower().strip()
    id_suffixes = ("_id", "id", "_code", "uuid", "ssn", "isbn", "transaction_id", "user_id", "customer_id")
    if any(c_lower == s or c_lower.endswith(s) for s in id_suffixes):
        return True
    return False


def get_semantic_type(series: pd.Series, col_name: str = "") -> str:
    """Determine the semantic data type for a column."""
    if is_identifier_col(series, col_name):
        return "Identifier"

    if pd.api.types.is_bool_dtype(series):
        return "Boolean"

    if is_datetime_col(series):
        return "DateTime"

    col_mask = get_missing_mask(series)
    non_null = series[~col_mask]
    if len(non_null) == 0:
        return "Unknown"

    # Check numeric
    if pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series):
        if pd.api.types.is_integer_dtype(series):
            return "Integer"
        # Check if float values are all whole numbers
        try:
            num = pd.to_numeric(non_null, errors="coerce").dropna()
            if len(num) > 0 and (num % 1 == 0).all():
                return "Integer"
        except Exception:
            pass
        return "Float"

    # Check if object/string can be converted to numeric
    if can_be_numeric(series):
        num = clean_numeric_series(non_null).dropna()
        if len(num) > 0 and (num % 1 == 0).all():
            return "Integer"
        return "Float"

    # Check datetime parsing
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            dt = pd.to_datetime(non_null.head(30), errors="coerce")
        if float(dt.notna().mean()) > 0.8:
            return "DateTime"
    except Exception:
        pass

    # Categorical vs Text
    if non_null.nunique() < min(30, len(non_null) * 0.5):
        return "Categorical"

    return "String/Text"


def fast_parse_datetime(series: pd.Series, require_all: bool = False):
    """Fast vectorized datetime parser with ISO-8601 fast path and early non-date bailout.

    Returns parsed datetime Series (preserving index), or None if early check guarantees
    the threshold cannot be met (all non-null if require_all=True, else >0.4 on strided sample).
    """
    import warnings
    n = len(series)
    if n == 0:
        return pd.to_datetime(series, errors="coerce")

    def _parse_raw(s: pd.Series) -> pd.Series:
        try:
            iso = pd.to_datetime(s, format="ISO8601", errors="coerce")
            if iso.notna().mean() >= 0.8:
                return iso
        except Exception:
            pass
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            return pd.to_datetime(s, errors="coerce")

    # Quick probe on small leading slice when 100% agreement is required
    if require_all:
        probe = series.head(25)
        if _parse_raw(probe).isna().any():
            return None

    # Deduplicate repeating string categories before expensive elementwise dateutil calls
    if n > 500:
        uniques = pd.Series(series.unique())
        if len(uniques) <= n * 0.5:
            parsed_uniq = _parse_raw(uniques)
            if require_all and parsed_uniq.isna().any():
                return None
            mapping = dict(zip(uniques, parsed_uniq))
            return pd.to_datetime(series.map(mapping), errors="coerce")

        # High-cardinality text column (e.g. Order_ID): strided check avoids 50k dateutil failures
        step = max(1, n // 250)
        strided = series.iloc[::step]
        if float(_parse_raw(strided).notna().mean()) < 0.4:
            return None

    return _parse_raw(series)


def detect_datetime_columns(df: pd.DataFrame) -> list[str]:
    """Return columns that are datetime or can be parsed as datetime."""
    import warnings
    dt_cols = []
    for col in df.columns:
        if is_datetime_col(df[col]):
            dt_cols.append(col)
            continue
        if is_categorical_col(df[col]):
            mask = get_missing_mask(df[col])
            non_null = df[col][~mask].head(20)
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    parsed = pd.to_datetime(non_null, errors="coerce")
                if parsed.notna().mean() > 0.8:
                    dt_cols.append(col)
            except Exception:
                pass
    return dt_cols


def optimize_dataframe_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """Safely reduce DataFrame memory footprint without altering values or detection semantics.

    - Downcasts standard and nullable integers losslessly.
    - Downcasts float64 -> float32 ONLY when every finite value survives round-trip identically.
    - Converts low-cardinality text columns to 'category' only when doing so shrinks memory usage.
    """
    if df is None or len(df) == 0:
        return df

    n_rows = len(df)
    for col in df.columns:
        s = df[col]
        if pd.api.types.is_bool_dtype(s) or pd.api.types.is_datetime64_any_dtype(s):
            continue
        if isinstance(s.dtype, pd.CategoricalDtype):
            continue

        if pd.api.types.is_integer_dtype(s):
            if isinstance(s.dtype, pd.api.types.pandas_dtype("Int64").__class__):
                df[col] = pd.to_numeric(s, downcast="integer")
            else:
                df[col] = pd.to_numeric(s, downcast="integer")
            continue

        if pd.api.types.is_float_dtype(s) and s.dtype != np.dtype("float32"):
            try:
                vals = s.to_numpy(dtype="float64", na_value=np.nan)
                fin = np.isfinite(vals)
                if not fin.any():
                    df[col] = s.astype("float32")
                else:
                    fin_vals = vals[fin]
                    vals32 = fin_vals.astype("float32")
                    if np.array_equal(vals32.astype("float64"), fin_vals):
                        df[col] = s.astype("float32")
            except Exception:
                pass
            continue

        if (pd.api.types.is_object_dtype(s) or pd.api.types.is_string_dtype(s)) and n_rows >= 20:
            try:
                nunq = int(s.nunique(dropna=True))
                if 0 < nunq <= min(5000, int(n_rows * 0.5)):
                    cat = s.astype("category")
                    if cat.memory_usage(deep=True) < s.memory_usage(deep=True):
                        df[col] = cat
            except Exception:
                pass

    return df

