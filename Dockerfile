FROM scratch AS weaver_source
COPY packages/weaver/src/mastermind_weaver /mastermind_weaver

FROM scratch AS bridge_source
COPY bridge/dist /bundle

FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ca-certificates openssl python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /usr/local/mastermind-venv
ENV PATH=/usr/local/mastermind-venv/bin:$PATH
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir -r requirements.lock \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin mastermind
COPY src /app/src
COPY component-lock.json /app/component-lock.json
COPY vendor/forge-scheme/ /app/vendor/forge-scheme/
COPY .release/components.json /app/.release/components.json
COPY --from=weaver_source /mastermind_weaver /app/src/mastermind_weaver
COPY --from=bridge_source /bundle /app/bridge
COPY --chmod=0555 bin/mastermind /usr/local/bin/mastermind
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
ENTRYPOINT ["python", "-m", "uvicorn", "mastermind.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "18390", "--no-access-log"]
