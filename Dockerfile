# The demo:            docker build -t ledgermatch . && docker run --rm -p 4320:4320 ledgermatch
# With your own data:  see "Your own data" in README.md
FROM python:3.12-slim
RUN useradd --create-home app
WORKDIR /srv/ledgermatch
COPY pyproject.toml ./
COPY ledgermatch ./ledgermatch
RUN pip install --no-cache-dir ".[postgres]"
USER app
WORKDIR /home/app
EXPOSE 4320
HEALTHCHECK CMD ["python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:4320/healthz', timeout=3)"]
CMD ["ledgermatch", "demo", "--host", "0.0.0.0"]
