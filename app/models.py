"""데이터베이스 표(테이블) 정의.

- Company: 고객 회사
- Project: 연구 과제
- Record: 한 번 올린 기록 = 원본 파일 + PDF 묶음
- Timestamp: 기록 묶음에 찍힌 시간 증명 (타임스탬프 서버 1곳당 1개)
"""
from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    projects: Mapped[list["Project"]] = relationship(back_populates="company")


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))
    name: Mapped[str] = mapped_column(String(300))
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 2단계에서 참여자·역할 표로 바뀔 예정. 지금은 이름만 적어 둡니다.
    leader_name: Mapped[str] = mapped_column(String(100), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    company: Mapped[Company] = relationship(back_populates="projects")
    records: Mapped[list["Record"]] = relationship(back_populates="project")


class Record(Base):
    __tablename__ = "records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    # 2단계에서 로그인 사용자와 연결 예정. 지금은 이름만 저장합니다.
    writer_name: Mapped[str] = mapped_column(String(100), default="")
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

    @property
    def timestamp_ok_count(self) -> int:
        return sum(1 for t in self.timestamps if t.status == "granted")


class Timestamp(Base):
    __tablename__ = "timestamps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"))
    tsa_url: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20))  # granted / failed
    gen_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    token_file: Mapped[str] = mapped_column(String(300), default="")
    error: Mapped[str] = mapped_column(Text, default="")

    record: Mapped[Record] = relationship(back_populates="timestamps")
