"""Lean ELN 웹 서버 (1단계).

화면 목록:
  /                 홈 (최근 기록)
  /projects         프로젝트 목록과 새 프로젝트 등록
  /upload           기록 올리기
  /records/{id}     기록 상세 (묶음, 지문, 시간 증명, 누락 검사)
  /archive          기록 보관함 (검색)
  /verify           파일 검증 (그때 그 파일이 맞는지)

주의: 1단계에는 로그인이 없어요. 로그인(5단계)이 생기기 전에는 회사 안에서만 쓰세요.
"""
import io
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from . import config
from .db import Base, SessionLocal, engine, get_db
from .models import Company, Project, Record, Timestamp
from .services import bundle as bundle_service
from .services.hashing import sha256_file

APP_DIR = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app):
    startup()
    yield


app = FastAPI(title="Lean ELN", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")

PDF_SOURCE_LABEL = {
    "converted": "자동 변환본 (원본과 모양이 다를 수 있음)",
    "user_pdf": "직접 올린 PDF",
    "original": "원본이 PDF",
    "none": "PDF 없음",
}


def kst(dt):
    """시각을 한국 시간으로 보기 좋게 바꿉니다."""
    if dt is None:
        return "-"
    from datetime import timedelta, timezone

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")


templates.env.filters["kst"] = kst
templates.env.globals["PDF_SOURCE_LABEL"] = PDF_SOURCE_LABEL


def startup() -> None:
    """서버가 켜질 때 한 번: 폴더와 표를 만들고, 회사가 없으면 하나 만듭니다."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(engine)
    # 1단계에서는 회사가 하나뿐이에요. 없으면 하나 만듭니다.
    with SessionLocal() as db:
        if db.scalar(select(Company).limit(1)) is None:
            db.add(Company(name="우리회사"))
            db.commit()


def current_company(db: Session) -> Company:
    return db.scalar(select(Company).order_by(Company.id).limit(1))


def render(request: Request, name: str, **ctx):
    ctx["active"] = ctx.get("active", "")
    return templates.TemplateResponse(request, name, ctx)


# ---------- 홈 ----------
@app.get("/")
def home(request: Request, db: Session = Depends(get_db)):
    company = current_company(db)
    recent = db.scalars(
        select(Record)
        .join(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Record.project), selectinload(Record.timestamps))
        .order_by(Record.id.desc())
        .limit(10)
    ).all()
    project_count = len(company.projects)
    return render(
        request, "home.html", active="home", company=company, recent=recent,
        project_count=project_count,
    )


# ---------- 프로젝트 ----------
@app.get("/projects")
def projects(request: Request, db: Session = Depends(get_db)):
    company = current_company(db)
    rows = db.scalars(
        select(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Project.records))
        .order_by(Project.id.desc())
    ).all()
    return render(request, "projects.html", active="projects", projects=rows, today=date.today())


@app.post("/projects")
def create_project(
    name: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    leader_name: str = Form(""),
    db: Session = Depends(get_db),
):
    name = name.strip()
    if not name:
        raise HTTPException(400, "과제명을 입력해 주세요.")
    company = current_company(db)
    db.add(
        Project(
            company_id=company.id,
            name=name,
            start_date=date.fromisoformat(start_date) if start_date else None,
            end_date=date.fromisoformat(end_date) if end_date else None,
            leader_name=leader_name.strip(),
        )
    )
    db.commit()
    return RedirectResponse("/projects", status_code=303)


# ---------- 기록 올리기 ----------
@app.get("/upload")
def upload_form(request: Request, db: Session = Depends(get_db)):
    company = current_company(db)
    rows = db.scalars(
        select(Project).where(Project.company_id == company.id).order_by(Project.id.desc())
    ).all()
    return render(request, "upload.html", active="upload", projects=rows)


def _save_upload(upload: UploadFile, folder: Path, name: str) -> Path:
    path = folder / name
    size = 0
    with open(path, "wb") as f:
        while chunk := upload.file.read(1024 * 1024):
            size += len(chunk)
            if size > config.MAX_UPLOAD_BYTES:
                raise HTTPException(413, "파일이 너무 커요.")
            f.write(chunk)
    return path


@app.post("/upload")
def upload(
    project_id: int = Form(...),
    writer_name: str = Form(""),
    memo: str = Form(""),
    plan: str = Form("free"),
    file: UploadFile = File(...),
    user_pdf: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    company = current_company(db)
    project = db.get(Project, project_id)
    if project is None or project.company_id != company.id:
        raise HTTPException(404, "프로젝트를 찾을 수 없어요.")
    if not file.filename:
        raise HTTPException(400, "파일을 골라 주세요.")
    plan = "paid" if plan == "paid" else "free"

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        original_path = _save_upload(file, tmpdir, "upload" + Path(file.filename).suffix.lower())
        user_pdf_path = None
        if user_pdf is not None and user_pdf.filename:
            if not user_pdf.filename.lower().endswith(".pdf"):
                raise HTTPException(400, "함께 올리는 파일은 PDF여야 해요.")
            user_pdf_path = _save_upload(user_pdf, tmpdir, "user.pdf")

        result = bundle_service.create_bundle(
            original_path=original_path,
            original_name=Path(file.filename).name,
            user_pdf_path=user_pdf_path,
            meta={
                "company": company.name,
                "project": {"id": project.id, "name": project.name},
                "writer": writer_name.strip(),
                "memo": memo.strip(),
                "plan": plan,
            },
        )

    record = Record(
        project_id=project.id,
        writer_name=writer_name.strip(),
        memo=memo.strip(),
        plan=plan,
        original_name=Path(file.filename).name,
        original_sha256=result.original_sha256,
        original_size=result.original_size,
        pdf_name=result.pdf_name,
        pdf_sha256=result.pdf_sha256,
        pdf_source=result.pdf_source,
        text_check=result.text_check,
        text_missing_ratio=result.text_missing_ratio,
        convert_error=result.convert_error,
        bundle_sha256=result.bundle_sha256,
        storage_dir=str(result.storage_dir),
    )
    db.add(record)
    db.flush()
    for i, t in enumerate(result.timestamps, start=1):
        db.add(
            Timestamp(
                record_id=record.id,
                tsa_url=t.tsa_url,
                status="granted" if t.ok else "failed",
                gen_time=t.gen_time,
                token_file=f"tsa_{i}.tsr" if t.ok else "",
                error=t.error,
            )
        )
    db.commit()
    return RedirectResponse(f"/records/{record.id}?new=1", status_code=303)


# ---------- 기록 상세와 내려받기 ----------
def _get_record(db: Session, record_id: int) -> Record:
    company = current_company(db)
    record = db.scalar(
        select(Record)
        .where(Record.id == record_id)
        .options(selectinload(Record.project), selectinload(Record.timestamps))
    )
    if record is None or record.project.company_id != company.id:
        raise HTTPException(404, "기록을 찾을 수 없어요.")
    return record


@app.get("/records/{record_id}")
def record_detail(record_id: int, request: Request, new: int = 0, db: Session = Depends(get_db)):
    record = _get_record(db, record_id)
    return render(
        request, "record.html", active="archive", record=record, is_new=bool(new),
        warn_ratio=config.TEXT_MISSING_WARN_RATIO,
    )


def _stored(record: Record, name: str) -> Path:
    path = Path(record.storage_dir) / name
    if not path.exists():
        raise HTTPException(404, "파일이 없어요.")
    return path


@app.get("/records/{record_id}/original")
def download_original(record_id: int, db: Session = Depends(get_db)):
    record = _get_record(db, record_id)
    folder = Path(record.storage_dir)
    original = next(folder.glob("original*"), None)
    if original is None:
        raise HTTPException(404, "원본이 없어요.")
    return FileResponse(original, filename=record.original_name)


@app.get("/records/{record_id}/pdf")
def download_pdf(record_id: int, db: Session = Depends(get_db)):
    record = _get_record(db, record_id)
    if record.pdf_source == "original":
        return download_original(record_id, db)
    path = _stored(record, "bundle.pdf")
    return FileResponse(path, filename=record.pdf_name, media_type="application/pdf")


@app.get("/records/{record_id}/proof")
def download_proof(record_id: int, db: Session = Depends(get_db)):
    """증명 파일 묶음(zip): 묶음 기록 + 시간 증명서 + 확인 방법 안내."""
    record = _get_record(db, record_id)
    folder = Path(record.storage_dir)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(folder / "manifest.json", "manifest.json")
        lines = [
            "Lean ELN 증명 파일 안내",
            "",
            f"묶음 지문(SHA-256): {record.bundle_sha256}",
            "",
            "manifest.json  : 원본 파일과 PDF의 지문, 올린 시각, 프로젝트 정보가 담긴 묶음 기록",
            "tsa_N.tsr      : 위 묶음 지문에 찍힌 RFC 3161 시간 증명서",
            "",
            "직접 확인하는 방법 (OpenSSL):",
            "  openssl ts -reply -in tsa_1.tsr -token_in -text",
            "  → 'Message data' 값이 위 묶음 지문과 같고, 'Time stamp' 가 증명 시각이에요.",
            "",
        ]
        for t in record.timestamps:
            if t.status == "granted" and t.token_file:
                z.write(folder / t.token_file, t.token_file)
                lines.append(f"{t.token_file}: {t.tsa_url} / {kst(t.gen_time)} (한국 시간)")
        z.writestr("README.txt", "\n".join(lines))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="proof_{record.id}.zip"'},
    )


# ---------- 기록 보관함 ----------
@app.get("/archive")
def archive(
    request: Request, q: str = "", project_id: int | None = None, db: Session = Depends(get_db)
):
    company = current_company(db)
    stmt = (
        select(Record)
        .join(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Record.project), selectinload(Record.timestamps))
        .order_by(Record.id.desc())
    )
    if project_id:
        stmt = stmt.where(Record.project_id == project_id)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Record.original_name.ilike(like), Record.memo.ilike(like), Record.writer_name.ilike(like))
        )
    rows = db.scalars(stmt.limit(500)).all()
    project_rows = db.scalars(
        select(Project).where(Project.company_id == company.id).order_by(Project.id.desc())
    ).all()
    return render(
        request, "archive.html", active="archive", records=rows, projects=project_rows,
        q=q, project_id=project_id,
    )


# ---------- 파일 검증 ----------
@app.get("/verify")
def verify_form(request: Request):
    return render(request, "verify.html", active="verify", result=None)


@app.post("/verify")
def verify(request: Request, file: UploadFile = File(...), db: Session = Depends(get_db)):
    with tempfile.TemporaryDirectory() as tmp:
        path = _save_upload(file, Path(tmp), "check")
        digest = sha256_file(path)
    company = current_company(db)
    record = db.scalar(
        select(Record)
        .join(Project)
        .where(Project.company_id == company.id)
        .where(
            or_(
                Record.original_sha256 == digest,
                Record.pdf_sha256 == digest,
                Record.bundle_sha256 == digest,
            )
        )
        .options(selectinload(Record.project), selectinload(Record.timestamps))
        .limit(1)
    )
    matched_as = None
    if record is not None:
        if record.original_sha256 == digest:
            matched_as = "원본 파일"
        elif record.pdf_sha256 == digest:
            matched_as = "보기용 PDF"
        else:
            matched_as = "묶음 기록(manifest.json)"
    return render(
        request, "verify.html", active="verify",
        result={"digest": digest, "record": record, "matched_as": matched_as, "name": file.filename},
    )
