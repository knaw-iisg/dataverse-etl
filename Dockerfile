FROM python:3.12-slim AS base

ARG VCS_REF=local
LABEL org.opencontainers.image.source="https://github.com/knaw-iisg/dataverse-etl"
LABEL org.opencontainers.image.revision=$VCS_REF

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /data/raw /data/output && chown -R 10001:10001 /data
COPY dataverse_to_rdf.py dataverse_harvest.py schema_mapper.py dcat_mapper.py ./

FROM base AS test
COPY tests ./tests
USER 10001:10001
RUN --network=none python tests/container_smoke.py

FROM base AS runtime
USER 10001:10001
ENTRYPOINT ["python", "/app/dataverse_to_rdf.py"]
CMD ["--help"]
