# Video Clipper for a small server (Render, a VPS...). FFmpeg is installed here, which Render's plain Python image lacks.
#
#   Small server (default): only the light methods (Light vertical / Light cut), no Whisper, no OpenCV, low memory.
#   docker build -t video-clipper .
#
#   Everything (needs 2 GB+ RAM and a strong CPU): also the Full method.
#   docker build --build-arg REQUIREMENTS=requirements.txt -t video-clipper .
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

ARG REQUIREMENTS=requirements-lite.txt
COPY requirements.txt requirements-lite.txt ./
RUN pip install -r ${REQUIREMENTS}

COPY clipper ./clipper
COPY server ./server
COPY webui ./webui

# Jobs, clips, uploads and caches live here: mount a persistent disk at /data, or they are lost on every restart.
ENV CLIPPER_DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=10000
VOLUME /data
EXPOSE 10000

CMD ["python", "-m", "server", "--no-browser"]
