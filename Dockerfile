FROM python:3.12-slim

WORKDIR /app

# Install WeasyPrint (Pango/Cairo/HarfBuzz) + Unicode fonts for rich HTML/CSS->PDF & visual rendering
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libcairo2 \
        libpango-1.0-0 \
        libpangocairo-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        libgdk-pixbuf-2.0-0 \
        libffi-dev \
        shared-mime-info \
        fonts-dejavu-core \
        fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/
COPY skills/ ./skills/

RUN mkdir -p /app/data/skills

ENV PYTHONUNBUFFERED=1
ENV MPLBACKEND=Agg

CMD ["python", "-m", "bot.main"]
