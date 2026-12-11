# --- Étape 1 : LibreDWG (conversion DWG → DXF), compilé depuis les sources GNU ---------------
FROM python:3.12-slim AS libredwg
ARG LIBREDWG_VERSION=0.15
RUN apt-get update && apt-get install -y --no-install-recommends build-essential pkg-config curl xz-utils ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://ftp.gnu.org/gnu/libredwg/libredwg-${LIBREDWG_VERSION}.tar.xz | tar xJ -C /tmp \
 && cd /tmp/libredwg-${LIBREDWG_VERSION} \
 && ./configure --prefix=/opt/libredwg --disable-bindings --disable-docs --disable-static \
 && make -j"$(nproc)" && make install

# --- Étape 2 : application -----------------------------------------------------------------
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PATH=/opt/libredwg/bin:$PATH LD_LIBRARY_PATH=/opt/libredwg/lib MPLBACKEND=Agg
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg antiword fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
COPY --from=libredwg /opt/libredwg /opt/libredwg
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir . && useradd -r -u 10001 -m pbkb && mkdir -p /app/data /app/config && chown -R pbkb /app
USER pbkb
EXPOSE 8080
CMD ["pbkb", "serve"]
