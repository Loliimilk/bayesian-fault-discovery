FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
WORKDIR /opt/bfd
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/opt/bfd/apps/optimizer/src \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
COPY apps/optimizer/requirements.lock apps/optimizer/
RUN python -m pip install --no-cache-dir --disable-pip-version-check --require-hashes \
    --only-binary=:all: -r apps/optimizer/requirements.lock && python -m pip check
COPY apps/optimizer/src/fault_discovery/*.py apps/optimizer/src/fault_discovery/
COPY contracts/run.schema.json contracts/targets.json contracts/
COPY tests/fixtures/store-11-v1.graph.json tests/fixtures/
COPY examples/search.json examples/
USER 65532:65532
ENTRYPOINT ["python", "-B", "-m", "fault_discovery"]
CMD ["--replay-client-bo", "examples/search.json"]
