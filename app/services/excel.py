"""기록 목록을 엑셀(.xlsx) 파일로 만들기 (오픈소스 openpyxl 사용)."""
import io

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ..models import SIGN_STATUS

PDF_SOURCE = {"converted": "자동 변환", "user_pdf": "직접 올린 PDF", "original": "원본이 PDF", "none": "없음"}
TEXT_CHECK = {"ok": "정상", "warning": "경고", "not_checked": "해당 없음"}

# (제목, 칸 너비)
COLUMNS = [
    ("번호", 7), ("올린 시각", 20), ("프로젝트", 28), ("파일명", 36), ("크기(KB)", 10),
    ("기록자", 12), ("메모", 30), ("구분", 7), ("보기용 PDF", 14), ("누락 검사", 10),
    ("누락 비율(%)", 11), ("시간 증명", 10), ("시간 증명 시각", 20),
    ("서명 상태", 16), ("기록자 서명", 12), ("기록자 서명 시각", 20),
    ("점검자", 12), ("점검 서명 시각", 20), ("점검 의견", 30),
    ("원본 지문(SHA-256)", 66), ("PDF 지문(SHA-256)", 66), ("묶음 지문(SHA-256)", 66),
]


def records_workbook(records, company_name: str, fmt_time) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "기록 목록"
    ws.append([title for title, _ in COLUMNS])
    head_fill = PatternFill("solid", fgColor="17607A")
    for i, (_, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = width

    for r in records:
        granted = [t for t in r.timestamps if t.status == "granted"]
        ws_sig, rv_sig = r.write_signature, r.review_signature
        ws.append([
            r.id,
            fmt_time(r.created_at),
            r.project.name,
            r.original_name,
            round(r.original_size / 1024, 1),
            r.writer_name,
            r.memo,
            "유료" if r.plan == "paid" else "무료",
            PDF_SOURCE.get(r.pdf_source, r.pdf_source),
            TEXT_CHECK.get(r.text_check, r.text_check),
            round(r.text_missing_ratio * 100, 1) if r.text_missing_ratio is not None else "",
            f"{len(granted)}곳",
            fmt_time(granted[0].gen_time) if granted else "",
            SIGN_STATUS[r.sign_status],
            ws_sig.signer_name if ws_sig else "",
            fmt_time(ws_sig.signed_at) if ws_sig else "",
            (rv_sig.signer_name + (" (본인 점검)" if rv_sig.self_review else "")) if rv_sig else "",
            fmt_time(rv_sig.signed_at) if rv_sig else "",
            rv_sig.comment if rv_sig else "",
            r.original_sha256,
            r.pdf_sha256,
            r.bundle_sha256,
        ])
    # 파일명·메모가 "=" 로 시작해도 수식으로 실행되지 않고 글자로만 보이게 합니다.
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, str) and cell.value[:1] in ("=", "+", "-", "@"):
                cell.data_type = "s"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    info = wb.create_sheet("안내")
    info.append(["회사", company_name])
    info.append(["기록 수", len(records)])
    info.append(["시각", "모두 한국 시간"])
    info.append(["지문", "파일 검증 메뉴에 원본·PDF를 올리면 이 지문과 같은지 확인할 수 있어요."])
    info.column_dimensions["A"].width = 12
    info.column_dimensions["B"].width = 70

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
