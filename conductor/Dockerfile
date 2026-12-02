FROM python:3.13-slim
RUN useradd --uid 10001 --no-create-home conductor && mkdir /data && chown conductor /data
COPY conductor.py /app/conductor.py
USER conductor
ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/conductor.py"]
