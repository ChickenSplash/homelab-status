# Status collector: Python standard library only. tzdata for the "today" totals in UK time.
FROM python:3.14-alpine
RUN apk add --no-cache tzdata
WORKDIR /app
COPY collector.py .
# Named volumes copy this ownership on first use, so uid 1000 can write to them.
RUN mkdir -p /public /state && chown 1000:1000 /public /state
USER 1000:1000
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python3", "/app/collector.py"]
