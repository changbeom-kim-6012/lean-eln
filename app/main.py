"""Lean ELN 웹 서버 (2단계).

화면 목록:
  /                 홈 (최근 기록)
  /projects         프로젝트 목록과 새 프로젝트 등록
  /projects/{id}    프로젝트 상세 (기본 정보 수정, 참여자와 역할 관리)
  /settings/people  설정 → 구성원 명부 (기업 관리자가 회사 사람을 등록)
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
from sqlalchemy import inspect, or_, select, text
from sqlalchemy.orm import Session, selectinload

from . import config
from .db import Base, SessionLocal, engine, get_db
from .models import ROLE_HELP, ROLES, Company, Person, Project, ProjectMember, Record, Timestamp, utcnow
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
    """서버가 켜질 때 한 번: 폴더와 표를 만들고, 예전 자료를 새 구조로 옮깁니다."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 서버 안의 일꾼(worker) 여러 개가 동시에 켜지면서 표를 동시에 만들다 부딪히지 않게,
    # PostgreSQL에서는 "자물쇠"를 잡은 일꾼 하나만 준비 작업을 하고 나머지는 기다립니다.
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(7240611)"))
        Base.metadata.create_all(conn)
        _add_missing_columns(conn)
        with Session(bind=conn) as db:
            # 지금은 회사가 하나뿐이에요. 없으면 하나 만듭니다.
            if db.scalar(select(Company).limit(1)) is None:
                db.add(Company(name="우리회사"))
                db.flush()
            _move_old_leaders(db)
            db.flush()
            _link_members_to_people(db)
            db.flush()


def _add_missing_columns(conn) -> None:
    """이미 있는 표에 새 칸이 필요하면 덧붙입니다 (기존 자료는 그대로)."""
    cols = {c["name"] for c in inspect(conn).get_columns("project_members")}
    if "person_id" not in cols:
        conn.execute(text("ALTER TABLE project_members ADD COLUMN person_id INTEGER REFERENCES people(id)"))


def _move_old_leaders(db: Session) -> None:
    """1단계에서 이름만 적어 둔 연구책임자를 참여자 표로 옮깁니다 (한 번만 일어나요)."""
    projects_without_members = db.scalars(
        select(Project).where(~Project.members.any()).where(Project.leader_name != "")
    ).all()
    for p in projects_without_members:
        db.add(ProjectMember(project_id=p.id, name=p.leader_name, role="leader"))


def _link_members_to_people(db: Session) -> None:
    """명부와 연결 안 된 참여자를 구성원 명부로 옮깁니다.

    같은 회사에서 이메일이 같으면(이메일이 없으면 이름이 같으면) 같은 사람으로 봅니다.
    """
    loose = db.scalars(
        select(ProjectMember).where(ProjectMember.person_id.is_(None)).options(selectinload(ProjectMember.project))
    ).all()
    for m in loose:
        company_id = m.project.company_id
        stmt = select(Person).where(Person.company_id == company_id)
        stmt = stmt.where(Person.email == m.email) if m.email else stmt.where(Person.name == m.name, Person.email == "")
        person = db.scalar(stmt.limit(1))
        if person is None:
            person = Person(company_id=company_id, name=m.name, email=m.email)
            db.add(person)
            db.flush()
        m.person_id = person.id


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


# ---------- 설정 → 구성원 명부 ----------
def _clean_email(email: str) -> str:
    email = email.strip()
    if email and ("@" not in email or " " in email or len(email) > 200):
        raise ValueError(f"이메일 형식이 이상해요: {email}")
    return email.lower()


def _people_back(msg: str = "", error: bool = False) -> RedirectResponse:
    url = "/settings/people"
    if msg:
        url += f"?{'error' if error else 'msg'}={quote(msg)}"
    return RedirectResponse(url, status_code=303)


def _email_taken(db: Session, company_id: int, email: str, except_id: int | None = None) -> bool:
    if not email:
        return False
    stmt = select(Person).where(Person.company_id == company_id, Person.email == email)
    if except_id:
        stmt = stmt.where(Person.id != except_id)
    return db.scalar(stmt.limit(1)) is not None


def _active_people(db: Session, company: Company) -> list[Person]:
    return db.scalars(
        select(Person).where(Person.company_id == company.id, Person.active.is_(True)).order_by(Person.name)
    ).all()


@app.get("/settings")
def settings_home():
    return RedirectResponse("/settings/people", status_code=303)


@app.get("/settings/people")
def people_page(request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db)):
    company = current_company(db)
    people = db.scalars(
        select(Person)
        .where(Person.company_id == company.id)
        .options(selectinload(Person.memberships).selectinload(ProjectMember.project))
        .order_by(Person.active.desc(), Person.name)
    ).all()
    return render(request, "people.html", active="settings", people=people, msg=msg, error=error)


@app.post("/settings/people")
def add_people(
    name: str = Form(""),
    email: str = Form(""),
    department: str = Form(""),
    bulk: str = Form(""),
    db: Session = Depends(get_db),
):
    """한 명 추가 또는 여러 줄 한꺼번에 추가 (한 줄에: 이름, 이메일, 부서)."""
    company = current_company(db)
    rows = []
    if name.strip():
        rows.append((name, email, department))
    for line in bulk.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if parts and parts[0]:
            rows.append((parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""))
    if not rows:
        return _people_back("이름을 입력해 주세요.", error=True)
    added, skipped = [], []
    for n, e, d in rows:
        try:
            e = _clean_email(e)
        except ValueError as err:
            return _people_back(str(err), error=True)
        if _email_taken(db, company.id, e) or (e and e in [x[1] for x in added]):
            skipped.append(f"{n}({e})")
            continue
        db.add(Person(company_id=company.id, name=n.strip()[:100], email=e, department=d.strip()[:100]))
        added.append((n, e))
    db.commit()
    msg = f"{len(added)}명을 등록했어요."
    if skipped:
        msg += f" 이미 같은 이메일이 있어 건너뜀: {', '.join(skipped)}"
    return _people_back(msg, error=not added)


def _get_person(db: Session, person_id: int) -> Person:
    person = db.scalar(
        select(Person).where(Person.id == person_id).options(selectinload(Person.memberships))
    )
    if person is None or person.company_id != current_company(db).id:
        raise HTTPException(404, "구성원을 찾을 수 없어요.")
    return person


@app.post("/settings/people/{person_id}/edit")
def edit_person(
    person_id: int,
    name: str = Form(""),
    email: str = Form(""),
    department: str = Form(""),
    db: Session = Depends(get_db),
):
    person = _get_person(db, person_id)
    if not name.strip():
        return _people_back("이름을 입력해 주세요.", error=True)
    try:
        email = _clean_email(email)
    except ValueError as err:
        return _people_back(str(err), error=True)
    if _email_taken(db, person.company_id, email, except_id=person.id):
        return _people_back(f"{email} 은(는) 다른 구성원이 쓰고 있어요.", error=True)
    person.name, person.email, person.department = name.strip()[:100], email, department.strip()[:100]
    # 프로젝트 참여자 목록의 이름·이메일도 함께 맞춥니다. (이미 올린 기록의 이름은 그대로 남아요.)
    for m in person.memberships:
        m.name, m.email = person.name, person.email
    db.commit()
    return _people_back(f"{person.name} 님 정보를 저장했어요.")


@app.post("/settings/people/{person_id}/deactivate")
def deactivate_person(person_id: int, db: Session = Depends(get_db)):
    """퇴사 등: 사용 중지. 참여 중인 프로젝트도 모두 '참여 종료'가 됩니다."""
    person = _get_person(db, person_id)
    for m in person.memberships:
        if m.active and m.role == "leader":
            project = _get_project(db, m.project_id)
            if len(project.leaders) <= 1:
                return _people_back(
                    f"{person.name} 님은 '{project.name}'의 유일한 연구책임자예요. "
                    "그 프로젝트에서 다른 연구책임자를 먼저 지정해 주세요.", error=True)
    now = utcnow()
    for m in person.memberships:
        if m.active:
            m.active, m.left_at = False, now
    person.active, person.left_at = False, now
    db.commit()
    return _people_back(f"{person.name} 님을 사용 중지했어요. 이미 올린 기록은 그대로 남아요.")


@app.post("/settings/people/{person_id}/activate")
def activate_person(person_id: int, db: Session = Depends(get_db)):
    person = _get_person(db, person_id)
    person.active, person.left_at = True, None
    db.commit()
    return _people_back(f"{person.name} 님을 다시 사용으로 바꿨어요. 프로젝트에는 다시 추가해 주세요.")


# ---------- 프로젝트 ----------
def _get_project(db: Session, project_id: int) -> Project:
    company = current_company(db)
    project = db.scalar(
        select(Project)
        .where(Project.id == project_id)
        .options(
            selectinload(Project.members).selectinload(ProjectMember.person),
            selectinload(Project.records),
        )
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


def _add_membership(db: Session, project: Project, person: Person, role: str) -> None:
    db.add(ProjectMember(project_id=project.id, person_id=person.id, name=person.name,
                         email=person.email, role=role))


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
        request, "projects.html", active="projects", projects=rows, today=date.today(),
        error=error, people=_active_people(db, company),
    )


@app.post("/projects")
async def create_project(request: Request, db: Session = Depends(get_db)):
    """새 프로젝트. 화면의 구성원 목록에서 사람마다 role_<번호> 로 역할이 넘어와요."""
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "과제명을 입력해 주세요.")
    company = current_company(db)
    people = {p.id: p for p in _active_people(db, company)}
    picks = []
    for key, value in form.items():
        if key.startswith("role_") and value in ROLES:
            person = people.get(int(key[5:])) if key[5:].isdigit() else None
            if person:
                picks.append((person, value))
    if not any(role == "leader" for _, role in picks):
        return RedirectResponse(
            f"/projects?error={quote('연구책임자를 1명 이상 골라 주세요.')}", status_code=303
        )
    project = Project(
        company_id=company.id,
        name=name,
        start_date=_parse_date(str(form.get("start_date", ""))),
        end_date=_parse_date(str(form.get("end_date", ""))),
        leader_name=", ".join(p.name for p, r in picks if r == "leader")[:100],
    )
    db.add(project)
    db.flush()
    for person, role in picks:
        _add_membership(db, project, person, role)
    db.commit()
    return RedirectResponse(f"/projects/{project.id}?msg={quote('프로젝트를 등록했어요.')}", status_code=303)


@app.get("/projects/{project_id}")
def project_detail(
    project_id: int, request: Request, msg: str = "", error: str = "", db: Session = Depends(get_db)
):
    project = _get_project(db, project_id)
    ended = [m for m in project.members if not m.active]
    in_project = {m.person_id for m in project.active_members}
    candidates = [p for p in _active_people(db, current_company(db)) if p.id not in in_project]
    return render(
        request, "project.html", active="projects", project=project, ended=ended,
        candidates=candidates, msg=msg, error=error,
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
    person_id: int | None = Form(None),
    role: str = Form("member"),
    db: Session = Depends(get_db),
):
    project = _get_project(db, project_id)
    if role not in ROLES:
        return _back(project_id, "역할을 골라 주세요.", error=True)
    person = db.get(Person, person_id) if person_id else None
    if person is None or person.company_id != project.company_id or not person.active:
        return _back(project_id, "구성원 명부에서 사람을 골라 주세요.", error=True)
    if any(m.person_id == person.id for m in project.active_members):
        return _back(project_id, f"{person.name} 님은 이미 참여 중이에요.", error=True)
    _add_membership(db, project, person, role)
    db.commit()
    return _back(project_id, f"{person.name} 님을 {ROLES[role]}(으)로 추가했어요.")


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
    if member.person and not member.person.active:
        return _back(project_id, f"{member.name} 님은 구성원 명부에서 사용 중지 상태예요. 설정에서 먼저 다시 사용으로 바꿔 주세요.", error=True)
    if any(m.person_id == member.person_id for m in project.active_members):
        return _back(project_id, f"{member.name} 님은 이미 참여 중이에요.", error=True)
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
