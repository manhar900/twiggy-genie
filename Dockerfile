FROM python:3.11-slim

WORKDIR /app

COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY data ./data
COPY backend ./backend
COPY frontend ./frontend
COPY evals ./evals

ENV PYTHONUNBUFFERED=1
ENV TWIGGY_DATA_DIR=/app/data
ENV TWIGGY_DB_PATH=/app/backend/twiggy.db

# Pre-seed SQLite DB at image build time so cold starts boot in <1s
RUN PYTHONPATH=/app/backend python3 -c "from app.db import init_and_seed_db; init_and_seed_db()"

EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port ${PORT:-8000}"]
