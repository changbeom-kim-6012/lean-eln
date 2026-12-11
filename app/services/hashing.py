"""파일 지문(SHA-256 해시) 계산.

파일 내용이 한 글자라도 바뀌면 지문이 완전히 달라집니다.
그래서 "그때 그 파일이 맞는지" 확인하는 데 씁니다.
"""
import hashlib
import json
from pathlib import Path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj) -> bytes:
    """항상 같은 순서·같은 모양으로 JSON을 만듭니다. 같은 내용이면 지문도 항상 같아요."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
