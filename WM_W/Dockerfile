FROM gcc:14

WORKDIR /opt/wm-w

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates cmake libboost-program-options-dev libboost-url-dev libboost-json-dev libcurl4-openssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY CMakeLists.txt CmakeOptions.txt ./
COPY cmake/ cmake/
COPY include/ include/
COPY src/ src/
COPY config/cities.example.json ./cities.example.json
RUN cmake -S . -B build -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release \
    && cmake --build build --parallel 2

ENV WM_W_CONFIG_FILE=/etc/wm-w/cities.json
ENTRYPOINT ["/bin/sh", "-ec", "if [ -n \"${RAILWAY_VOLUME_MOUNT_PATH:-}\" ] && [ ! -e \"$WM_W_CONFIG_FILE\" ]; then cp /opt/wm-w/cities.example.json \"$WM_W_CONFIG_FILE\"; fi; exec /opt/wm-w/build/WM_W \"$@\"", "wm-w"]
