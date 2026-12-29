FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# INSTALL_ML=1 时装 requirements-ml.txt（sentence-transformers + torch，用于真精排）
ARG INSTALL_ML=0

WORKDIR /app

# 系统依赖（pdf 解析、psycopg2 等）
# tesseract-ocr + chi-sim：图片 / 扫描件 PDF 的 OCR（多模态解析用）
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    tesseract-ocr \
    tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt requirements-ml.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt \
    && if [ "$INSTALL_ML" = "1" ]; then pip install -r requirements-ml.txt; fi

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
