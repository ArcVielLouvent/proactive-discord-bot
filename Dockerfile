FROM python:3.12-slim

WORKDIR /app

# Install minimal system fonts for better Unicode support in PDF generation
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot/ ./bot/
COPY skills/ ./skills/

RUN mkdir -p /app/data/skills

ENV PYTHONUNBUFFERED=1

CMD ["python", "-m", "bot.main"]
