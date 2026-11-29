FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd -r -u 10001 pbkb && mkdir -p /app/data /app/config && chown -R pbkb /app
USER pbkb
EXPOSE 8080
CMD ["pbkb", "serve"]
