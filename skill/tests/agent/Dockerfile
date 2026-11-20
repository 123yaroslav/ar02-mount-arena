# Агент Hermes с навыком workdir-mount и FUSE. Собирается поверх образа исследователя кампании.
FROM arena-hermes:local
USER root
RUN apt-get update && apt-get install -y --no-install-recommends fuse3 libfuse2t64 iproute2 python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*
# У навыка свой venv, окружение харнеса не трогаем
COPY skill/requirements.txt /tmp/requirements.txt
RUN python3 -m venv /opt/skill-venv && /opt/skill-venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && ln -sf /opt/skill-venv/bin/python /usr/local/bin/python
ENV PATH=/opt/skill-venv/bin:$PATH
# Образ кампании ставит HERMES_HOME в /tmp, для агента навыка свой дом
ENV HERMES_HOME=/root/.hermes HOME=/root
COPY skill /root/.hermes/skills/workdir-mount
COPY skill/tests/agent/hermes.yaml /root/.hermes/config.yaml
WORKDIR /root
ENTRYPOINT []
