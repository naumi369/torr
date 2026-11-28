# Optional Dockerfile for running on a VPS / always-on machine
FROM python:3.11-slim

# Install system dependencies for libtorrent
RUN apt-get update && apt-get install -y \
    python3-libtorrent \
    libtorrent-rasterbar-dev \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Create folders
RUN mkdir -p downloads history

EXPOSE 8501

# Persist downloads and history with volumes
VOLUME ["/app/downloads", "/app/history"]

CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]
