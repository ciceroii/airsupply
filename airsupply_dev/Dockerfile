ARG BUILD_FROM=ghcr.io/ananthb/airsupply:v0.9.0
FROM ${BUILD_FROM}

# Only the Python implementation changed; retain the matching v0.9.0 Rust FFI.
COPY overlay/ /usr/src/airsupply/
COPY tests/ /tmp/airsupply-dev-tests/
RUN (python3 -c 'from zoneinfo import ZoneInfo; ZoneInfo("Pacific/Auckland")' || apk add --no-cache tzdata) \
    && python3 -c 'from zoneinfo import ZoneInfo; ZoneInfo("Pacific/Auckland")' \
    && python3 -m compileall -q /usr/src/airsupply \
    && python3 -c 'import ctypes; ctypes.CDLL("/usr/lib/libairsupply.so").airsupply_strerror' \
    && PYTHONPATH=/usr/src python3 -m unittest discover -s /tmp/airsupply-dev-tests -v \
    && rm -rf /tmp/airsupply-dev-tests

COPY run.sh /run.sh
RUN chmod a+x /run.sh

ENV AIRSUPPLY_VERSION="0.9.0-dev.2"
LABEL org.opencontainers.image.title="AirSupply Development" \
      org.opencontainers.image.source="https://github.com/ciceroii/airsupply" \
      org.opencontainers.image.version="0.9.0-dev.2" \
      org.opencontainers.image.licenses="GPL-3.0-only AND AGPL-3.0-only"
CMD ["/run.sh"]
