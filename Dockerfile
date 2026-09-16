FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY bot.py .
COPY music/ ./music/
COPY cogs/ ./cogs/

RUN useradd --create-home --shell /bin/bash musicbot \
    && chown -R musicbot:musicbot /app

USER musicbot

CMD ["python", "bot.py"]
