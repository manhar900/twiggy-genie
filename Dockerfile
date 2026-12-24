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

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--app-dir", "backend", "--host", "0.0.0.0", "--port", "8000"]
