FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client build-essential ca-certificates bash tini && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt requirements-browser.txt ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 GPT_LOCAL_DATA_DIR=/data
RUN pip install --no-cache-dir -r requirements.txt && python -m playwright install --with-deps chromium
RUN useradd --uid 10001 --create-home gptlocal && mkdir /data /workspace && chown gptlocal:gptlocal /data /workspace && chmod 700 /data /workspace
COPY . .
USER gptlocal
EXPOSE 3000
ENTRYPOINT ["/usr/bin/tini","--","python","desktop.py"]
CMD ["--no-browser","--host","0.0.0.0","--port","3000","--public-origin","http://127.0.0.1:3000"]
