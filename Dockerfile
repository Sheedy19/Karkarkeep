FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
ENV KARIKEEP_HOSTED=1
# one worker only: job progress is kept in memory
CMD gunicorn -w 1 --threads 8 -b 0.0.0.0:${PORT:-10000} app:app
