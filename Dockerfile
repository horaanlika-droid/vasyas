FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Установка системного FFmpeg и сертификатов
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Создание непривилегированного пользователя для безопасности
RUN useradd --create-home --shell /bin/bash botuser
WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY --chown=botuser:botuser . .

# Создаём рабочие директории с ограниченными правами
RUN mkdir -p /app/data /app/temp /app/logs && \
    chmod 700 /app/data /app/temp /app/logs && \
    chown -R botuser:botuser /app

USER botuser

CMD ["python", "main.py"]
