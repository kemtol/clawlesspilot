FROM python:3.12-slim

# Install system deps (for copilot CLI if needed locally; optional)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first (layer cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy agent code
COPY agent/ ./agent/

# Sessions + workspace are mounted as volumes at runtime
ENV PYTHONUNBUFFERED=1

CMD ["python", "agent/main.py"]
