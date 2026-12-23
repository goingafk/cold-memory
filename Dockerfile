FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
WORKDIR /app
COPY cold_memory.py cold_memory_mcp.py cold_memory_fetch.py /app/
COPY demo/ /app/demo/
ENV COLD_MEMORY_DATA_DIR=/data PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
ENTRYPOINT ["python3", "/app/cold_memory.py"]
CMD ["--help"]
