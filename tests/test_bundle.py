"""실제 LibreOffice로 변환하는 시험 (서버에 LibreOffice가 없으면 건너뜀)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.services import bundle, convert
from app.services.hashing import sha256_file

needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice 없음")

TEXT = "연구노트 시험 문서\n3차 배합 실험 결과 비타민 미네랄 함량 측정\nExperiment result 2026\n"


def make_docx(tmp_path: Path) -> Path:
    txt = tmp_path / "note.txt"
    txt.write_text(TEXT, encoding="utf-8")
    subprocess.run(["soffice", "--headless", "--convert-to", "docx", "--outdir", str(tmp_path), str(txt)],
                   check=True, capture_output=True, timeout=120)
    return tmp_path / "note.docx"


@needs_soffice
def test_bundle_from_docx(tmp_path, fake_timestamps):
    docx = make_docx(tmp_path)
    res = bundle.create_bundle(original_path=docx, original_name="실험노트.docx", user_pdf_path=None,
                               meta={"project": {"id": 1, "name": "시험"}}, get_timestamps=fake_timestamps)
    folder = res.storage_dir
    # 원본은 그대로 보관
    assert res.original_sha256 == sha256_file(docx)
    # PDF가 만들어지고 원본이 첨부됨
    assert res.pdf_source == "converted"
    reader = PdfReader(str(folder / "bundle.pdf"))
    assert "실험노트.docx" in reader.attachments
    assert reader.attachments["실험노트.docx"][0] == docx.read_bytes()
    # 누락 검사 정상
    assert res.text_check == "ok"
    # 묶음 기록의 지문 = manifest.json 파일의 지문
    assert res.bundle_sha256 == sha256_file(folder / "manifest.json")
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert {f["role"] for f in manifest["files"]} == {"original", "pdf"}
    # 타임스탬프 2곳
    assert len(res.timestamps) == 2 and (folder / "tsa_1.tsr").exists() and (folder / "tsa_2.tsr").exists()


@needs_soffice
def test_user_pdf_is_preferred(tmp_path, fake_timestamps):
    docx = make_docx(tmp_path)
    user_pdf = convert.convert_to_pdf(docx, tmp_path)
    res = bundle.create_bundle(original_path=docx, original_name="a.docx", user_pdf_path=user_pdf,
                               meta={}, get_timestamps=fake_timestamps)
    assert res.pdf_source == "user_pdf"
    assert "a.docx" in PdfReader(str(res.storage_dir / "bundle.pdf")).attachments


def test_unknown_file_type_keeps_original(tmp_path, fake_timestamps):
    f = tmp_path / "data.xyz"
    f.write_bytes(b"\x00\x01raw")
    res = bundle.create_bundle(original_path=f, original_name="data.xyz", user_pdf_path=None,
                               meta={}, get_timestamps=fake_timestamps)
    assert res.pdf_source == "none" and res.convert_error
    assert (res.storage_dir / "original.xyz").read_bytes() == b"\x00\x01raw"
    assert res.bundle_sha256


@needs_soffice
def test_missing_text_is_warned(tmp_path, fake_timestamps, monkeypatch):
    """PDF에서 글자가 빠진 상황을 흉내 내면 경고가 떠야 해요."""
    docx = make_docx(tmp_path)
    monkeypatch.setattr(convert, "extract_text_from_pdf", lambda p: "연구노트 시험 문서")
    res = bundle.create_bundle(original_path=docx, original_name="b.docx", user_pdf_path=None,
                               meta={}, get_timestamps=fake_timestamps)
    assert res.text_check == "warning" and res.text_missing_ratio > 0.5
