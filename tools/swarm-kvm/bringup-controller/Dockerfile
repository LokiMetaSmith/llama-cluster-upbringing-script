# Swarm KVM Bringup Controller — slim Python image.
# Build: docker build -t bringup-controller:local tools/swarm-kvm/bringup-controller/
FROM python:3.10-slim

# curl is used by the health-check style hooks; ca-certificates for Consul TLS.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY controller.py vlm_client.py targets.yaml ./
COPY profiles/ ./profiles/

# Non-root: the controller only needs outbound HTTP/MQTT/Consul access.
RUN useradd --create-home --uid 10001 bringup
USER bringup

ENTRYPOINT ["python", "controller.py"]
