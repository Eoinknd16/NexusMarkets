FROM python:3.12-slim
# poppler-utils = pdftotext, for reading Trump's scanned disclosure PDFs
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nexusmarkets ./nexusmarkets
ENV DB_PATH=/data/nexusmarkets.db
EXPOSE 8787
CMD ["uvicorn", "nexusmarkets.app:app", "--host", "0.0.0.0", "--port", "8787", "--proxy-headers"]
