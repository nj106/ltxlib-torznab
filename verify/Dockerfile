FROM ghcr.io/thephaseless/byparr:latest
COPY verify_app.py /app/verify_app.py
USER root
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000
ENV PORT=8192 DATA_DIR=/data
EXPOSE 8192
ENTRYPOINT ["tini", "-s", "--", "/app/.venv/bin/python", "verify_app.py"]
