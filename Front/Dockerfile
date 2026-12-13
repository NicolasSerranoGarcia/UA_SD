FROM python:3.12-slim

WORKDIR /app/Front

COPY requirements.txt ./
RUN pip3 install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 3000

ENTRYPOINT ["python", "-u", "./app.py"]