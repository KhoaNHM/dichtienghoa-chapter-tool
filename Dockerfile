FROM python:3.12-slim

WORKDIR /app

# Dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Source code (du lieu truyen/DB mount qua volume -> xem DEPLOY.md)
COPY app/ ./app/
COPY web/ ./web/
COPY glossary.json ./

# Du lieu truyen + SQLite DB nam o /app/data (mount volume vao day)
VOLUME ["/app/data"]

ENV NOVEL_HOST=0.0.0.0 NOVEL_PORT=8765
EXPOSE 8765

# Chi chay TRINH DOC/API, khong hot-reload
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8765"]
