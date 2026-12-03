import os
import uuid
import json
import shutil
import gc
from pathlib import Path
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
import pandas as pd
import numpy as np
import io

from ..core.database import get_db
from ..core.security import get_current_user
from ..core.config import settings
from ..models.user import User
from ..models.dataset import Dataset
from ..services.file_parser import (
    parse_file, infer_column_types, SUPPORTED_EXTENSIONS,
    MAX_ROWS_IN_MEMORY, SAMPLE_ROWS
)
from ..services.data_analyzer import analyze_dataset, generate_insights, build_dashboard_config

router = APIRouter(prefix="/datasets", tags=["Datasets"])

ALLOWED_EXTENSIONS = {
    ".csv", ".xlsx", ".xls", ".json", ".xml", ".html", ".htm",
    ".txt", ".parquet", ".zip", ".sql"
}
MAX_FILE_SIZE = settings.MAX_FILE_SIZE_MB * 1024 * 1024


def _process_dataset_background(dataset_id: int, file_path: str, file_ext: str, db_url: str):
    """Background processing with memory optimization for large datasets."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    if db_url.startswith("sqlite"):
        engine = create_engine(db_url, connect_args={"check_same_thread": False})
    else:
        engine = create_engine(db_url)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()

    try:
        dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
        if not dataset:
            return

        dataset.status = "processing"
        db.commit()

        # Parse file — auto-samples large files
        df, sheet_names, error = parse_file(file_path, file_ext, dataset.selected_sheet)

        if error or df.empty:
            dataset.status = "error"
            dataset.error_message = error or "File produced an empty dataset"
            db.commit()
            return

        total_rows = len(df)
        total_cols = len(df.columns)

        # For analysis, use a sample if very large
        analysis_df = df
        is_sampled = False
        if total_rows > SAMPLE_ROWS:
            analysis_df = df.sample(SAMPLE_ROWS, random_state=42)
            is_sampled = True

        # Infer column types
        column_info = infer_column_types(analysis_df)

        # Analyze dataset
        analysis = analyze_dataset(analysis_df, column_info)

        # Adjust overview to show real counts
        if is_sampled and analysis.get("overview"):
            analysis["overview"]["total_rows"] = total_rows
            analysis["overview"]["sampled_rows"] = SAMPLE_ROWS
            analysis["overview"]["is_sampled"] = True

        # Build dashboard config
        dashboard_config = build_dashboard_config(analysis_df, column_info, analysis)

        # Generate insights
        insights = generate_insights(analysis_df, column_info, analysis)

        # Free memory
        del analysis_df
        gc.collect()

        # Update dataset record
        dataset.row_count = total_rows
        dataset.column_count = total_cols
        dataset.sheet_names = sheet_names
        dataset.column_info = column_info
        dataset.summary_stats = {
            "analysis": analysis,
            "dashboard_config": dashboard_config,
            "insights": insights,
            "is_sampled": is_sampled,
            "sample_size": SAMPLE_ROWS if is_sampled else total_rows,
        }
        dataset.data_quality = analysis.get("data_quality", {})
        dataset.status = "ready"
        db.commit()

        # Create default dashboard
        from ..models.dataset import Dashboard
        import secrets as sec

        existing = db.query(Dashboard).filter(Dashboard.dataset_id == dataset_id).first()
        if not existing:
            dashboard = Dashboard(
                user_id=dataset.user_id,
                dataset_id=dataset.id,
                name=f"{dataset.name} Dashboard",
                description=f"Auto-generated dashboard for {dataset.name}",
                kpis=dashboard_config.get("kpis", []),
                charts=dashboard_config.get("charts", []),
                filters={},
                theme="light",
                public_token=sec.token_urlsafe(16),
            )
            db.add(dashboard)
            db.commit()

        # Free remaining memory
        del df
        gc.collect()

    except MemoryError:
        dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
        if dataset:
            dataset.status = "error"
            dataset.error_message = (
                "File is too large for available memory. "
                "Try uploading a smaller file or use CSV format with fewer columns."
            )
            db.commit()
    except Exception as e:
        import traceback
        dataset = db.query(Dataset).filter(Dataset.id == dataset_id).first()
        if dataset:
            dataset.status = "error"
            dataset.error_message = str(e)
            db.commit()
    finally:
        db.close()
        engine.dispose()


@router.post("/upload", status_code=201)
async def upload_dataset(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    description: Optional[str] = Form(None),
    sheet_name: Optional[str] = Form(None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type: {ext}. Supported: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
        )

    # Read file content in chunks to handle large files
    upload_dir = Path(settings.upload_dir_path) / str(current_user.id)
    upload_dir.mkdir(parents=True, exist_ok=True)
    unique_name = f"{uuid.uuid4()}{ext}"
    file_path = str(upload_dir / unique_name)

    file_size = 0
    with open(file_path, "wb") as out_file:
        while True:
            chunk = await file.read(1024 * 1024)  # 1MB chunks
            if not chunk:
                break
            file_size += len(chunk)
            if file_size > MAX_FILE_SIZE:
                out_file.close()
                os.remove(file_path)
                raise HTTPException(
                    status_code=413,
                    detail=f"File too large. Maximum size: {settings.MAX_FILE_SIZE_MB}MB"
                )
            out_file.write(chunk)

    if file_size == 0:
        os.remove(file_path)
        raise HTTPException(status_code=400, detail="File is empty")

    dataset_name = name or Path(file.filename).stem

    dataset = Dataset(
        user_id=current_user.id,
        name=dataset_name,
        original_filename=file.filename,
        file_path=file_path,
        file_type=ext.lstrip("."),
        file_size=file_size,
        status="processing",
        selected_sheet=sheet_name,
        description=description,
    )
    db.add(dataset)
    db.commit()
    db.refresh(dataset)

    background_tasks.add_task(
        _process_dataset_background,
        dataset.id,
        file_path,
        ext,
        settings.DATABASE_URL,
    )

    return {
        "id": dataset.id,
        "name": dataset.name,
        "status": "processing",
        "file_type": dataset.file_type,
        "file_size": file_size,
        "file_size_mb": round(file_size / 1024 / 1024, 2),
        "message": "File uploaded successfully. Processing started.",
    }


@router.get("/")
async def list_datasets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    skip: int = 0,
    limit: int = 50,
):
    datasets = (
        db.query(Dataset)
        .filter(Dataset.user_id == current_user.id)
        .order_by(Dataset.created_at.desc())
        .offset(skip).limit(limit).all()
    )
    return [
        {
            "id": d.id,
            "name": d.name,
            "original_filename": d.original_filename,
            "file_type": d.file_type,
            "file_size": d.file_size,
            "row_count": d.row_count,
            "column_count": d.column_count,
            "status": d.status,
            "error_message": d.error_message,
            "sheet_names": d.sheet_names,
            "selected_sheet": d.selected_sheet,
            "description": d.description,
            "created_at": str(d.created_at),
        }
        for d in datasets
    ]


@router.get("/{dataset_id}")
async def get_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    return {
        "id": dataset.id,
        "name": dataset.name,
        "original_filename": dataset.original_filename,
        "file_type": dataset.file_type,
        "file_size": dataset.file_size,
        "row_count": dataset.row_count,
        "column_count": dataset.column_count,
        "status": dataset.status,
        "error_message": dataset.error_message,
        "sheet_names": dataset.sheet_names,
        "selected_sheet": dataset.selected_sheet,
        "column_info": dataset.column_info,
        "summary_stats": dataset.summary_stats,
        "data_quality": dataset.data_quality,
        "description": dataset.description,
        "created_at": str(dataset.created_at),
        "updated_at": str(dataset.updated_at) if dataset.updated_at else None,
    }


@router.get("/{dataset_id}/preview")
async def preview_dataset(
    dataset_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")
    if dataset.status != "ready":
        raise HTTPException(status_code=400, detail=f"Dataset not ready. Status: {dataset.status}")

    ext = f".{dataset.file_type}"

    # For large files, use chunked reading for preview
    try:
        if ext == ".csv":
            # Efficient preview using skiprows
            skip = (page - 1) * page_size
            df_header = pd.read_csv(dataset.file_path, nrows=0)
            columns = list(df_header.columns)
            df = pd.read_csv(
                dataset.file_path,
                skiprows=range(1, skip + 1) if skip > 0 else None,
                nrows=page_size,
                low_memory=False,
                on_bad_lines='skip'
            )
            if skip > 0:
                df.columns = columns
        else:
            df, _, error = parse_file(dataset.file_path, ext, dataset.selected_sheet)
            if error:
                raise HTTPException(status_code=500, detail=error)
            start = (page - 1) * page_size
            df = df.iloc[start:start + page_size]

        total_rows = dataset.row_count or len(df)
        df = df.replace({pd.NA: None, float("nan"): None})

        rows = []
        for _, row in df.iterrows():
            row_dict = {}
            for col, val in row.items():
                if isinstance(val, (np.integer,)):
                    row_dict[col] = int(val)
                elif isinstance(val, (np.floating,)):
                    row_dict[col] = None if np.isnan(val) else float(val)
                elif val is None or (not isinstance(val, (list, dict, bool)) and pd.isna(val)):
                    row_dict[col] = None
                else:
                    row_dict[col] = str(val) if not isinstance(val, (int, float, bool, type(None))) else val
            rows.append(row_dict)

        return {
            "columns": list(df.columns),
            "rows": rows,
            "total_rows": total_rows,
            "page": page,
            "page_size": page_size,
            "total_pages": max(1, (total_rows + page_size - 1) // page_size),
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Preview error: {str(e)}")


@router.post("/{dataset_id}/select-sheet")
async def select_sheet(
    dataset_id: int,
    background_tasks: BackgroundTasks,
    sheet_name: str = Form(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    dataset.selected_sheet = sheet_name
    dataset.status = "processing"
    db.commit()

    ext = f".{dataset.file_type}"
    background_tasks.add_task(
        _process_dataset_background, dataset.id, dataset.file_path, ext, settings.DATABASE_URL
    )
    return {"message": f"Sheet '{sheet_name}' selected. Reprocessing..."}


@router.delete("/{dataset_id}")
async def delete_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    if os.path.exists(dataset.file_path):
        os.remove(dataset.file_path)

    db.delete(dataset)
    db.commit()
    return {"message": "Dataset deleted"}


@router.get("/{dataset_id}/export/csv")
async def export_csv(
    dataset_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    ext = f".{dataset.file_type}"

    # Stream large CSV files
    if ext == ".csv":
        return StreamingResponse(
            open(dataset.file_path, "rb"),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={dataset.name}.csv"},
        )

    df, _, error = parse_file(dataset.file_path, ext, dataset.selected_sheet)
    if error:
        raise HTTPException(status_code=500, detail=error)

    csv_buffer = io.StringIO()
    df.to_csv(csv_buffer, index=False)
    csv_buffer.seek(0)
    return StreamingResponse(
        io.BytesIO(csv_buffer.getvalue().encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={dataset.name}.csv"},
    )


@router.get("/{dataset_id}/export/excel")
async def export_excel(
    dataset_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.query(Dataset).filter(
        Dataset.id == dataset_id, Dataset.user_id == current_user.id
    ).first()
    if not dataset:
        raise HTTPException(status_code=404, detail="Dataset not found")

    from ..services.export_service import export_to_excel
    ext = f".{dataset.file_type}"
    df, _, error = parse_file(dataset.file_path, ext, dataset.selected_sheet)
    if error:
        raise HTTPException(status_code=500, detail=error)

    # Limit Excel export to 1M rows (Excel limit)
    if len(df) > 1000000:
        df = df.iloc[:1000000]

    excel_data = export_to_excel(df, sheet_name=dataset.name[:31])
    return StreamingResponse(
        io.BytesIO(excel_data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={dataset.name}.xlsx"},
    )
