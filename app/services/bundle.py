"""기록 묶음 만들기 (이 프로그램의 핵심).

순서:
1. 원본 파일 저장 + 지문 계산
2. PDF 만들기 (사용자가 올린 PDF가 있으면 그것을 우선 사용, 없으면 오픈소스로 자동 변환)
3. PDF 안에 원본 파일 첨부
4. 누락 검사 (원본 글자 vs PDF 글자)
5. 묶음 기록(manifest.json) 작성 → 묶음 지문 계산
6. 묶음 지문에 무료 타임스탬프 2곳 이상 받기

저장 폴더 모양:
  data/files/2026/<묶음ID>/
    original<확장자>   ← 원본 그대로
    bundle.pdf         ← 보기용 PDF (원본 첨부됨)
    manifest.json      ← 묶음 기록
    tsa_1.tsr, tsa_2.tsr ← 시간 증명서
"""
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from . import convert, textcheck, timestamp
from .hashing import canonical_json, sha256_bytes, sha256_file


@dataclass
class BundleResult:
    storage_dir: Path
    original_sha256: str
    original_size: int
    pdf_name: str = ""
    pdf_sha256: str = ""
    pdf_source: str = "none"
    text_check: str = "not_checked"
    text_missing_ratio: float | None = None
    convert_error: str = ""
    manifest: dict = field(default_factory=dict)
    bundle_sha256: str = ""
    timestamps: list = field(default_factory=list)


def create_bundle(
    *,
    original_path: Path,
    original_name: str,
    user_pdf_path: Path | None,
    meta: dict,
    get_timestamps=timestamp.request_all,
    extra_timestamps=None,
) -> BundleResult:
    ext = Path(original_name).suffix.lower()
    now = datetime.now(timezone.utc)
    bundle_id = uuid.uuid4().hex
    folder = config.DATA_DIR / str(now.year) / bundle_id
    folder.mkdir(parents=True, exist_ok=False)

    # 1. 원본 저장
    stored_original = folder / f"original{ext}"
    shutil.copyfile(original_path, stored_original)
    res = BundleResult(
        storage_dir=folder,
        original_sha256=sha256_file(stored_original),
        original_size=stored_original.stat().st_size,
    )

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        base_pdf: Path | None = None

        # 2. PDF 준비
        if user_pdf_path is not None:
            base_pdf = user_pdf_path
            res.pdf_source = "user_pdf"
        elif ext == ".pdf":
            res.pdf_source = "original"
        elif ext in convert.CONVERTIBLE:
            try:
                src = work / f"source{ext}"
                shutil.copyfile(stored_original, src)
                base_pdf = convert.convert_to_pdf(src, work)
                res.pdf_source = "converted"
            except convert.ConvertError as e:
                res.convert_error = str(e)
        else:
            res.convert_error = "이 파일 종류는 PDF로 바꿀 수 없어요. 원본만 보관했어요."

        # 3. PDF에 원본 첨부
        if base_pdf is not None:
            out_pdf = folder / "bundle.pdf"
            try:
                convert.attach_original(base_pdf, stored_original, original_name, out_pdf)
            except Exception as e:  # 첨부가 안 되는 특이한 PDF라면 PDF만 그대로 보관
                shutil.copyfile(base_pdf, out_pdf)
                res.convert_error = f"PDF에 원본을 첨부하지 못했어요: {e}"[:500]
            res.pdf_name = f"{Path(original_name).stem}.pdf"
            res.pdf_sha256 = sha256_file(out_pdf)
        elif res.pdf_source == "original":
            res.pdf_name = original_name
            res.pdf_sha256 = res.original_sha256

        # 4. 누락 검사
        if base_pdf is not None and ext in convert.TEXT_CHECKABLE:
            try:
                src = work / f"textsource{ext}"
                shutil.copyfile(stored_original, src)
                original_text = convert.extract_text_from_document(src, work)
                pdf_text = convert.extract_text_from_pdf(base_pdf)
                ratio, total, _ = textcheck.missing_ratio(original_text, pdf_text)
                if total > 0:
                    res.text_missing_ratio = round(ratio, 4)
                    res.text_check = (
                        "warning" if ratio > config.TEXT_MISSING_WARN_RATIO else "ok"
                    )
            except Exception:
                res.text_check = "not_checked"

    # 5. 묶음 기록
    files = [
        {
            "role": "original",
            "name": original_name,
            "stored_as": stored_original.name,
            "sha256": res.original_sha256,
            "size": res.original_size,
        }
    ]
    if res.pdf_sha256 and res.pdf_source != "original":
        files.append(
            {
                "role": "pdf",
                "source": res.pdf_source,
                "stored_as": "bundle.pdf",
                "sha256": res.pdf_sha256,
                "original_attached": not res.convert_error,
            }
        )
    res.manifest = {
        "format": "lean-eln-bundle/1",
        "bundle_id": bundle_id,
        "created_at": now.isoformat(),
        "files": files,
        "text_check": {"status": res.text_check, "missing_ratio": res.text_missing_ratio},
        **meta,
    }
    manifest_bytes = canonical_json(res.manifest)
    (folder / "manifest.json").write_bytes(manifest_bytes)
    res.bundle_sha256 = sha256_bytes(manifest_bytes)

    # 6. 타임스탬프
    results = list(get_timestamps(res.bundle_sha256))
    if extra_timestamps is not None:   # 유료 건: 유료 서버 증명을 더 받아요
        results += list(extra_timestamps(res.bundle_sha256))
    for i, t in enumerate(results, start=1):
        if t.ok:
            (folder / f"tsa_{i}.tsr").write_bytes(t.token)
    res.timestamps = results
    return res
