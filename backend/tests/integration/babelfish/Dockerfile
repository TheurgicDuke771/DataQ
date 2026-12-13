# Babelfish for PostgreSQL, built from the upstream release for the local `mssql` lane (README.md).
# Upstream publishes no image. Nothing here ships with DataQ.
FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS build

ARG BABELFISH_TAG=BABEL_5_6_0__PG_17_10
ARG BABELFISH_SHA256=07c9e3cd63990ec8071ebc7f8b890a486f9c61b3e9fa1922a040e83c5b3f5bad
ARG ANTLR_VERSION=4.13.2
ARG ANTLR_SHA256=0ed13668906e86dbc0dcddf30fdee68c10203dea4e83852b4edb810821bee3c4

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      bison build-essential ca-certificates cmake curl flex gawk libicu-dev libossp-uuid-dev \
      libreadline-dev libssl-dev libutfcpp-dev libxml2-dev libxml2-utils libxslt1-dev \
      openjdk-17-jre-headless pkg-config unixodbc-dev unzip uuid-dev xsltproc zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN curl -fsSLo babelfish.tar.gz \
      "https://github.com/babelfish-for-postgresql/babelfish-for-postgresql/releases/download/${BABELFISH_TAG}/${BABELFISH_TAG}.tar.gz" \
 && curl -fsSLo antlr.zip \
      "https://www.antlr.org/download/antlr4-cpp-runtime-${ANTLR_VERSION}-source.zip" \
 && echo "${BABELFISH_SHA256}  babelfish.tar.gz" | sha256sum -c - \
 && echo "${ANTLR_SHA256}  antlr.zip" | sha256sum -c - \
 && mkdir pg antlr \
 && tar -xzf babelfish.tar.gz -C pg --strip-components=1 \
 && unzip -q antlr.zip -d antlr \
 && cp "pg/contrib/babelfishpg_tsql/antlr/thirdparty/antlr/antlr-${ANTLR_VERSION}-complete.jar" \
      /usr/local/lib/

RUN cmake -S antlr -B antlr/build -DCMAKE_INSTALL_PREFIX=/usr/local -DANTLR_BUILD_CPP_TESTS=OFF \
      -DANTLR_JAR_LOCATION="/usr/local/lib/antlr-${ANTLR_VERSION}-complete.jar" \
 && make -C antlr/build -j"$(nproc)" install

ENV PREFIX=/opt/babelfish PG_CONFIG=/opt/babelfish/bin/pg_config PG_SRC=/src/pg \
    ANTLR4_VERSION=${ANTLR_VERSION} ANTLR4_JAVA_BIN=/usr/bin/java \
    ANTLR4_RUNTIME_LIBRARIES=/usr/local/include/antlr4-runtime \
    ANTLR_EXECUTABLE=/usr/local/lib/antlr-${ANTLR_VERSION}-complete.jar
RUN cd pg \
 && ./configure --prefix="$PREFIX" --with-icu --with-libxml --with-libxslt --with-openssl \
      --with-uuid=ossp \
 && make -j"$(nproc)" && make install \
 && make -C contrib -j"$(nproc)" && make -C contrib install \
 && cp "/usr/local/lib/libantlr4-runtime.so.${ANTLR_VERSION}" "$PREFIX/lib/"
RUN cd pg/contrib/babelfishpg_tsql/antlr && cmake -Wno-dev . && make all
RUN cd pg/contrib && for ext in common money tds tsql; do \
      make -C "babelfishpg_$ext" -j"$(nproc)" PG_CONFIG="$PG_CONFIG" \
      && make -C "babelfishpg_$ext" PG_CONFIG="$PG_CONFIG" install || exit 1; \
    done

FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libicu70 libossp-uuid16 libreadline8 libssl3 libxml2 libxslt1.1 unixodbc \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --create-home --home-dir /var/lib/babelfish postgres
COPY --from=build --chown=postgres /opt/babelfish /opt/babelfish
COPY --chmod=755 entrypoint.sh /entrypoint.sh
ENV PATH=/opt/babelfish/bin:$PATH LD_LIBRARY_PATH=/opt/babelfish/lib
USER postgres
EXPOSE 1433
ENTRYPOINT ["/entrypoint.sh"]
