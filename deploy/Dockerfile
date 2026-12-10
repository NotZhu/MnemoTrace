FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS build

WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.12.14

COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra server --no-install-project

COPY README.md LICENSE ./
COPY mnemotrace/ mnemotrace/
RUN uv sync --locked --no-dev --extra server --no-editable

FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=build /app/.venv/ .venv/
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "mnemotrace.server", "--host", "0.0.0.0"]
