FROM python:3.12-slim

WORKDIR /app

# Install WeasyPrint native libs (Pango/Cairo/GdkPixbuf) + clean Latin & Japanese CJK fonts
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libcairo2 \
        libgdk-pixbuf-2.0-0 \
        shared-mime-info \
        fonts-dejavu-core \
        fonts-liberation \
        fonts-ipafont-gothic \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/
COPY skills/ ./skills/

RUN mkdir -p /app/data/skills

ENV PYTHONUNBUFFERED=1

CMD ["python", "-m", "bot.main"]
