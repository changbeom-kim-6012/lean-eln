# Lean ELN (가벼운 전자연구노트)

워드·엑셀·한글·PPT 파일을 올리면 **원본 + 보기용 PDF를 한 묶음으로 보관**하고,
묶음에 **시간 증명(RFC 3161 타임스탬프)**을 받아 두는 전자연구노트입니다.

## 지금 단계: 1~7단계 모두 완료 (시험판)

| 단계 | 내용 | 상태 |
| --- | --- | --- |
| 1 | 업로드, 원본·PDF 묶음, 지문(해시), 무료 타임스탬프 2곳, 누락 검사, 보관함, 파일 검증 | **완료** |
| 2 | 프로젝트 참여자·역할 (연구책임자·참여연구원·열람자), 기본 정보 수정, 회사 구성원 명부(설정) | **완료** |
| 3 | 기록자·점검자 서명(서명에도 시간 증명), 서명함, 기록 목록 엑셀 받기 | **완료** |
| 4 | 프로젝트 통째로 내보내기(ZIP), 시간 증명서 기관 서명 검증 | **완료** |
| 5 | 로그인·OTP, 초대 링크, 권한(관리자/구성원), 외부 접속용 HTTPS, 고객 회사 추가 명령 | **완료** |
| 6 | 수퍼관리자: 회사 추가·상태(정상/유예/읽기 전용/해지 예정), 청구·입금·세금계산서 기록, 보안, 시스템 상태 | **완료** |
| 7 | 크레딧: 유료 건 1건 차감(유료 서버 실패 시 차감 없음), 충전 청구서·입금 시 지급, 조정, 내역 | **완료** |

> **주의:** 인터넷에 열 때는 반드시 아래 "외부 접속 (HTTPS)" 방법으로 여세요. 8080 번호를 인터넷에 그대로 열면 안 됩니다.

## 로그인과 권한

- **처음 접속**하면 "처음 설정" 화면이 나옵니다. 회사 이름과 기업 관리자(이메일·비밀번호)를 만듭니다.
- **구성원 초대**: 설정 · 구성원에서 사람을 등록(이메일 필수) → "초대 링크" → 링크를 메신저로 전달 → 받은 사람이 비밀번호를 정하고 로그인.
- **비밀번호를 잊으면**: 관리자가 "비밀번호 재설정 링크"를 만들어 전달합니다. 휴대폰을 잃어버리면 "OTP 초기화".
- **OTP**: 각자 "내 정보"에서 휴대폰 인증 앱으로 켭니다. 관리자는 회사 전체 OTP 필수를 켤 수 있습니다(외부 사용 시 권장).
- **잠금**: 비밀번호를 5번 틀리면 10분 동안 잠깁니다.
- **권한**: 기업 관리자는 회사 전체를 봅니다. 구성원은 자기가 참여한 프로젝트만 보고, 기록은 본인 이름으로만 올리며, 서명은 본인 것만(비밀번호 확인) 합니다. 프로젝트 참여자 관리는 관리자와 그 프로젝트의 연구책임자가 합니다.

## 수퍼관리자 (서비스 운영자)

- 처음 설정한 관리자(운영사)가 자동으로 수퍼관리자가 됩니다. 왼쪽 메뉴의 **수퍼관리자**로 들어가며, 안전을 위해 **OTP를 켜야** 들어갈 수 있습니다.
- 회사 추가(관리자 초대 링크), 월 기본료, 청구서(월 일괄), 입금 확인, 세금계산서 승인번호 기록을 합니다.
- 미납 단계: 정상 → 유예 → 읽기 전용 → 해지 예정. 화면이 기한 경과일에 따라 권장 단계를 보여 주고, 실제 변경은 직접 합니다. **어느 단계에서도 열람·내려받기·내보내기는 막지 않습니다.**
- 보안(로그인 실패·잠긴 계정·OTP 안 쓰는 관리자)과 시스템 상태(DB, 디스크, 타임스탬프 서버 성공률, 변환기)를 볼 수 있습니다.

## 크레딧 (유료 시간 증명)

- 유료 타임스탬프 업체와 계약한 뒤 `.env` 에 `PAID_TSA_URLS`(필요하면 `PAID_TSA_USER`, `PAID_TSA_PASSWORD`)를 넣으면 기록 올리기 화면의 "유료"가 켜집니다. 설정 전에는 꺼져 있습니다.
- 유료로 올리면 무료 2곳 + 유료 서버 증명을 받고, **유료 증명을 받았을 때만** 크레딧 1건이 차감됩니다.
- 수퍼관리자 → 회사 화면에서 충전합니다: 충전 청구서(입금 확인 때 자동 지급) / 바로 지급 / 조정(+/-, 사유 필수). 모든 증감은 내역으로 남습니다.

## 고객 회사 추가 (명령으로 할 때)

```bash
docker compose exec app python -m app.manage create-company "고객사 이름" "관리자 이름" admin@customer.com
# 화면에 나온 초대 링크를 고객사 관리자에게 전달
docker compose exec app python -m app.manage list-companies
docker compose exec app python -m app.manage invite admin@customer.com   # 링크 다시 만들기
```

회사끼리 자료는 서로 보이지 않습니다.

## 기록 하나가 저장되는 방식

```
data/files/2026/<묶음ID>/
  original.hwp     ← 올린 원본 그대로
  bundle.pdf       ← 보기용 PDF (안에 원본 파일이 첨부되어 있음)
  manifest.json    ← 원본·PDF 지문, 올린 시각, 프로젝트 정보 (묶음 기록)
  tsa_1.tsr        ← 묶음 기록 지문에 찍힌 시간 증명서 (타임스탬프 서버 1)
  tsa_2.tsr        ← 시간 증명서 (타임스탬프 서버 2)
```

- 한글 파일을 자동 변환하면 모양이 틀어지거나 글상자 내용이 잘릴 수 있어요. 그래서 **원본을 항상 함께 보관**하고,
  **누락 검사**(원본 글자 vs PDF 글자 비교)로 3% 넘게 빠지면 경고합니다.
- 한글에서 직접 "PDF로 저장"한 파일을 함께 올리면 그 PDF를 보기용으로 우선 씁니다.
- 타임스탬프 서버에는 **지문(해시)만** 보내고, 파일 내용은 밖으로 나가지 않습니다.

## 회사 서버에 설치하기 (서버 담당자용)

### 1) Docker 설치 (처음 한 번, 약 10~20분)

별도 장비는 필요 없고, 관리자 권한(sudo)과 인터넷 연결만 있으면 됩니다. Ubuntu 기준:

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER   # 로그아웃 후 다시 로그인
docker --version && docker compose version
```

다른 리눅스는 https://docs.docker.com/engine/install/ 를 참고하세요.

### 2) 프로그램 받기와 설정

```bash
git clone https://github.com/<계정>/lean-eln.git
cd lean-eln
cp .env.example .env
nano .env        # POSTGRES_PASSWORD 를 꼭 바꾸세요
```

### 3) 실행

```bash
docker compose up -d --build     # 처음에는 LibreOffice 설치 때문에 5~10분 걸려요
docker compose ps                # app, db 가 running 이면 성공
```

브라우저에서 `http://서버주소:8080` 으로 접속합니다. (접속 번호는 `.env` 의 `APP_PORT` 로 바꿀 수 있습니다)

### 4) 업데이트

```bash
git pull
docker compose up -d --build
```

### 5) 백업 (매우 중요)

연구노트는 과제 종료 후 30년 보관이 원칙입니다. **회사 밖 저장소로 매일 백업**하세요.

```bash
# 데이터베이스
docker compose exec -T db pg_dump -U eln eln > backup_db_$(date +%F).sql
# 올린 파일
docker run --rm -v lean-eln_eln_files:/data -v $(pwd):/backup alpine \
  tar czf /backup/backup_files_$(date +%F).tar.gz -C /data .
```

### 6) 외부 접속 (HTTPS)

1. 도메인을 사서 `app.도메인` 의 DNS(A 레코드)를 회사 서버의 공인 IP로 지정합니다.
2. 회사 방화벽(공유기)에서 서버의 **80, 443 번만** 엽니다. (8080은 열지 않습니다)
3. `.env` 에 아래 두 줄을 넣습니다.
   ```
   DOMAIN=app.도메인
   PUBLIC_URL=https://app.도메인
   ```
4. 실행: `docker compose --profile https up -d --build`
   Caddy가 Let's Encrypt 무료 인증서를 자동으로 받아 `https://app.도메인` 으로 열어 줍니다.
5. 관리자 화면에서 "모든 구성원 OTP 필수"를 켭니다(관리자 본인 OTP를 먼저 켜야 합니다).

### 7) 타임스탬프 서버 확인

기본값은 `freetsa.org` 와 `timestamp.digicert.com` 두 곳입니다. 서버에서 이 두 주소로 나가는 인터넷이 막혀 있으면
기록 화면에 "시간 증명 실패"가 표시됩니다. 첫 기록을 올린 뒤 기록 화면에서 두 곳 모두 "확인"인지 꼭 보세요.

## 개발자용

시험: `pip install -r requirements-dev.txt && pytest` (PostgreSQL로 시험하려면 `TEST_DATABASE_URL=postgresql+psycopg2://...`)


```bash
pip install -r requirements-dev.txt
python -m pytest -q                       # 시험 (LibreOffice가 있으면 변환 시험도 함께)
uvicorn app.main:app --reload             # 개발용 실행 (SQLite 사용)
```

| 폴더 | 내용 |
| --- | --- |
| `app/main.py` | 화면 주소(라우트) |
| `app/models.py` | 데이터베이스 표 |
| `app/services/bundle.py` | 묶음 만들기 (핵심 흐름) |
| `app/services/convert.py` | PDF 변환, 원본 첨부, 글자 추출 |
| `app/services/textcheck.py` | 누락 검사 |
| `app/services/timestamp.py` | RFC 3161 타임스탬프 |
| `app/templates/` | 화면 |
| `tests/` | 시험 |

### 사용한 오픈소스

LibreOffice (MPL 2.0), H2Orestart (GPL, 서버에서 실행만 하고 배포하지 않음), FastAPI (MIT), SQLAlchemy (MIT),
pypdf (BSD), asn1crypto (MIT), PostgreSQL (PostgreSQL License), 나눔 글꼴 (OFL), Noto CJK (OFL).
AGPL 라이선스 부품은 쓰지 않았습니다.
