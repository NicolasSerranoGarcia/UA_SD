FROM gcc:14

WORKDIR /usr/src/water_management_app/watering_station/engine

RUN apt-get update && apt-get install -y --no-install-recommends librdkafka-dev cmake git ca-certificates pkg-config libboost-program-options-dev libboost-url-dev libboost-json-dev libssl-dev\
    && rm -rf /var/lib/apt/lists/*

# Build with WM_WS as the context so the shared HCP header is available.
COPY WM_WS_E/ .
COPY shared/ ../shared/

ARG BUILD_TESTING=OFF
RUN cmake -B build -S . -DBUILD_TESTING=${BUILD_TESTING} \
    && cmake --build build/

ARG QUEUE_ENDPOINT=iriguchi.proxy.rlwy.net:37040
ENV QUEUE_ENDPOINT=${QUEUE_ENDPOINT}

ARG STATE_FILE=/var/lib/wm-ws/state.jsonl
ENV STATE_FILE=${STATE_FILE}
ARG LOG_FILE=/var/log/wm-ws/wm-ws-engine.log
ENV LOG_FILE=${LOG_FILE}
RUN mkdir -p /var/lib/wm-ws /var/log/wm-ws

CMD ["sh", "-c", "\
    set -- ./build/WM_WS_E --queue \"$QUEUE_ENDPOINT\" --state-file \"$STATE_FILE\" --log-file \"$LOG_FILE\"; \
    if [ -n \"$STATION_KEY_FILE\" ]; then set -- \"$@\" --station-key-file \"$STATION_KEY_FILE\"; fi; \
    exec \"$@\""]
