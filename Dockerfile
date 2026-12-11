# Lean ELN 서버 이미지
# 파이썬 + LibreOffice(문서→PDF 변환) + H2Orestart(한글 파일 지원) + 한글 글꼴
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        libreoffice-writer libreoffice-calc libreoffice-impress libreoffice-draw \
        libreoffice-java-common default-jre-headless \
        poppler-utils fonts-nanum fonts-noto-cjk curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# 한글(HWP/HWPX) 파일을 LibreOffice에서 열게 해 주는 확장 (GPL, 무료)
ARG H2O_URL=https://github.com/ebandal/H2Orestart/releases/latest/download/H2Orestart.oxt
RUN curl -fsSL -o /tmp/H2Orestart.oxt "$H2O_URL" \
    && unopkg add --shared /tmp/H2Orestart.oxt \
    && rm /tmp/H2Orestart.oxt

WORKDIR /srv/app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

# 보안을 위해 관리자(root)가 아닌 일반 사용자로 실행
RUN useradd --create-home eln && mkdir -p /data/files && chown -R eln /data
USER eln

ENV DATA_DIR=/data/files
EXPOSE 8000
# --proxy-headers: 앞단 Caddy(HTTPS)가 알려 주는 "https로 들어왔다"는 정보를 믿어요.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--proxy-headers", "--forwarded-allow-ips", "*"]
