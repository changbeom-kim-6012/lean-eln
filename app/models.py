"""데이터베이스 표(테이블) 정의.

- Company: 고객 회사
- Person: 회사 구성원 명부 (기업 관리자가 한 번 등록, 프로젝트에서는 골라 쓰기)
- Project: 연구 과제
- ProjectMember: 프로젝트 참여자와 역할 (연구책임자 / 참여연구원 / 열람자)
- Record: 한 번 올린 기록 = 원본 파일 + PDF 묶음
- Timestamp: 기록 묶음에 찍힌 시간 증명 (타임스탬프 서버 1곳당 1개)
- LoginSession: 로그인 상태 (브라우저 쿠키 하나 = 한 줄)
- Invoice: 청구서 (수퍼관리자가 관리, 입금·세금계산서 기록)
- AuditLog: 중요한 일 기록 (로그인 성공/실패, 수퍼관리자 작업)
- Signature: 기록자 서명 / 연구책임자 점검 서명 (서명에도 시간 증명을 받아요)
"""
from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    # 회사 전체에 OTP(휴대폰 인증 앱)를 꼭 쓰게 할지
    otp_required: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    # ----- 수퍼관리자용 (6단계) -----
    # 상태: active 정상 / grace 유예 / readonly 읽기 전용 / terminating 해지 예정
    status: Mapped[str] = mapped_column(String(20), default="active")
    status_note: Mapped[str] = mapped_column(Text, default="")
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    terminate_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    monthly_fee: Mapped[int] = mapped_column(Integer, default=0)  # 월 기본료 (원, 부가세 별도)
    business_no: Mapped[str] = mapped_column(String(20), default="")  # 사업자등록번호
    billing_name: Mapped[str] = mapped_column(String(100), default="")  # 청구 담당자
    billing_email: Mapped[str] = mapped_column(String(200), default="")
    billing_phone: Mapped[str] = mapped_column(String(50), default="")
    admin_memo: Mapped[str] = mapped_column(Text, default="")  # 수퍼관리자만 보는 메모
    # ----- 7단계: 크레딧 -----
    credit_balance: Mapped[int] = mapped_column(Integer, default=0)  # 남은 크레딧 (유료 건 수)
    credit_price: Mapped[int] = mapped_column(Integer, default=0)  # 1건 단가 (원, 0이면 기본값)

    @property
    def can_write(self) -> bool:
        """올리기·서명·새 프로젝트가 되는지. 읽기 전용/해지 예정이면 막혀요 (열람·내보내기는 항상 가능)."""
        return self.status in ("active", "grace")

    @property
    def status_label(self) -> str:
        return COMPANY_STATUS.get(self.status, self.status)

    projects: Mapped[list["Project"]] = relationship(back_populates="company")
    people: Mapped[list["Person"]] = relationship(back_populates="company", order_by="Person.name")


class Person(Base):
    """회사 구성원. 퇴사해도 지우지 않고 '사용 중지'로 둡니다 (과거 기록에 이름이 남아야 해요).

    5단계(로그인)에서 이 명부의 이메일로 계정을 만들 예정이에요.
    """

    __tablename__ = "people"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(200), default="")
    department: Mapped[str] = mapped_column(String(100), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # ----- 로그인 (5단계) -----
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)  # 기업 관리자
    is_super: Mapped[bool] = mapped_column(Boolean, default=False)  # 수퍼관리자 (서비스 운영자)
    password_hash: Mapped[str] = mapped_column(String(300), default="")
    totp_secret: Mapped[str] = mapped_column(String(64), default="")
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # 초대·비밀번호 재설정 링크 (링크 자체가 아니라 지문만 저장)
    invite_token_hash: Mapped[str] = mapped_column(String(64), default="", index=True)
    invite_expires: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    company: Mapped[Company] = relationship(back_populates="people")
    memberships: Mapped[list["ProjectMember"]] = relationship(back_populates="person")

    @property
    def can_login(self) -> bool:
        return bool(self.active and self.email and self.password_hash)

    @property
    def label(self) -> str:
        """목록에 보일 이름: 이름 (부서)"""
        return f"{self.name} ({self.department})" if self.department else self.name


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(300))
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 1단계에서 쓰던 칸. 2단계부터는 참여자 표(ProjectMember)를 씁니다.
    # 예전 자료를 옮길 때만 읽어요.
    leader_name: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    company: Mapped[Company] = relationship(back_populates="projects")
    records: Mapped[list["Record"]] = relationship(back_populates="project")
    members: Mapped[list["ProjectMember"]] = relationship(
        back_populates="project", order_by="ProjectMember.id"
    )

    @property
    def active_members(self) -> list["ProjectMember"]:
        """지금 참여 중인 사람들 (역할 순서: 책임자 → 연구원 → 열람자)."""
        order = {r: i for i, r in enumerate(ROLES)}
        return sorted((m for m in self.members if m.active), key=lambda m: (order.get(m.role, 9), m.id))

    @property
    def leaders(self) -> list["ProjectMember"]:
        return [m for m in self.active_members if m.role == "leader"]

    @property
    def writers(self) -> list["ProjectMember"]:
        """기록을 올릴 수 있는 사람 = 연구책임자 + 참여연구원."""
        return [m for m in self.active_members if m.role in WRITER_ROLES]


# 역할: 저장할 때 쓰는 이름 → 화면에 보이는 이름
ROLES = {
    "leader": "연구책임자",
    "member": "참여연구원",
    "viewer": "열람자",
}
ROLE_HELP = {
    "leader": "기록 올리기 + 점검·서명(3단계) + 참여자 관리",
    "member": "기록 올리기",
    "viewer": "보기만 (외부 위원, 경영진 등)",
}
WRITER_ROLES = ("leader", "member")


class ProjectMember(Base):
    """프로젝트 참여자. 사람은 같아도 프로젝트마다 역할이 다를 수 있어요.

    기록과 연결된 사람이 있을 수 있어서 지우지 않고 '참여 종료'로 표시합니다.
    사람은 구성원 명부(Person)에서 고릅니다.
    """

    __tablename__ = "project_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    # 구성원 명부의 사람. 이름·이메일은 명부를 고칠 때 함께 맞춰집니다.
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(20), default="member")  # leader / member / viewer
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    project: Mapped[Project] = relationship(back_populates="members")
    person: Mapped[Person | None] = relationship(back_populates="memberships")

    @property
    def department(self) -> str:
        return self.person.department if self.person else ""

    @property
    def role_label(self) -> str:
        return ROLES.get(self.role, self.role)


class Record(Base):
    __tablename__ = "records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    # 올린 사람 이름 (참여자 목록에서 고른 사람). 이름이 나중에 바뀌어도 기록 당시 이름이 남아요.
    writer_name: Mapped[str] = mapped_column(String(100), default="")
    # 올린 사람 (프로젝트 참여자). 기록자 서명은 이 사람만 할 수 있어요.
    writer_member_id: Mapped[int | None] = mapped_column(
        ForeignKey("project_members.id"), nullable=True, index=True
    )
    memo: Mapped[str] = mapped_column(Text, default="")
    plan: Mapped[str] = mapped_column(String(10), default="free")  # free / paid

    original_name: Mapped[str] = mapped_column(String(500))
    original_sha256: Mapped[str] = mapped_column(String(64), index=True)
    original_size: Mapped[int] = mapped_column(Integer)

    pdf_name: Mapped[str] = mapped_column(String(500), default="")
    pdf_sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    # converted: 자동 변환 / user_pdf: 사용자가 올린 PDF / original: 원본이 PDF / none: 변환 실패
    pdf_source: Mapped[str] = mapped_column(String(20), default="none")

    # 누락 검사: ok / warning / not_checked
    text_check: Mapped[str] = mapped_column(String(20), default="not_checked")
    text_missing_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    convert_error: Mapped[str] = mapped_column(Text, default="")

    # 묶음 기록(manifest.json)의 지문. 타임스탬프는 이 값에 찍힙니다.
    bundle_sha256: Mapped[str] = mapped_column(String(64), default="", index=True)
    storage_dir: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    project: Mapped[Project] = relationship(back_populates="records")
    timestamps: Mapped[list["Timestamp"]] = relationship(
        back_populates="record", order_by="Timestamp.id"
    )
    writer_member: Mapped["ProjectMember | None"] = relationship()
    signatures: Mapped[list["Signature"]] = relationship(
        back_populates="record", order_by="Signature.id"
    )

    @property
    def timestamp_ok_count(self) -> int:
        return sum(1 for t in self.timestamps if t.status == "granted")

    @property
    def write_signature(self) -> "Signature | None":
        return next((s for s in self.signatures if s.kind == "write"), None)

    @property
    def review_signature(self) -> "Signature | None":
        return next((s for s in self.signatures if s.kind == "review"), None)

    @property
    def sign_status(self) -> str:
        """write_pending: 기록자 서명 대기 / review_pending: 점검 대기 / done: 완료"""
        if self.write_signature is None:
            return "write_pending"
        if self.review_signature is None:
            return "review_pending"
        return "done"


SIGN_STATUS = {
    "write_pending": "기록자 서명 대기",
    "review_pending": "점검 대기",
    "done": "서명 완료",
}
SIGN_KIND = {"write": "기록자 서명", "review": "점검 서명"}


class Signature(Base):
    """서명 한 건. 무엇에(묶음 지문), 누가, 언제 서명했는지를 sig_N.json 으로 남기고
    그 파일의 지문에 시간 증명을 받아요. 서명은 고치거나 지울 수 없어요.
    """

    __tablename__ = "signatures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # write / review
    member_id: Mapped[int | None] = mapped_column(ForeignKey("project_members.id"), nullable=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True, index=True)
    # 서명 당시의 이름·이메일·역할 (나중에 명부가 바뀌어도 그대로)
    signer_name: Mapped[str] = mapped_column(String(100))
    signer_email: Mapped[str] = mapped_column(String(200), default="")
    signer_role: Mapped[str] = mapped_column(String(20), default="")
    self_review: Mapped[bool] = mapped_column(Boolean, default=False)  # 본인 기록을 본인이 점검
    comment: Mapped[str] = mapped_column(Text, default="")
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    payload_file: Mapped[str] = mapped_column(String(100), default="")
    payload_sha256: Mapped[str] = mapped_column(String(64), default="")
    # 시간 증명 결과 목록 (JSON 글자): [{"tsa_url", "ok", "gen_time", "file", "error"}]
    timestamps_json: Mapped[str] = mapped_column(Text, default="[]")

    record: Mapped[Record] = relationship(back_populates="signatures")

    @property
    def timestamp_results(self) -> list[dict]:
        import json

        return json.loads(self.timestamps_json or "[]")

    @property
    def timestamp_ok_count(self) -> int:
        return sum(1 for t in self.timestamp_results if t.get("ok"))


class Timestamp(Base):
    __tablename__ = "timestamps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"))
    tsa_url: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20))  # granted / failed
    gen_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    token_file: Mapped[str] = mapped_column(String(300), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    paid: Mapped[bool] = mapped_column(Boolean, default=False)  # 유료 서버 증명

    record: Mapped[Record] = relationship(back_populates="timestamps")


class LoginSession(Base):
    """로그인 상태. 브라우저 쿠키에는 무작위 열쇠를 넣고, 여기에는 그 지문만 저장해요."""

    __tablename__ = "login_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"), index=True)
    otp_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")

    person: Mapped[Person] = relationship()


COMPANY_STATUS = {
    "active": "정상",
    "grace": "유예",
    "readonly": "읽기 전용",
    "terminating": "해지 예정",
}
COMPANY_STATUS_HELP = {
    "active": "모든 기능 사용",
    "grace": "모든 기능 사용 + 미납 안내 표시",
    "readonly": "열람·내려받기·내보내기만 (올리기·서명·새 프로젝트 막힘)",
    "terminating": "읽기 전용 + 해지 예정일 안내. 그 전에 자료를 내보내도록 안내",
}
INVOICE_STATUS = {"unpaid": "미납", "paid": "입금 완료", "void": "취소"}


class Invoice(Base):
    """청구서 한 장 (보통 한 달에 한 장)."""

    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    period: Mapped[str] = mapped_column(String(7))  # 2026-12
    title: Mapped[str] = mapped_column(String(200), default="")
    amount: Mapped[int] = mapped_column(Integer)  # 공급가액 (원)
    vat: Mapped[int] = mapped_column(Integer, default=0)  # 부가세 (원)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    due_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="unpaid")  # unpaid / paid / void
    paid_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    paid_amount: Mapped[int] = mapped_column(Integer, default=0)
    payer_name: Mapped[str] = mapped_column(String(100), default="")  # 입금자명
    tax_invoice_no: Mapped[str] = mapped_column(String(50), default="")  # 세금계산서 승인번호
    tax_invoice_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    memo: Mapped[str] = mapped_column(Text, default="")
    credits: Mapped[int] = mapped_column(Integer, default=0)  # 입금 확인 때 지급할 크레딧 (충전 청구서)
    credits_granted: Mapped[bool] = mapped_column(Boolean, default=False)

    company: Mapped[Company] = relationship()

    @property
    def total(self) -> int:
        return self.amount + self.vat

    @property
    def status_label(self) -> str:
        return INVOICE_STATUS.get(self.status, self.status)

    def overdue_days(self, today: date) -> int:
        if self.status != "unpaid" or today <= self.due_date:
            return 0
        return (today - self.due_date).days


class AuditLog(Base):
    """중요한 일 기록. 고치거나 지우지 않아요."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id"), nullable=True, index=True)
    person_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"), nullable=True)
    actor: Mapped[str] = mapped_column(String(200), default="")  # 누가 (이름 또는 이메일)
    action: Mapped[str] = mapped_column(String(50), index=True)  # login_ok, login_fail, super_status ...
    detail: Mapped[str] = mapped_column(Text, default="")
    ip: Mapped[str] = mapped_column(String(64), default="")


class CreditLedger(Base):
    """크레딧 사용·충전·환불 내역. 고치거나 지우지 않아요."""

    __tablename__ = "credit_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    delta: Mapped[int] = mapped_column(Integer)  # +충전 / -사용
    balance_after: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(20))  # charge / use / refund / adjust
    reason: Mapped[str] = mapped_column(String(300), default="")
    record_id: Mapped[int | None] = mapped_column(ForeignKey("records.id"), nullable=True)
    invoice_id: Mapped[int | None] = mapped_column(ForeignKey("invoices.id"), nullable=True)
    actor: Mapped[str] = mapped_column(String(200), default="")


CREDIT_KIND = {"charge": "충전", "use": "사용", "refund": "환불", "adjust": "조정"}
