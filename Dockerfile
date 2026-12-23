FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml ./
COPY healthhub ./healthhub
RUN pip install --no-cache-dir . && useradd --uid 1000 app && mkdir /data && chown app /data
USER app
ENV DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "healthhub.app"]
