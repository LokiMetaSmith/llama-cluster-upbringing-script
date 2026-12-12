FROM python:3.10-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    libtesseract-dev \
    v4l-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY capture.py capture_server.py requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

EXPOSE 8095

CMD ["python", "capture_server.py", "--host", "0.0.0.0", "--port", "8095"]
