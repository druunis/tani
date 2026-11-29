FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY curated_lisbon/ ./curated_lisbon/

CMD ["python", "-m", "curated_lisbon.app"]
