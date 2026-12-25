FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt \
    && pip install --no-cache-dir -U "yt-dlp[default,deno]"
RUN yt-dlp --version && deno --version

COPY . .

CMD ["python", "main.py"]
