FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FLASK_ENV=production \
    FLASK_HOST=0.0.0.0 \
    PORT=8080 \
    FACE_ENGINE=insightface \
    INSIGHTFACE_MODEL=buffalo_l \
    HOME=/home/user

# System dependencies for insightface (build), OpenCV, and FAISS OpenMP
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        g++ \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Run as non-root user
RUN useradd -m -u 1000 user

WORKDIR /app

COPY requirements.prod.txt .
RUN pip install --upgrade pip && pip install -r requirements.prod.txt

COPY --chown=user:user . .

RUN mkdir -p /app/data/events /app/uploads /home/user/.insightface \
    && chown -R user:user /app /home/user/.insightface

USER user

EXPOSE 8080

# Single worker with threads keeps in-memory InsightFace model and locks consistent
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 4 --timeout 180 app:app"]
