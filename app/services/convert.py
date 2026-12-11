"""문서를 PDF로 바꾸고, PDF 안에 원본 파일을 첨부합니다.

- 변환은 오픈소스 LibreOffice(+ 한글용 H2Orestart 확장)를 씁니다.
- 변환본은 원본과 모양이 다를 수 있으므로, 원본 파일을 PDF 안에 항상 같이 넣어 둡니다.
"""
import shutil
import subprocess
import tempfile
import uuid
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from pypdf import PdfReader, PdfWriter

from .. import config

# PDF로 바꿀 수 있는 파일 종류
CONVERTIBLE = {
    ".hwp", ".hwpx", ".doc", ".docx", ".odt", ".rtf", ".txt",
    ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff",
}

# 누락 검사(글자 비교)를 할 수 있는 문서 종류 (글 위주 문서)
TEXT_CHECKABLE = {".hwp", ".hwpx", ".doc", ".docx", ".odt", ".rtf", ".txt"}


class ConvertError(Exception):
    pass


def _run_soffice(src: Path, out_dir: Path, target: str) -> Path:
    """LibreOffice로 src를 target 형식으로 바꿉니다. 결과 파일 경로를 돌려줍니다."""
    # 동시에 여러 변환이 돌아도 서로 부딪히지 않게 실행마다 따로 설정 폴더를 씁니다.
    profile = Path(tempfile.gettempdir()) / f"lo_profile_{uuid.uuid4().hex}"
    cmd = [
        config.SOFFICE_BIN,
        f"-env:UserInstallation=file://{profile}",
        "--headless",
        "--convert-to",
        target,
        "--outdir",
        str(out_dir),
        str(src),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=config.CONVERT_TIMEOUT
        )
    except subprocess.TimeoutExpired as e:
        raise ConvertError("변환 시간이 너무 오래 걸려 중단했어요.") from e
    except FileNotFoundError as e:
        raise ConvertError("서버에 LibreOffice가 설치되어 있지 않아요.") from e
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    ext = target.split(":")[0]
    out = out_dir / f"{src.stem}.{ext}"
    if proc.returncode != 0 or not out.exists():
        raise ConvertError(f"변환에 실패했어요. {proc.stderr.strip()[-300:]}")
    return out


def convert_to_pdf(src: Path, out_dir: Path) -> Path:
    return _run_soffice(src, out_dir, "pdf")


_O = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_T = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"


def _odt_body_text(odt: Path) -> str:
    """ODT 문서 본문의 모든 글자를 한 번씩만 모읍니다 (글상자·표 안의 글자 포함)."""
    with zipfile.ZipFile(odt) as z:
        root = ElementTree.fromstring(z.read("content.xml"))
    body = root.find(f"{{{_O}}}body")
    out: list[str] = []

    def walk(el):
        if el.text:
            out.append(el.text)
        for child in el:
            walk(child)
            if child.tail:
                out.append(child.tail)
        if el.tag in (f"{{{_T}}}p", f"{{{_T}}}h"):
            out.append("\n")
        elif el.tag in (f"{{{_T}}}s", f"{{{_T}}}tab", f"{{{_T}}}line-break"):
            out.append(" ")

    if body is not None:
        walk(body)
    return "".join(out)


def extract_text_from_document(src: Path, work_dir: Path) -> str:
    """원본 문서의 전체 글자를 뽑습니다 (쪽 나눔과 상관없이 모든 글자).

    일반 텍스트 내보내기는 글상자 안의 글자를 빠뜨려서, ODT로 바꾼 뒤 본문 전체를 읽어요.
    (실제 한글 보고서 시험: 이 방식으로 변환본 10.3% 누락, 한글에서 저장한 PDF 0.8%로 구분됨)
    """
    if src.suffix.lower() == ".txt":
        return src.read_text(encoding="utf-8", errors="ignore")
    odt = _run_soffice(src, work_dir, "odt")
    return _odt_body_text(odt)


def extract_text_from_pdf(pdf: Path) -> str:
    """PDF에 실제로 찍힌 글자를 뽑습니다. poppler의 pdftotext를 먼저 쓰고, 없으면 pypdf를 씁니다."""
    if shutil.which("pdftotext"):
        proc = subprocess.run(
            ["pdftotext", "-q", str(pdf), "-"], capture_output=True, timeout=120
        )
        if proc.returncode == 0:
            return proc.stdout.decode("utf-8", errors="ignore")
    reader = PdfReader(str(pdf))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def attach_original(pdf_in: Path, original: Path, original_name: str, pdf_out: Path) -> None:
    """PDF 안에 원본 파일을 첨부 파일로 넣습니다. PDF만 받아도 원본이 항상 따라가요."""
    writer = PdfWriter(clone_from=str(pdf_in))
    writer.add_attachment(original_name, original.read_bytes())
    with open(pdf_out, "wb") as f:
        writer.write(f)
