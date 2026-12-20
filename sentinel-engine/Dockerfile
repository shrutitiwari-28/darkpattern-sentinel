FROM mcr.microsoft.com/playwright/python:v1.66.1-jammy

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    STORE_SERVICE_DIR=/repo/store-service \
    STORE_B_DIR=/repo/store-b

WORKDIR /repo/sentinel-engine

COPY sentinel-engine/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sentinel-engine/ /repo/sentinel-engine/
COPY store-service/ /repo/store-service/
COPY store-b/ /repo/store-b/

EXPOSE 8080

CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
