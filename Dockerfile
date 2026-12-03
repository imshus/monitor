FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd -r app && mkdir /data && chown app /data
USER app
ENV DB_PATH=/data/monitor.db
EXPOSE 8000
CMD ["gunicorn","-w","1","--threads","4","-b","0.0.0.0:8000","app:app"]
