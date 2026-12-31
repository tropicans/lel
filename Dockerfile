FROM mcr.microsoft.com/playwright/python:v1.49.1-jammy

ENV TZ=Asia/Jakarta
ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .
CMD ["python", "bot.py"]
