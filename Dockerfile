FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ledger.py agent.py server.py ./
COPY static static
ENV LEDGER_DB=/tmp/ledger.db
CMD ["sh","-c","uvicorn server:app --host 0.0.0.0 --port ${PORT:-8080}"]
