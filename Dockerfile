FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements-release.txt ./
RUN python -m pip install --no-cache-dir setuptools==80.9.0 -r requirements-release.txt

COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m pip install --no-cache-dir --no-build-isolation --no-deps .

COPY alembic.ini ./
COPY migrations ./migrations
COPY data/assignments.json ./data/assignments.json

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "school_lab.http:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
