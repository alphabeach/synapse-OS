FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY web ./web
COPY schema.sql ./schema.sql
COPY run.py ./run.py

# Fly mounts the volume here; the directory keeps a plain `docker run` working.
RUN mkdir -p /data

EXPOSE 8770
CMD ["python", "run.py"]
