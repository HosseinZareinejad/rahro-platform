FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY support_api ./support_api
COPY scripts ./scripts
COPY data ./data
USER 65532:65532
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "support_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
