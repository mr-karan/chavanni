FROM python:3.12-slim

RUN useradd --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

USER appuser

ENTRYPOINT ["chavanni-imap-cas"]
CMD ["--config", "/run/secrets/imap-cas.toml", "--watch", "--poll-seconds", "900"]
