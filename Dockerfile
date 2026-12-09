FROM python:3.13-slim-bookworm AS install
COPY wheels /wheels
RUN --network=none python -m pip install --only-binary=:all: --no-index --no-deps --no-cache-dir --prefix=/runtime /wheels/*.whl
RUN rm -rf /runtime/share/jupyter
FROM python:3.13-slim-bookworm
COPY --from=install /runtime /usr/local
COPY LICENSE NOTICE /usr/share/doc/ai-service/
COPY sources /usr/share/doc/ai-service/sources
COPY notice-tools /notice-tools
RUN --network=none python /notice-tools/prepare_sources.py verify /usr/share/doc/ai-service/sources
RUN --network=none python /notice-tools/prepare_notices.py /usr/share/doc/ai-service/third-party /notice-tools/supplements && rm -rf /notice-tools
ARG SOURCE_SHA
LABEL org.opencontainers.image.source="https://github.com/hyperme-sh/ai-service" \
      org.opencontainers.image.revision="${SOURCE_SHA}"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "ai_service.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
