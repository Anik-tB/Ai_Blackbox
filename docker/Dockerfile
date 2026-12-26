FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY pyproject.toml README.md ./
COPY aidbg ./aidbg
RUN pip install --no-cache-dir ".[postgres]" && useradd --create-home aidbg && mkdir /project && chown aidbg /project \
    && git config --system --add safe.directory /project
USER aidbg
ENV AIDBG_HOST=0.0.0.0 AIDBG_PROJECT=/project AIDBG_DATABASE_URL=sqlite:////home/aidbg/data/aidbg.db
EXPOSE 8765
HEALTHCHECK CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8765/api/v1/health')"
CMD ["python", "-m", "aidbg.server.main"]
