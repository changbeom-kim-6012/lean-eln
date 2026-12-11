"""서명 파일 만들기.

서명 한 건 = "어떤 기록 묶음(지문)에, 누가, 어떤 역할로, 언제 서명했는지"를 적은 작은 JSON 파일.
이 파일의 지문에 시간 증명(타임스탬프)을 받아서, 서명 시각도 나중에 증명할 수 있게 합니다.
"""
import json
from datetime import datetime
from pathlib import Path

from .hashing import canonical_json, sha256_bytes
from .timestamp import request_all


def create_signature_files(
    folder: Path,
    sig_no: int,
    payload: dict,
    get_timestamps=request_all,
) -> tuple[str, str, str]:
    """sig_N.json 과 sig_N_tsa_M.tsr 을 저장하고 (파일 이름, 지문, 시간 증명 결과 JSON)을 돌려줍니다."""
    data = canonical_json({"format": "lean-eln-signature/1", **payload})
    name = f"sig_{sig_no}.json"
    (folder / name).write_bytes(data)
    digest = sha256_bytes(data)
    results = []
    for i, t in enumerate(get_timestamps(digest), start=1):
        file = ""
        if t.ok:
            file = f"sig_{sig_no}_tsa_{i}.tsr"
            (folder / file).write_bytes(t.token)
        results.append({
            "tsa_url": t.tsa_url,
            "ok": t.ok,
            "gen_time": t.gen_time.isoformat() if isinstance(t.gen_time, datetime) else None,
            "file": file,
            "error": t.error,
        })
    return name, digest, json.dumps(results, ensure_ascii=False)
