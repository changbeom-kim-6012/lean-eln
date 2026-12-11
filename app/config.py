"""설정 값 모음.

환경 변수(.env)에서 값을 읽어 옵니다. 값이 없으면 아래 기본값을 씁니다.
"""
import os
from pathlib import Path

# 데이터베이스 주소. Docker에서는 PostgreSQL, 테스트·개발에서는 SQLite 파일을 씁니다.
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./data/lean_eln.db")

# 올린 파일이 저장되는 폴더
DATA_DIR = Path(os.environ.get("DATA_DIR", "./data/files")).resolve()

# 무료 RFC 3161 타임스탬프 서버 목록 (2곳 이상 권장)
TSA_URLS = [
    u.strip()
    for u in os.environ.get(
        "TSA_URLS", "https://freetsa.org/tsr,http://timestamp.digicert.com"
    ).split(",")
    if u.strip()
]

# 위 서버 중 실패한 곳이 있으면 차례로 대신 시도할 예비 서버 (무료)
TSA_BACKUP_URLS = [
    u.strip()
    for u in os.environ.get(
        "TSA_BACKUP_URLS",
        "http://timestamp.globalsign.com/tsa/r6advanced1,http://timestamp.sectigo.com",
    ).split(",")
    if u.strip()
]

# 목표: 서로 다른 서버 몇 곳에서 시간 증명을 받을지
TSA_TARGET = int(os.environ.get("TSA_TARGET", "2"))

# ----- 7단계: 유료 시간 증명 (크레딧 1건 사용) -----
# 국내 인증기관 등 유료 타임스탬프 서버 주소 (계약 후 입력). 비어 있으면 화면에서 유료 선택이 꺼져요.
PAID_TSA_URLS = [u.strip() for u in os.environ.get("PAID_TSA_URLS", "").split(",") if u.strip()]
PAID_TSA_USER = os.environ.get("PAID_TSA_USER", "")
PAID_TSA_PASSWORD = os.environ.get("PAID_TSA_PASSWORD", "")
# 크레딧 1건 기본 단가 (원, 부가세 별도). 회사마다 수퍼관리자가 바꿀 수 있어요.
CREDIT_PRICE = int(os.environ.get("CREDIT_PRICE", "500"))

# 타임스탬프 서버 응답을 기다리는 최대 시간(초)
TSA_TIMEOUT = float(os.environ.get("TSA_TIMEOUT", "15"))

# 누락 검사: 원본 글자 중 PDF에서 찾을 수 없는 비율이 이 값을 넘으면 경고
TEXT_MISSING_WARN_RATIO = float(os.environ.get("TEXT_MISSING_WARN_RATIO", "0.03"))

# LibreOffice 실행 파일과 변환 제한 시간(초)
SOFFICE_BIN = os.environ.get("SOFFICE_BIN", "soffice")
CONVERT_TIMEOUT = int(os.environ.get("CONVERT_TIMEOUT", "180"))

# 한 번에 올릴 수 있는 파일 최대 크기 (기본 200MB)
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(200 * 1024 * 1024)))

# 바깥에서 접속하는 주소 (회사 추가 명령이 초대 링크를 만들 때 써요). 예: https://app.example.co.kr
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8080").rstrip("/")
