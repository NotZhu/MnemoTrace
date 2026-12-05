FROM node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS console

WORKDIR /app/frontend
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN corepack enable && pnpm install --frozen-lockfile
COPY frontend/index.html frontend/tsconfig*.json frontend/vite.config.ts frontend/tailwind.config.ts frontend/postcss.config.js ./
COPY frontend/src/ src/
COPY frontend/public/ public/
COPY clients/typescript/src/generated/openapi.ts /app/clients/typescript/src/generated/openapi.ts
RUN pnpm run build

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df AS build

WORKDIR /app
RUN python -m pip install --no-cache-dir uv==0.12.14

COPY .python-version pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --extra server --no-install-project

COPY README.md LICENSE ./
COPY mnemotrace/ mnemotrace/
RUN uv sync --locked --no-dev --extra server --no-editable

FROM python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=build /app/.venv/ .venv/
COPY --from=console /app/frontend/dist/ console/
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "mnemotrace.server", "--host", "0.0.0.0", "--console-dir", "/app/console"]
