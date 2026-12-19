# syntax=docker/dockerfile:1.7

FROM eclipse-temurin:25.0.5.1_2-jre-alpine-3.23@sha256:a9ad5ffc0593db3a5ae4042a31c0d0d7a27320540d7e4de809e845f6809b1399

RUN apk add --no-cache --upgrade \
        'brotli-libs>=1.2.1-r0' \
        'busybox>=1.37.0-r34' \
        'libcrypto3>=3.5.10-r0' \
        'libexpat>=2.8.5-r0' \
        'libfontenc>=1.1.10-r0' \
        'libssl3>=3.5.10-r0' \
        'openssl>=3.5.10-r0' \
        'p11-kit>=0.26.2-r0' \
        'p11-kit-trust>=0.26.2-r0' \
        'zlib>=1.4-r0' \
    && addgroup -S -g 10001 offertrack \
    && adduser -S -D -H -u 10001 -G offertrack offertrack

WORKDIR /app

COPY --chown=10001:10001 --chmod=0444 app.jar /app/app.jar

ENV SERVER_PORT=8080

EXPOSE 8080

USER 10001:10001

ENTRYPOINT ["java", "-jar", "/app/app.jar"]
