FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY purchasing ./purchasing
COPY data ./data
RUN pip install --no-cache-dir .
ENV PD_DB_PATH=/data/purchasing.db
VOLUME /data
EXPOSE 8000
CMD ["uvicorn", "--factory", "purchasing.app:create_app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
