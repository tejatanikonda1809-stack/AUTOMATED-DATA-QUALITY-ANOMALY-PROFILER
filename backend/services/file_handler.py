"""Safe, memory-efficient file reading for CSV and Excel uploads."""
import gc
import io
import os
import zipfile
import pandas as pd
import numpy as np
import chardet
import openpyxl
import xlrd
from openpyxl.utils.exceptions import InvalidFileException
from backend.utils.df_utils import (
    get_missing_mask,
    clean_numeric_series,
    fast_parse_datetime,
    NULL_STRINGS,
)
from backend.utils.validators import DatasetTooLargeError

_SAMPLE_BYTES = 65536


def _is_ole2_xls_header(head: bytes) -> bool:
    return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


def _is_zip_xlsx_header(head: bytes) -> bool:
    return head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06")


def _candidate_encodings(sample: bytes) -> list[str]:
    """Detect encoding from a leading 64 KB sample and return ordered candidates."""
    # Check UTF-16/32 BOMs before rejecting null bytes
    has_utf16_bom = sample.startswith((b"\xff\xfe", b"\xfe\xff"))
    if b"\x00" in sample and not has_utf16_bom:
        raise ValueError(
            "The uploaded CSV file appears to contain binary or corrupted data (null bytes detected)."
        )
    detected = (chardet.detect(sample).get("encoding") or "").strip()
    ordered = []
    for enc in ["utf-8-sig", detected, "utf-8", "latin-1", "cp1252"]:
        if enc and enc.lower() not in {e.lower() for e in ordered}:
            ordered.append(enc)
    return ordered


def validate_dataset_limits(df: pd.DataFrame, max_cells: int | None = None, max_memory_mb: float | None = None) -> dict:
    """Validate row*col cell count and deep DataFrame memory usage; return measured stats."""
    rows = len(df)
    cols = len(df.columns)
    cells = rows * cols
    mem_bytes = int(df.memory_usage(deep=True).sum()) if rows > 0 and cols > 0 else 0
    mem_mb = round(mem_bytes / (1024 * 1024), 2)

    if max_cells is not None and cells > max_cells:
        del df
        gc.collect()
        raise DatasetTooLargeError()

    if max_memory_mb is not None and mem_bytes > max_memory_mb * 1024 * 1024:
        del df
        gc.collect()
        raise DatasetTooLargeError()

    return {"rows": rows, "cols": cols, "cells": cells, "memory_mb": mem_mb}


def _read_csv_with_limits(source_fn, encodings: list[str], max_cells: int | None = None) -> pd.DataFrame:
    errors = []
    for enc in encodings:
        try:
            src = source_fn()
            if max_cells is not None:
                chunks = []
                total_rows = 0
                with pd.read_csv(src, encoding=enc, low_memory=False, chunksize=25000) as reader:
                    for chunk in reader:
                        total_rows += len(chunk)
                        if total_rows * max(len(chunk.columns), 1) > max_cells:
                            chunks.clear()
                            del chunk
                            gc.collect()
                            raise DatasetTooLargeError()
                        chunks.append(chunk)
                if not chunks:
                    src2 = source_fn()
                    df = pd.read_csv(src2, encoding=enc, nrows=0)
                elif len(chunks) == 1:
                    df = chunks[0]
                else:
                    df = pd.concat(chunks, ignore_index=True)
                    chunks.clear()
            else:
                df = pd.read_csv(src, encoding=enc, low_memory=False)
            return _post_process(df)
        except DatasetTooLargeError:
            raise
        except pd.errors.EmptyDataError:
            raise ValueError("The CSV file contains no readable headers or data.")
        except pd.errors.ParserError as e:
            raise ValueError(f"The CSV file is malformed or corrupted: {e}")
        except UnicodeDecodeError as e:
            errors.append(f"{enc}: {e}")
        except Exception as e:
            errors.append(f"{enc}: {e}")

    raise ValueError(f"Could not parse CSV file. Tried encodings: {'; '.join(errors)}")


def read_csv_path(filepath: str, max_cells: int | None = None) -> pd.DataFrame:
    """Read a CSV file directly from disk without loading the full file twice in RAM."""
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        raise ValueError("The uploaded CSV file is empty (0 bytes).")

    with open(filepath, "rb") as f:
        sample = f.read(_SAMPLE_BYTES)

    encodings = _candidate_encodings(sample)
    return _read_csv_with_limits(lambda: filepath, encodings, max_cells=max_cells)


def read_csv(file_bytes: bytes, max_cells: int | None = None) -> pd.DataFrame:
    """Read CSV bytes, auto-detecting encoding from a 64 KB sample."""
    if not file_bytes:
        raise ValueError("The uploaded CSV file is empty (0 bytes).")

    encodings = _candidate_encodings(file_bytes[:_SAMPLE_BYTES])
    return _read_csv_with_limits(lambda: io.BytesIO(file_bytes), encodings, max_cells=max_cells)


def _read_head_from_path(filepath: str, n: int = 16) -> bytes:
    with open(filepath, "rb") as f:
        return f.read(n)


def _excel_sheets_from_source(source, is_xls: bool) -> list[str]:
    if is_xls:
        wb = None
        try:
            if isinstance(source, str):
                wb = xlrd.open_workbook(filename=source, on_demand=True)
            else:
                wb = xlrd.open_workbook(file_contents=source, on_demand=True)
            return list(wb.sheet_names())
        except xlrd.biffh.XLRDError as e:
            raise ValueError(f"Corrupted or invalid .xls workbook: {e}")
        finally:
            if wb is not None:
                try:
                    wb.release_resources()
                except Exception:
                    pass
    else:
        wb = None
        try:
            target = source if isinstance(source, str) else io.BytesIO(source)
            wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
            return list(wb.sheetnames)
        except (zipfile.BadZipFile, InvalidFileException, KeyError, EOFError) as e:
            raise ValueError(f"Corrupted or invalid .xlsx workbook: {e}")
        finally:
            if wb is not None:
                try:
                    wb.close()
                except Exception:
                    pass


def read_excel_sheets_path(filepath: str) -> list[str]:
    """Return list of sheet names from an Excel file path using read-only streaming."""
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        raise ValueError("The uploaded Excel file is empty (0 bytes).")
    head = _read_head_from_path(filepath)
    ext = os.path.splitext(filepath)[1].lower()
    is_xls = _is_ole2_xls_header(head) or (ext == ".xls" and not _is_zip_xlsx_header(head))
    try:
        sheets = _excel_sheets_from_source(filepath, is_xls=is_xls)
        if not sheets:
            raise ValueError("No worksheets found in this Excel file.")
        return sheets
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Could not read Excel workbook: {e}")


def read_excel_sheets(file_bytes: bytes) -> list[str]:
    """Return list of sheet names in an Excel file."""
    if not file_bytes:
        raise ValueError("The uploaded Excel file is empty (0 bytes).")
    head = file_bytes[:16]
    is_xls = _is_ole2_xls_header(head)
    try:
        sheets = _excel_sheets_from_source(file_bytes, is_xls=is_xls)
        if not sheets:
            raise ValueError("No worksheets found in this Excel file.")
        return sheets
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Could not read Excel file: {e}")


def _stream_xlsx_sheet(source, sheet_name: str, max_cells: int | None = None) -> pd.DataFrame:
    """Stream an .xlsx worksheet via openpyxl read_only mode without allocating Cell objects."""
    wb = None
    try:
        target = source if isinstance(source, str) else io.BytesIO(source)
        wb = openpyxl.load_workbook(target, read_only=True, data_only=True)
        if sheet_name not in wb.sheetnames:
            raise ValueError(f"Worksheet '{sheet_name}' not found in workbook.")

        ws = wb[sheet_name]
        try:
            ws.reset_dimensions()
        except Exception:
            pass

        row_iter = ws.iter_rows(values_only=True)
        try:
            raw_header = next(row_iter)
        except StopIteration:
            return pd.DataFrame()

        # Trim trailing None header columns beyond any named header; re-expand if wider data rows exist
        header_list = list(raw_header)
        while header_list and header_list[-1] is None:
            header_list.pop()

        headers = [
            f"Unnamed: {i}" if h is None or str(h).strip() == "" else str(h).strip()
            for i, h in enumerate(header_list)
        ]

        data_rows = []
        last_non_empty_idx = -1
        width_expanded = False
        for row in row_iter:
            r_list = list(row)
            # Expand width if a row has values beyond header_list
            if len(r_list) > len(headers):
                last_used = len(r_list) - 1
                while last_used >= len(headers) and r_list[last_used] is None:
                    last_used -= 1
                if last_used >= len(headers):
                    for extra_i in range(len(headers), last_used + 1):
                        headers.append(f"Unnamed: {extra_i}")
                    width_expanded = True
                r_list = r_list[:len(headers)]

            if len(r_list) < len(headers):
                r_list.extend([None] * (len(headers) - len(r_list)))
            else:
                r_list = r_list[:len(headers)]

            if any(v is not None for v in r_list):
                last_non_empty_idx = len(data_rows)
                if max_cells is not None and (last_non_empty_idx + 1) * max(len(headers), 1) > max_cells:
                    data_rows.clear()
                    gc.collect()
                    raise DatasetTooLargeError()
            data_rows.append(r_list)

        if last_non_empty_idx < 0:
            return pd.DataFrame(columns=headers)

        # Strip only phantom trailing blank rows after the last populated row
        if last_non_empty_idx < len(data_rows) - 1:
            data_rows = data_rows[:last_non_empty_idx + 1]

        if not headers:
            return pd.DataFrame()

        if width_expanded:
            target_w = len(headers)
            for r in data_rows:
                if len(r) < target_w:
                    r.extend([None] * (target_w - len(r)))

        return pd.DataFrame(data_rows, columns=headers)
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                pass


def read_excel_sheet_path(filepath: str, sheet_name: str, max_cells: int | None = None) -> pd.DataFrame:
    """Read a specific worksheet cleanly from an Excel file path."""
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        raise ValueError("The uploaded Excel file is empty (0 bytes).")

    head = _read_head_from_path(filepath)
    ext = os.path.splitext(filepath)[1].lower()
    is_xls = _is_ole2_xls_header(head) or (ext == ".xls" and not _is_zip_xlsx_header(head))

    try:
        if is_xls:
            df = pd.read_excel(filepath, sheet_name=sheet_name, engine="xlrd")
        else:
            df = _stream_xlsx_sheet(filepath, sheet_name, max_cells=max_cells)
        return _post_process(df)
    except DatasetTooLargeError:
        raise
    except ValueError:
        raise
    except (zipfile.BadZipFile, InvalidFileException, xlrd.biffh.XLRDError, EOFError) as e:
        raise ValueError(f"Corrupted Excel file while reading sheet '{sheet_name}': {e}")
    except Exception as e:
        raise ValueError(f"Could not read Excel sheet '{sheet_name}': {e}")


def read_excel_sheet(file_bytes: bytes, sheet_name: str, max_cells: int | None = None) -> pd.DataFrame:
    """Read a specific sheet from Excel bytes."""
    if not file_bytes:
        raise ValueError("The uploaded Excel file is empty (0 bytes).")

    head = file_bytes[:16]
    is_xls = _is_ole2_xls_header(head)

    try:
        if is_xls:
            df = pd.read_excel(io.BytesIO(file_bytes), sheet_name=sheet_name, engine="xlrd")
        else:
            df = _stream_xlsx_sheet(file_bytes, sheet_name, max_cells=max_cells)
        return _post_process(df)
    except DatasetTooLargeError:
        raise
    except ValueError:
        raise
    except (zipfile.BadZipFile, InvalidFileException, xlrd.biffh.XLRDError, EOFError) as e:
        raise ValueError(f"Corrupted Excel file while reading sheet '{sheet_name}': {e}")
    except Exception as e:
        raise ValueError(f"Could not read Excel sheet '{sheet_name}': {e}")


def _post_process(df: pd.DataFrame) -> pd.DataFrame:
    """Normalize raw read DataFrame: fix duplicate column names and standardize missing values."""
    if df is None or len(df.columns) == 0:
        return pd.DataFrame()

    # Readers pass a newly allocated DataFrame, so resetting RangeIndex in place avoids a second full copy
    df.index = pd.RangeIndex(len(df))

    cols = list(df.columns)
    seen = {}
    new_cols = []
    for c in cols:
        c_str = str(c).strip()
        if c_str in seen:
            seen[c_str] += 1
            new_cols.append(f"{c_str}_{seen[c_str]}")
        else:
            seen[c_str] = 0
            new_cols.append(c_str)
    df.columns = new_cols

    # Standardize missing representations in one vectorized pass per object/string column
    for col in df.columns:
        series = df[col]
        if pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series):
            raw_na = series.isna()
            s_str = series.fillna("").astype(str).str.strip()
            full_mask = raw_na | s_str.str.lower().isin(NULL_STRINGS)
            # Keep clean object/string series and put pd.NA in missing slots
            cleaned = s_str.astype(object)
            if full_mask.any():
                cleaned = cleaned.mask(full_mask, pd.NA)
            df[col] = cleaned
        elif pd.api.types.is_numeric_dtype(series):
            df.loc[series.isna(), col] = np.nan

    df = _infer_types(df)
    return df


def _infer_types(df: pd.DataFrame) -> pd.DataFrame:
    """Best-effort type inference on string-typed columns once at load time."""
    for col in df.columns:
        series = df[col]
        if not (pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series)):
            continue
        mask = series.isna()
        non_null = series[~mask]
        if len(non_null) == 0:
            continue

        # Fast-path datetime inference: requires 100% of non-null values to parse cleanly
        try:
            parsed = fast_parse_datetime(non_null, require_all=True)
            if parsed is not None and parsed.notna().all():
                dt_full = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
                dt_full.loc[non_null.index] = parsed.to_numpy()
                df[col] = dt_full
                continue
        except Exception:
            pass

        # Fast-path currency/numeric inference: requires 100% of non-null values to parse
        try:
            if len(non_null) > 25 and clean_numeric_series(non_null.head(25)).isna().any():
                continue
            num = clean_numeric_series(non_null)
            if num.notna().all():
                df[col] = clean_numeric_series(series)
                continue
        except Exception:
            pass
    return df
