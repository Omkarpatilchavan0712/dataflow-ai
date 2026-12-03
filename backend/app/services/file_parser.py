"""
Universal file parser for DataFlow AI.
Optimized for large datasets with chunked processing.
Supports: CSV, Excel, JSON, XML, HTML, TXT, SQL exports, Parquet, ZIP.
"""
import os
import io
import json
import zipfile
import tempfile
import chardet
import pandas as pd
import numpy as np
from pathlib import Path
from typing import Tuple, Optional, List, Dict, Any

SUPPORTED_EXTENSIONS = {
    ".csv", ".xlsx", ".xls", ".json", ".xml", ".html", ".htm",
    ".txt", ".parquet", ".zip", ".sql"
}

MAX_ROWS_IN_MEMORY = 500000   # 500K rows max in memory
SAMPLE_ROWS        = 100000   # Sample for analysis if too large
CHUNK_SIZE         = 50000    # Read in chunks


def detect_encoding(file_bytes: bytes) -> str:
    result = chardet.detect(file_bytes[:100000])
    encoding = result.get("encoding") or "utf-8"
    if encoding.lower() in ("ascii",):
        return "utf-8"
    return encoding


def get_file_row_count(file_path: str, file_ext: str) -> int:
    """Quick row count without loading full file."""
    try:
        if file_ext == ".csv":
            with open(file_path, "rb") as f:
                return sum(1 for _ in f) - 1  # subtract header
        elif file_ext == ".parquet":
            import pyarrow.parquet as pq
            return pq.read_metadata(file_path).num_rows
    except Exception:
        pass
    return 0


def parse_file(
    file_path: str,
    file_ext: str,
    sheet_name: Optional[str] = None,
    max_rows: int = MAX_ROWS_IN_MEMORY,
) -> Tuple[pd.DataFrame, List[str], Optional[str]]:
    """
    Parse a file and return (dataframe, sheet_names, error_message).
    For large files, automatically samples data.
    """
    file_ext = file_ext.lower()
    file_size = os.path.getsize(file_path)
    file_size_mb = file_size / (1024 * 1024)

    try:
        if file_ext in (".xlsx", ".xls"):
            return _parse_excel(file_path, sheet_name, max_rows)
        elif file_ext == ".csv":
            return _parse_csv(file_path, max_rows), [], None
        elif file_ext == ".json":
            return _parse_json(file_path, max_rows), [], None
        elif file_ext in (".xml",):
            return _parse_xml(file_path, max_rows), [], None
        elif file_ext in (".html", ".htm"):
            return _parse_html(file_path), [], None
        elif file_ext == ".txt":
            return _parse_txt(file_path, max_rows), [], None
        elif file_ext == ".parquet":
            return _parse_parquet(file_path, max_rows), [], None
        elif file_ext == ".sql":
            return _parse_sql_export(file_path, max_rows), [], None
        elif file_ext == ".zip":
            return _parse_zip(file_path, max_rows)
        else:
            return pd.DataFrame(), [], f"Unsupported file format: {file_ext}"
    except MemoryError:
        return pd.DataFrame(), [], "File too large for available memory. Try a smaller file or CSV format."
    except Exception as e:
        return pd.DataFrame(), [], f"Failed to parse file: {str(e)}"


def _parse_excel(file_path: str, sheet_name: Optional[str] = None, max_rows: int = MAX_ROWS_IN_MEMORY):
    xl = pd.ExcelFile(file_path, engine="openpyxl")
    sheet_names = xl.sheet_names
    target = sheet_name if sheet_name and sheet_name in sheet_names else sheet_names[0]

    # Check row count first
    df_check = pd.read_excel(file_path, sheet_name=target, engine="openpyxl", nrows=1)
    df = pd.read_excel(file_path, sheet_name=target, engine="openpyxl", nrows=max_rows)
    df = _clean_dataframe(df)
    return df, sheet_names, None


def _parse_csv(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    with open(file_path, "rb") as f:
        raw = f.read(100000)
    encoding = detect_encoding(raw)

    # Detect separator
    separator = _detect_separator(raw.decode(encoding, errors="replace")[:5000])

    try:
        # For large files use chunked reading
        file_size_mb = os.path.getsize(file_path) / (1024 * 1024)
        if file_size_mb > 50:
            chunks = []
            total_rows = 0
            reader = pd.read_csv(
                file_path, sep=separator, encoding=encoding,
                low_memory=False, chunksize=CHUNK_SIZE,
                on_bad_lines='skip'
            )
            for chunk in reader:
                chunks.append(chunk)
                total_rows += len(chunk)
                if total_rows >= max_rows:
                    break
            df = pd.concat(chunks, ignore_index=True)
            if len(df) > max_rows:
                df = df.iloc[:max_rows]
        else:
            df = pd.read_csv(
                file_path, sep=separator, encoding=encoding,
                low_memory=False, nrows=max_rows,
                on_bad_lines='skip'
            )
        return _clean_dataframe(df)
    except Exception:
        # Fallback
        df = pd.read_csv(file_path, encoding=encoding, low_memory=False,
                         nrows=max_rows, on_bad_lines='skip')
        return _clean_dataframe(df)


def _detect_separator(sample: str) -> str:
    counts = {",": sample.count(","), ";": sample.count(";"),
               "\t": sample.count("\t"), "|": sample.count("|")}
    return max(counts, key=counts.get)


def _parse_json(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    file_size_mb = os.path.getsize(file_path) / (1024 * 1024)

    if file_size_mb > 50:
        # Stream large JSON arrays
        import ijson
        rows = []
        try:
            with open(file_path, "rb") as f:
                for item in ijson.items(f, "item"):
                    rows.append(item)
                    if len(rows) >= max_rows:
                        break
            if rows:
                return _clean_dataframe(pd.json_normalize(rows))
        except Exception:
            pass

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        data = json.load(f)

    if isinstance(data, list):
        if len(data) > max_rows:
            data = data[:max_rows]
        df = pd.json_normalize(data)
    elif isinstance(data, dict):
        for key in ["data", "records", "results", "items", "rows", "values"]:
            if key in data and isinstance(data[key], list):
                items = data[key][:max_rows]
                return _clean_dataframe(pd.json_normalize(items))
        df = pd.json_normalize([data])
    else:
        raise ValueError("JSON must contain an array or object")

    return _clean_dataframe(df)


def _parse_xml(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    try:
        df = pd.read_xml(file_path)
        if len(df) > max_rows:
            df = df.iloc[:max_rows]
        return _clean_dataframe(df)
    except Exception:
        from lxml import etree
        tree = etree.parse(file_path)
        root = tree.getroot()
        rows = []
        for child in list(root)[:max_rows]:
            row = {c.tag: c.text for c in child}
            rows.append(row)
        if rows:
            return _clean_dataframe(pd.DataFrame(rows))
        raise ValueError("Could not extract tabular data from XML")


def _parse_html(file_path: str) -> pd.DataFrame:
    tables = pd.read_html(file_path)
    if not tables:
        raise ValueError("No HTML tables found in file")
    df = max(tables, key=lambda t: t.shape[0] * t.shape[1])
    return _clean_dataframe(df)


def _parse_txt(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    with open(file_path, "rb") as f:
        raw = f.read(100000)
    encoding = detect_encoding(raw)
    sample = raw.decode(encoding, errors="replace")[:5000]
    delimiter = _detect_separator(sample)

    try:
        df = pd.read_csv(file_path, sep=delimiter, encoding=encoding,
                         low_memory=False, nrows=max_rows, on_bad_lines='skip')
        if len(df.columns) > 1:
            return _clean_dataframe(df)
    except Exception:
        pass

    df = pd.read_fwf(file_path, encoding=encoding, nrows=max_rows)
    return _clean_dataframe(df)


def _parse_parquet(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    try:
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(file_path)
        total = pf.metadata.num_rows

        if total > max_rows:
            # Read in batches until we have enough rows
            batches = []
            rows_read = 0
            for batch in pf.iter_batches(batch_size=CHUNK_SIZE):
                batches.append(batch.to_pandas())
                rows_read += len(batches[-1])
                if rows_read >= max_rows:
                    break
            df = pd.concat(batches, ignore_index=True).iloc[:max_rows]
        else:
            df = pd.read_parquet(file_path)
    except ImportError:
        df = pd.read_parquet(file_path)
        if len(df) > max_rows:
            df = df.iloc[:max_rows]

    return _clean_dataframe(df)


def _parse_sql_export(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY) -> pd.DataFrame:
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    import re
    insert_pattern = re.compile(
        r"INSERT\s+INTO\s+[`'\"]?(\w+)[`'\"]?\s*\(([^)]+)\)\s*VALUES\s*(.+?)(?:;|$)",
        re.IGNORECASE | re.DOTALL
    )
    matches = insert_pattern.findall(content)
    if not matches:
        raise ValueError("No INSERT statements found in SQL file")

    table_name, cols_str, vals_str = matches[0]
    columns = [c.strip().strip("`'\"") for c in cols_str.split(",")]

    value_rows = re.findall(r"\(([^)]+)\)", vals_str)
    rows = []
    for vr in value_rows[:max_rows]:
        vals = [v.strip().strip("'\"") for v in vr.split(",")]
        if len(vals) == len(columns):
            rows.append(dict(zip(columns, vals)))

    if not rows:
        raise ValueError("Could not parse VALUES from SQL INSERT statements")

    return _clean_dataframe(pd.DataFrame(rows))


def _parse_zip(file_path: str, max_rows: int = MAX_ROWS_IN_MEMORY):
    with zipfile.ZipFile(file_path, "r") as zf:
        names = zf.namelist()
        supported = [n for n in names if Path(n).suffix.lower() in SUPPORTED_EXTENSIONS
                     and not n.startswith("__") and not n.startswith(".")]
        if not supported:
            raise ValueError("ZIP contains no supported data files")

        target = supported[0]
        with tempfile.TemporaryDirectory() as tmpdir:
            zf.extract(target, tmpdir)
            extracted_path = os.path.join(tmpdir, target)
            ext = Path(target).suffix.lower()
            if ext in (".xlsx", ".xls"):
                return _parse_excel(extracted_path, None, max_rows)
            df, _, err = parse_file(extracted_path, ext, max_rows=max_rows)
            return df, [], err


def _clean_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    df.columns = [str(c).strip() for c in df.columns]
    df = df.dropna(how="all").dropna(axis=1, how="all")
    df = df.reset_index(drop=True)
    # Remove completely duplicate column names
    df = df.loc[:, ~df.columns.duplicated()]
    return df


def infer_column_types(df: pd.DataFrame) -> Dict[str, Any]:
    """Infer semantic column types with big-data optimization."""
    result = {}

    # For large dataframes, sample for type inference
    sample_df = df if len(df) <= 10000 else df.sample(10000, random_state=42)

    for col in df.columns:
        series = sample_df[col]
        pandas_dtype = str(df[col].dtype)
        col_info: Dict[str, Any] = {
            "name": col,
            "pandas_dtype": pandas_dtype,
            "null_count": int(df[col].isna().sum()),
            "null_pct": round(df[col].isna().mean() * 100, 2),
            "unique_count": int(df[col].nunique()),
        }

        sample = series.dropna().head(5).tolist()
        col_info["sample_values"] = [str(v) for v in sample]

        if pd.api.types.is_bool_dtype(series):
            col_info["semantic_type"] = "boolean"
        elif pd.api.types.is_numeric_dtype(series):
            col_info["semantic_type"] = "numeric"
            numeric_full = pd.to_numeric(df[col], errors="coerce").dropna()
            col_info["min"] = _safe_val(numeric_full.min())
            col_info["max"] = _safe_val(numeric_full.max())
            col_info["mean"] = _safe_val(numeric_full.mean())
            col_info["median"] = _safe_val(numeric_full.median())
            col_info["std"] = _safe_val(numeric_full.std())
            col_info["sum"] = _safe_val(numeric_full.sum())
        elif pd.api.types.is_datetime64_any_dtype(series):
            col_info["semantic_type"] = "datetime"
            col_info["min"] = str(df[col].min())
            col_info["max"] = str(df[col].max())
        else:
            if _looks_like_datetime(series):
                try:
                    parsed = pd.to_datetime(series, errors="coerce")
                    if parsed.notna().mean() > 0.7:
                        col_info["semantic_type"] = "datetime"
                        col_info["min"] = str(parsed.min())
                        col_info["max"] = str(parsed.max())
                        col_info["pandas_dtype"] = "datetime64"
                        result[col] = col_info
                        continue
                except Exception:
                    pass

            try:
                numeric_series = pd.to_numeric(series, errors="coerce")
                if numeric_series.notna().mean() > 0.8:
                    col_info["semantic_type"] = "numeric"
                    numeric_full = pd.to_numeric(df[col], errors="coerce")
                    col_info["min"] = _safe_val(numeric_full.min())
                    col_info["max"] = _safe_val(numeric_full.max())
                    col_info["mean"] = _safe_val(numeric_full.mean())
                    col_info["sum"] = _safe_val(numeric_full.sum())
                    result[col] = col_info
                    continue
            except Exception:
                pass

            cardinality_ratio = series.nunique() / max(len(series), 1)
            if cardinality_ratio < 0.5 and series.nunique() <= 200:
                col_info["semantic_type"] = "categorical"
                top = df[col].value_counts().head(20)
                col_info["top_values"] = {str(k): int(v) for k, v in top.items()}
            else:
                col_info["semantic_type"] = "text"

        result[col] = col_info

    return result


def _looks_like_datetime(series: pd.Series) -> bool:
    sample = series.dropna().head(20).astype(str)
    import re
    patterns = [
        r"\d{4}-\d{2}-\d{2}",
        r"\d{2}/\d{2}/\d{4}",
        r"\d{2}-\d{2}-\d{4}",
        r"\d{4}/\d{2}/\d{2}",
    ]
    for val in sample:
        for p in patterns:
            if re.search(p, val):
                return True
    return False


def _safe_val(val):
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return None
    if isinstance(val, (np.integer,)):
        return int(val)
    if isinstance(val, (np.floating,)):
        return float(val)
    return val
