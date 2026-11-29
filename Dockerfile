FROM python:3.12-slim-bookworm

WORKDIR /service
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home app

COPY app ./app
COPY scripts/allocation.py ./scripts/allocation.py
COPY scripts/probe_checkout.py ./scripts/probe_checkout.py

USER app
CMD ["python", "-m", "app", "serve"]
