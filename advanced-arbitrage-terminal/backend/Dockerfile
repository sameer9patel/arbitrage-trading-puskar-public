FROM python:3.12-slim
# Non-root runtime user (LOW hardening): app code owned by appuser,
# process runs unprivileged. Port 18101 > 1024 needs no capabilities.
RUN groupadd --system appgroup && useradd --system --gid appgroup --uid 10001 appuser
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=appuser:appgroup app ./app
USER appuser
EXPOSE 18101
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:18101/health')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18101"]
