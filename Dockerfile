ARG BASE_TAG=latest
FROM sourcepole/qwc-uwsgi-base:alpine-$BASE_TAG

ARG UPDATE_DEPS=false

WORKDIR /srv/qwc_service

COPY pyproject.toml uv.lock ./

RUN \
    apk add --no-cache --virtual runtime-deps libpq && \
    apk add --no-cache --update --virtual build-deps libpq-dev gcc musl-dev python3-dev && \
    if [ "${UPDATE_DEPS}" = "true" ]; then \
        uv lock --upgrade; \
    fi && \
    uv sync --frozen && \
    uv cache clean && \
    apk del build-deps

COPY src /srv/qwc_service/

# download JSON schemas for QWC services
ENV JSON_SCHEMAS_PATH=/srv/qwc_service/schemas/
RUN mkdir /srv/qwc_service/schemas/
RUN uv run /srv/qwc_service/download_json_schemas.py

# Copy qwc-config-generator.json last (overwrite downloaded JSON schema)
COPY schemas/qwc-config-generator.json /srv/qwc_service/schemas/qwc-config-generator.json
