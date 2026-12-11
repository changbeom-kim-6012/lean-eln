"""프로젝트 통째로 내보내기 (ZIP 한 개).

과제가 끝났을 때 전담기관 제출이나 회사 자체 보관용이에요.
우리 프로그램이 없어도 열어 보고, 진짜인지 확인할 수 있게 만듭니다.
"""
import json
import re
import zipfile
from pathlib import Path

from . import excel

README = """Lean ELN 프로젝트 내보내기
==========================

회사      : {company}
과제명    : {project}
기간      : {period}
내보낸 시각: {exported_at} (한국 시간)
기록 수   : {count}건

[폴더 구성]
  기록목록.xlsx          모든 기록의 목록 (기록자, 서명, 시간 증명, 지문)
  project.json           과제 정보, 참여자와 역할, 기록 요약 (기계가 읽는 형식)
  records/번호_파일명/
    original.*           올린 원본 그대로
    bundle.pdf           보기용 PDF (PDF 안에 원본 파일이 첨부되어 있어요)
    manifest.json        묶음 기록: 원본·PDF의 지문(SHA-256), 올린 시각, 기록자
    tsa_N.tsr            manifest.json 의 지문에 찍힌 시간 증명서 (RFC 3161)
    sig_N.json           서명 기록: 누가, 어떤 역할로, 언제 서명했는지
    sig_N_tsa_M.tsr      서명 기록의 지문에 찍힌 시간 증명서

[진짜인지 확인하는 방법]
  1) 파일이 바뀌지 않았는지
     원본과 PDF의 SHA-256 지문을 구해서 manifest.json 의 sha256 값과 비교해요.
       Windows : certutil -hashfile original.hwp SHA256
       Mac/리눅스: shasum -a 256 original.hwp
  2) 그 시각에 존재했는지
     manifest.json 의 지문을 구한 뒤, 시간 증명서 안의 지문(Message data)과 같은지 봐요.
       openssl ts -reply -in tsa_1.tsr -token_in -text
     기관 서명까지 확인하려면 (기관 인증서 묶음 파일이 있을 때):
       openssl ts -verify -in tsa_1.tsr -token_in -digest <manifest 지문> -CAfile 기관루트.pem
  3) 누가 서명했는지
     sig_N.json 안의 record.bundle_sha256 이 manifest.json 의 지문과 같고,
     sig_N_tsa_M.tsr 의 지문이 sig_N.json 의 지문과 같으면 그 시각에 그 서명이 있었다는 뜻이에요.

Lean ELN 의 "파일 검증" 화면에 원본, PDF, manifest.json 을 올려도 확인할 수 있어요.
"""


def safe_name(name: str, limit: int = 60) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return (name or "file")[:limit]


def build_project_zip(target: Path, project, records, members, company_name: str, fmt_time, exported_at: str,
                      roles: dict) -> None:
    period = f"{project.start_date or ''} ~ {project.end_date or ''}"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", README.format(
            company=company_name, project=project.name, period=period, exported_at=exported_at,
            count=len(records)))
        z.writestr("기록목록.xlsx", excel.records_workbook(records, company_name, fmt_time))
        summary = {
            "format": "lean-eln-project-export/1",
            "company": company_name,
            "project": {"id": project.id, "name": project.name,
                        "start_date": str(project.start_date or ""), "end_date": str(project.end_date or "")},
            "exported_at": exported_at,
            "members": [
                {"name": m.name, "email": m.email, "role": roles.get(m.role, m.role), "active": m.active,
                 "joined": fmt_time(m.created_at), "left": fmt_time(m.left_at) if m.left_at else ""}
                for m in members
            ],
            "records": [],
        }
        for i, r in enumerate(records, start=1):
            folder = f"records/{i:04d}_{safe_name(Path(r.original_name).stem)}"
            src = Path(r.storage_dir)
            files = []
            if src.exists():
                for f in sorted(src.iterdir()):
                    if f.is_file():
                        z.write(f, f"{folder}/{f.name}")
                        files.append(f.name)
            summary["records"].append({
                "no": i, "folder": folder, "original_name": r.original_name, "writer": r.writer_name,
                "created_at": fmt_time(r.created_at), "memo": r.memo,
                "original_sha256": r.original_sha256, "pdf_sha256": r.pdf_sha256,
                "bundle_sha256": r.bundle_sha256, "files": files,
                "signatures": [
                    {"kind": s.kind, "name": s.signer_name, "signed_at": fmt_time(s.signed_at),
                     "file": s.payload_file, "sha256": s.payload_sha256, "self_review": s.self_review}
                    for s in r.signatures
                ],
            })
        z.writestr("project.json", json.dumps(summary, ensure_ascii=False, indent=2))
