FROM python:3.12-slim

# Prevent .pyc files and ensure logs stream immediately to `kubectl logs`
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first so Docker caches this layer when only main.py changes
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the proxy application code
COPY main.py .

EXPOSE 8080

# Bind to 0.0.0.0 so the Kubernetes Service can route traffic into the pod
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]