FROM mcr.microsoft.com/playwright/python:v1.63.0-noble
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY flipkart_tracker.py .
CMD gunicorn -w 1 --threads 8 -b 0.0.0.0:${PORT:-10000} flipkart_tracker:app