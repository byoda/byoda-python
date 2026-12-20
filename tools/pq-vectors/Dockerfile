# Bouncy Castle test-vector generator for X.509 alternative signatures.
# Build: docker build -t byoda-pq-vectors tools/pq-vectors
# Run:   docker run --rm -v $PWD/tests/collateral/pq:/out \
#            byoda-pq-vectors generate|verify /out
FROM eclipse-temurin:21-jdk

ARG BC_VERSION=1.87
ARG BC_REPO=https://repo1.maven.org/maven2/org/bouncycastle

WORKDIR /opt/vectors

RUN set -eu; \
    for a in bcprov bcpkix bcutil; do \
        curl -fsSLO "${BC_REPO}/${a}-jdk18on/${BC_VERSION}/${a}-jdk18on-${BC_VERSION}.jar"; \
    done; \
    printf '%s  %s\n' \
        12d2d3dd82a9ec15e92ec7c7943ee64f6097c6dc12c07e984f1693b77565b9aa bcprov-jdk18on-1.87.jar \
        a44be2660d72ed88673372b8cc2d53a25a5aaf27122fb803ed93f07147536aa1 bcpkix-jdk18on-1.87.jar \
        af46dd381553fdc466cd0c18f8bf2144c7dbcb7337eee3e16cab15e96613ddf0 bcutil-jdk18on-1.87.jar \
        | sha256sum -c -

COPY Vectors.java .
RUN javac -cp '*' Vectors.java

ENTRYPOINT ["java", "-cp", "/opt/vectors:/opt/vectors/*", "Vectors"]
