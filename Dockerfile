FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY curated_lisbon/ ./curated_lisbon/

CMD ["python", "-m", "curated_lisbon.app"]
