FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN useradd -u 65532 -U -s /bin/false nonroot && chown -R nonroot:nonroot /app

USER 65532

ENV DIRECTOR_PORT=8787 DIRECTOR_HOST=0.0.0.0

EXPOSE 8787

CMD ["python3", "-m", "director.server"]
