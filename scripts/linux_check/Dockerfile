# Образ для проверки навыка на Linux. Настоящий FUSE в песочнице и tc netem на обеих сторонах.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends fuse libfuse2 iproute2 util-linux procps \
    && rm -rf /var/lib/apt/lists/*
COPY skill/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY skill /skill
COPY scripts/linux_check /w
