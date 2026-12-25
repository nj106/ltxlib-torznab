FROM ghcr.io/thephaseless/byparr:latest
COPY verify_app.py /app/verify_app.py
ENV PORT=8192 DATA_DIR=/data
EXPOSE 8192
ENTRYPOINT ["tini", "-s", "--", "/app/.venv/bin/python", "verify_app.py"]
