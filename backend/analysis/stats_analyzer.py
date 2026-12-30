"""Descriptive statistics for numerical and categorical columns using centralized missing-value detection."""
import pandas as pd
import numpy as np
from backend.utils.df_utils import is_numeric_col, is_categorical_col, safe_json_val, get_missing_mask


def analyze_stats(df: pd.DataFrame) -> dict:
    numerical = []
    categorical = []

    for col in df.columns:
        try:
            series = df[col]
            if is_numeric_col(series):
                numerical.append(_numeric_stats(series, col))
            elif (
                pd.api.types.is_object_dtype(series)
                or pd.api.types.is_string_dtype(series)
                or isinstance(series.dtype, pd.CategoricalDtype)
            ):
                categorical.append(_categorical_stats(series, col))
            else:
                col_mask = get_missing_mask(series)
                if len(series[~col_mask]) == 0:
                    categorical.append({"column": col, "insufficient_data": True, "message": "Insufficient data for reliable analysis"})
        except Exception:
            numerical.append({"column": col, "insufficient_data": True, "message": "Insufficient data for reliable analysis"})

    return {
        "numerical": numerical,
        "categorical": categorical,
        "has_numerical": len(numerical) > 0,
        "has_categorical": len(categorical) > 0,
    }


def _safe_round(val, digits: int = 4):
    try:
        f = float(val)
        return round(f, digits) if np.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _numeric_stats(series: pd.Series, col: str) -> dict:
    from backend.utils.df_utils import clean_numeric_series
    col_mask = get_missing_mask(series)
    non_null = series[~col_mask]
    if len(non_null) == 0:
        return {"column": col, "insufficient_data": True, "message": "Insufficient data for reliable analysis"}

    num_vals = clean_numeric_series(non_null).dropna()
    num_vals = num_vals[np.isfinite(num_vals.to_numpy(dtype="float64"))]
    if len(num_vals) == 0:
        return {"column": col, "insufficient_data": True, "message": "Insufficient data for reliable analysis"}

    q1 = float(num_vals.quantile(0.25))
    q2 = float(num_vals.quantile(0.50))
    q3 = float(num_vals.quantile(0.75))
    iqr = q3 - q1

    if len(num_vals) >= 3 and np.ptp(num_vals.values) > 0:
        try:
            from scipy.stats import skew, kurtosis
            skewness = float(skew(num_vals.values))
            kurt = float(kurtosis(num_vals.values))
        except Exception:
            skewness = float(num_vals.skew())
            kurt = float(num_vals.kurtosis())
    else:
        skewness = 0.0
        kurt = 0.0

    skew_safe = _safe_round(skewness, 4)
    return {
        "column": col,
        "count": int(len(num_vals)),
        "missing": int(col_mask.sum()),
        "mean": _safe_round(num_vals.mean(), 4),
        "median": _safe_round(num_vals.median(), 4),
        "std": _safe_round(num_vals.std(), 4),
        "variance": _safe_round(num_vals.var(), 4),
        "min": safe_json_val(num_vals.min()),
        "max": safe_json_val(num_vals.max()),
        "range": _safe_round(num_vals.max() - num_vals.min(), 4),
        "q1": _safe_round(q1, 4),
        "q2": _safe_round(q2, 4),
        "q3": _safe_round(q3, 4),
        "iqr": _safe_round(iqr, 4),
        "skewness": skew_safe,
        "kurtosis": _safe_round(kurt, 4),
        "skewness_interpretation": _skewness_label(skew_safe if skew_safe is not None else 0.0),
    }


def _categorical_stats(series: pd.Series, col: str) -> dict:
    col_mask = get_missing_mask(series)
    non_null = series[~col_mask]
    if len(non_null) == 0:
        return {"column": col, "insufficient_data": True, "message": "Insufficient data for reliable analysis"}

    vc = non_null.value_counts()
    if isinstance(non_null.dtype, pd.CategoricalDtype):
        vc = vc[vc > 0]
    total = len(non_null)
    top_values = [
        {"value": str(k), "count": int(v), "pct": round(v / total * 100, 2)}
        for k, v in vc.head(10).items()
    ]

    return {
        "column": col,
        "count": int(len(non_null)),
        "missing": int(col_mask.sum()),
        "unique_count": int(len(vc)),
        "top_values": top_values,
        "most_common": str(vc.index[0]) if len(vc) > 0 else None,
        "most_common_count": int(vc.iloc[0]) if len(vc) > 0 else 0,
    }


def _skewness_label(skew: float) -> str:
    if abs(skew) < 0.5:
        return "Approximately symmetric"
    if skew > 2:
        return "Highly right-skewed (positive)"
    if skew > 0.5:
        return "Moderately right-skewed (positive)"
    if skew < -2:
        return "Highly left-skewed (negative)"
    return "Moderately left-skewed (negative)"
