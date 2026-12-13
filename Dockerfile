FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
ENV PORT=9697 DATA_DIR=/data
EXPOSE 9697
CMD ["python3", "-u", "app.py"]
