FROM python:3.11-slim

# App user
RUN useradd -m appuser || true
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TELEGRAM_SESSION=/data/merchant_session

COPY backend/requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

# copy project
COPY . /app
RUN chown -R appuser:appuser /app

USER appuser

EXPOSE 8080
CMD ["sh","-c","exec uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers"]
