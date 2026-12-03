FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FASTMCP_HOME=/var/lib/fastmcp
WORKDIR /app
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && \
    groupadd --gid 10001 gateway && \
    useradd --uid 10001 --gid 10001 --no-create-home --home-dir /var/lib/fastmcp gateway && \
    install -d -m 0700 -o gateway -g gateway /var/lib/fastmcp && \
    install -m 0600 -o gateway -g gateway /dev/null /var/lib/fastmcp/.volume-owner
COPY gateway.py .
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "gateway:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log", "--no-proxy-headers"]
