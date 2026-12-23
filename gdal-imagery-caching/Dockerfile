FROM ghcr.io/osgeo/gdal:ubuntu-small-3.12.4

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3-pip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-cloud.txt .
RUN python3 -m pip install --break-system-packages --no-cache-dir -r requirements-cloud.txt
COPY tiles.py worker.py ./
ENTRYPOINT ["python3", "/app/worker.py"]
