"""Lean ELN 웹 서버 (2단계).

화면 목록:
  /                 홈 (최근 기록)
  /projects         프로젝트 목록과 새 프로젝트 등록
  /projects/{id}    프로젝트 상세 (기본 정보 수정, 참여자와 역할 관리)
  /upload           기록 올리기
  /records/{id}     기록 상세 (묶음, 지문, 시간 증명, 누락 검사)
  /archive          기록 보관함 (검색)
  /verify           파일 검증 (그때 그 파일이 맞는지)

주의: 아직 로그인이 없어요. 로그인(5단계)이 생기기 전에는 회사 안에서만 쓰세요.
"""
import io
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import date
from urllib.parse import quote
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session, selectinload

from . import config
from .db import Base, SessionLocal, engine, get_db
from .models import ROLE_HELP, ROLES, Company, Project, ProjectMember, Record, Timestamp, utcnow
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
templates.env.globals["ROLES"] = ROLES
templates.env.globals["ROLE_HELP"] = ROLE_HELP


def startup() -> None:
    """서버가 켜질 때 한 번: 폴더와 표를 만들고, 회사가 없으면 하나 만듭니다."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 서버 안의 일꾼(worker) 여러 개가 동시에 켜지면서 표를 동시에 만들다 부딪히지 않게,
    # PostgreSQL에서는 "자물쇠"를 잡은 일꾼 하나만 준비 작업을 하고 나머지는 기다립니다.
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(7240611)"))
        Base.metadata.create_all(conn)
        with Session(bind=conn) as db:
            # 지금은 회사가 하나뿐이에요. 없으면 하나 만듭니다.
            if db.scalar(select(Company).limit(1)) is None:
                db.add(Company(name="우리회사"))
                db.flush()
            _move_old_leaders(db)
            db.flush()


def _move_old_leaders(db: Session) -> None:
    """1단계에서 이름만 적어 둔 연구책임자를 참여자 표로 옮깁니다 (한 번만 일어나요)."""
    projects_without_members = db.scalars(
        select(Project).where(~Project.members.any()).where(Project.leader_name != "")
    ).all()
    for p in projects_without_members:
        db.add(ProjectMember(project_id=p.id, name=p.leader_name, role="leader"))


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
def _clean_email(email: str) -> str:
    email = email.strip()
    if email and ("@" not in email or " " in email or len(email) > 200):
        raise ValueError(f"이메일 형식이 이상해요: {email}")
    return email.lower()


def _parse_people(text: str) -> list[tuple[str, str]]:
    """여러 줄 입력을 (이름, 이메일) 목록으로 바꿉니다.

    한 줄에 한 명: "이연구" 또는 "이연구, lee@company.com"
    """
    people = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        name, _, email = line.partition(",")
        name = name.strip()
        if not name:
            continue
        people.append((name[:100], _clean_email(email)))
    return people


def _get_project(db: Session, project_id: int) -> Project:
    company = current_company(db)
    project = db.scalar(
        select(Project)
        .where(Project.id == project_id)
        .options(selectinload(Project.members), selectinload(Project.records))
    )
    if project is None or project.company_id != company.id:
        raise HTTPException(404, "프로젝트를 찾을 수 없어요.")
    return project


def _back(project_id: int, msg: str = "", error: bool = False) -> RedirectResponse:
    url = f"/projects/{project_id}"
    if msg:
        url += f"?{'error' if error else 'msg'}={quote(msg)}"
    return RedirectResponse(url, status_code=303)


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise HTTPException(400, f"날짜 형식이 이상해요: {value}")


@app.get("/projects")
def projects(request: Request, error: str = "", db: Session = Depends(get_db)):
    company = current_company(db)
    rows = db.scalars(
        select(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Project.records), selectinload(Project.members))
        .order_by(Project.id.desc())
    ).all()
    return render(
        request, "projects.html", active="projects", projects=rows, today=date.today(), error=error
    )


@app.post("/projects")
def create_project(
    name: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    leader_name: str = Form(""),
    leader_email: str = Form(""),
    members_text: str = Form(""),
    viewers_text: str = Form(""),
    db: Session = Depends(get_db),
):
    name = name.strip()
    leader_name = leader_name.strip()
    if not name:
        raise HTTPException(400, "과제명을 입력해 주세요.")
    if not leader_name:
        raise HTTPException(400, "연구책임자 이름을 입력해 주세요.")
    try:
        leader_email = _clean_email(leader_email)
        members = _parse_people(members_text)
        viewers = _parse_people(viewers_text)
    except ValueError as e:
        return RedirectResponse(f"/projects?error={quote(str(e))}", status_code=303)

    company = current_company(db)
    project = Project(
        company_id=company.id,
        name=name,
        start_date=_parse_date(start_date),
        end_date=_parse_date(end_date),
        leader_name=leader_name,
    )
    db.add(project)
    db.flush()
    db.add(ProjectMember(project_id=project.id, name=leader_name[:100], email=leader_email, role="leader"))
    for person_name, email in members:
        db.add(ProjectMember(project_id=project.id, name=person_name, email=email, role="member"))
    for person_name, email in viewers:
        db.add(ProjectMember(project_id=project.id, name=person_name, email=email, role="viewer"))
    db.commit()
    return RedirectResponse(f"/projects/{project.id}?msg={quote('프로젝트를 등록했어요.')}", status_code=303)


@app.get("/projects/{project_id}")
def project_detail(
    project_id: int, request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db)
):
    project = _get_project(db, project_id)
    ended = [m for m in project.members if not m.active]
    return render(
        request, "project.html", active="projects", project=project, ended=ended,
        msg=msg, error=error,
    )


@app.post("/projects/{project_id}/edit")
def edit_project(
    project_id: int,
    name: str = Form(...),
    start_date: str = Form(""),
    end_date: str = Form(""),
    db: Session = Depends(get_db),
):
    project = _get_project(db, project_id)
    if not name.strip():
        return _back(project_id, "과제명을 입력해 주세요.", error=True)
    project.name = name.strip()
    project.start_date = _parse_date(start_date)
    project.end_date = _parse_date(end_date)
    db.commit()
    return _back(project_id, "기본 정보를 저장했어요.")


@app.post("/projects/{project_id}/members")
def add_member(
    project_id: int,
    name: str = Form(""),
    email: str = Form(""),
    role: str = Form("member"),
    db: Session = Depends(get_db),
):
    project = _get_project(db, project_id)
    name = name.strip()
    if not name:
        return _back(project_id, "이름을 입력해 주세요.", error=True)
    if role not in ROLES:
        return _back(project_id, "역할을 골라 주세요.", error=True)
    try:
        email = _clean_email(email)
    except ValueError as e:
        return _back(project_id, str(e), error=True)
    if email and any(m.email == email for m in project.active_members):
        return _back(project_id, f"{email} 은(는) 이미 참여 중이에요.", error=True)
    db.add(ProjectMember(project_id=project.id, name=name[:100], email=email, role=role))
    db.commit()
    return _back(project_id, f"{name} 님을 {ROLES[role]}(으)로 추가했어요.")


def _get_member(project: Project, member_id: int) -> ProjectMember:
    member = next((m for m in project.members if m.id == member_id), None)
    if member is None:
        raise HTTPException(404, "참여자를 찾을 수 없어요.")
    return member


def _is_last_leader(project: Project, member: ProjectMember) -> bool:
    return member.active and member.role == "leader" and len(project.leaders) <= 1


@app.post("/projects/{project_id}/members/{member_id}/role")
def change_role(project_id: int, member_id: int, role: str = Form(...), db: Session = Depends(get_db)):
    project = _get_project(db, project_id)
    member = _get_member(project, member_id)
    if role not in ROLES:
        return _back(project_id, "역할을 골라 주세요.", error=True)
    if role != "leader" and _is_last_leader(project, member):
        return _back(project_id, "연구책임자는 최소 1명 있어야 해요. 다른 사람을 먼저 연구책임자로 지정해 주세요.", error=True)
    member.role = role
    db.commit()
    return _back(project_id, f"{member.name} 님의 역할을 {ROLES[role]}(으)로 바꿨어요.")


@app.post("/projects/{project_id}/members/{member_id}/leave")
def member_leave(project_id: int, member_id: int, db: Session = Depends(get_db)):
    project = _get_project(db, project_id)
    member = _get_member(project, member_id)
    if _is_last_leader(project, member):
        return _back(project_id, "연구책임자는 최소 1명 있어야 해요. 다른 사람을 먼저 연구책임자로 지정해 주세요.", error=True)
    member.active = False
    member.left_at = utcnow()
    db.commit()
    return _back(project_id, f"{member.name} 님을 참여 종료로 바꿨어요. 이미 올린 기록은 그대로 남아요.")


@app.post("/projects/{project_id}/members/{member_id}/rejoin")
def member_rejoin(project_id: int, member_id: int, db: Session = Depends(get_db)):
    project = _get_project(db, project_id)
    member = _get_member(project, member_id)
    if member.email and any(m.email == member.email for m in project.active_members):
        return _back(project_id, f"{member.email} 은(는) 이미 참여 중이에요.", error=True)
    member.active = True
    member.left_at = None
    db.commit()
    return _back(project_id, f"{member.name} 님이 다시 참여해요.")


# ---------- 기록 올리기 ----------
@app.get("/upload")
def upload_form(request: Request, project_id: int | None = None, db: Session = Depends(get_db)):
    company = current_company(db)
    rows = db.scalars(
        select(Project)
        .where(Project.company_id == company.id)
        .options(selectinload(Project.members))
        .order_by(Project.id.desc())
    ).all()
    return render(request, "upload.html", active="upload", projects=rows, selected_id=project_id)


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
    writer_member_id: int | None = Form(None),
    memo: str = Form(""),
    plan: str = Form("free"),
    file: UploadFile = File(...),
    user_pdf: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    company = current_company(db)
    project = _get_project(db, project_id)
    # 기록자는 이 프로젝트의 연구책임자·참여연구원 중 한 명이어야 해요 (열람자는 못 올려요).
    writer = next((m for m in project.writers if m.id == writer_member_id), None)
    if writer is None:
        raise HTTPException(400, "기록자를 참여자 목록에서 골라 주세요. 열람자는 기록을 올릴 수 없어요.")
    writer_name = writer.name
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
                "writer": {"name": writer_name, "email": writer.email, "role": ROLES[writer.role]},
                "memo": memo.strip(),
                "plan": plan,
            },
        )

    record = Record(
        project_id=project.id,
        writer_name=writer_name,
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
