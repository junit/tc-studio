ARG BASE_IMAGE=tc-studio-mcp-example-base:unprepared
FROM ${BASE_IMAGE}

USER root
COPY requirements.lock /opt/mcp-time-requirements.lock
COPY wheels/ /opt/mcp-time-wheels/
RUN uv pip install --python /app/.venv/bin/python --no-deps --require-hashes \
      --no-index --find-links=/opt/mcp-time-wheels \
      -r /opt/mcp-time-requirements.lock \
    && uv pip check --python /app/.venv/bin/python \
    && rm -rf /opt/mcp-time-wheels

ENV TZ=Asia/Shanghai PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /tmp
USER 65534:65534
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["/app/.venv/bin/python", "-m", "mcp_server_time", "--local-timezone=Asia/Shanghai"]
