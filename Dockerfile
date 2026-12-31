FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CITESHELF_HOST=0.0.0.0 \
    CITESHELF_PORT=8000 \
    CITESHELF_DATA_DIR=/app/data \
    CITESHELF_DB_PATH=/app/data/citeshelf.db \
    CITESHELF_UPLOAD_DIR=/app/data/uploads

WORKDIR /app

RUN groupadd --system citeshelf && useradd --system --gid citeshelf citeshelf

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend
COPY sample_docs ./sample_docs
COPY main.py ./

RUN mkdir -p /app/data/uploads && chown -R citeshelf:citeshelf /app
USER citeshelf

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"

CMD ["uvicorn", "backend.citeshelf.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
