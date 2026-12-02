FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt requirements-langchain.txt ./
RUN pip install --no-cache-dir -r requirements.txt -r requirements-langchain.txt
COPY . .
ENV PYTHONUNBUFFERED=1 TASK_BACKEND=http
CMD ["python", "wechat_smoke_test.py"]
