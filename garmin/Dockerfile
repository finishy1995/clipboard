FROM memory:latest
COPY --chown=app:app app/services/garmin_*.py /app/app/services/
COPY --chown=app:app scripts/garmin_worker.py /app/scripts/
HEALTHCHECK NONE
CMD ["python", "-m", "scripts.garmin_worker"]
