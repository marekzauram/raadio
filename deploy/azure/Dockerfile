FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY recorder/requirements*.txt recorder/
RUN pip install --no-cache-dir -r recorder/requirements-azure.txt
COPY recorder/*.py recorder/
COPY web/stations.json web/stations.json
COPY VERSION VERSION
ENV TZ=Europe/Tallinn PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/recorder/azure_worker.py"]
