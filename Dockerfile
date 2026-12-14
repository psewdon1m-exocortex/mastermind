FROM scratch AS weaver_source
COPY packages/weaver/src/mastermind_weaver /mastermind_weaver

FROM scratch AS bridge_source
COPY bridge/dist /bundle

FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir -r requirements.lock \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin mastermind
COPY src /app/src
COPY --from=weaver_source /mastermind_weaver /app/src/mastermind_weaver
COPY --from=bridge_source /bundle /app/bridge
COPY --chmod=0555 bin/mastermind /usr/local/bin/mastermind
ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
ENTRYPOINT ["python", "-m", "uvicorn", "mastermind.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "18390", "--no-access-log"]
