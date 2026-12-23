#!/bin/bash

# set -x
export DOCKER_BUILD_KIT=1

if [ ! -d .git ]; then
    echo "Must be run from a git directory"
    exit 1
fi

NAME=$1

TARGET=

DOCKER=docker
#DOCKER=/home/steven/bin/nerdctl

# POD
if [[ "${NAME}" == "pod" || "${NAME}" == "p" ]]; then
    TARGET="pod"
fi

# Directory service
if [[ "${NAME}" == "dir" || "${NAME}" == "byoda-directory" || "${NAME}" == "d" ]]; then
    TARGET="directory"
fi

# BYODA Service
if [[ "${NAME}" == "svc" || "${NAME}" == "byoda-svc" || "${NAME}" == "s" ]]; then
    TARGET="service"
fi

# BYO.Tube service
if [[ "${NAME}" == "b" || "${NAME}" == "t" || "${NAME}" == "byotube" || "${NAME}" == "tube" ]]; then
    TARGET="byotube-service"
fi

# BYO.Tube asset updates worker
if [[ "${NAME}" == "svcassetupdatesworker" || "${NAME}" == "updates" || "${NAME}" == "u" ]]; then
    TARGET="service-asset-updates-worker"
fi

# BYO.Tube asset refresh worker
if [[ "${NAME}" == "svcassetrefreshworker" || "${NAME}" == "refresh" || "${NAME}" == "r" ]]; then
    TARGET="service-asset-refresh-worker"
fi

# BYO.Tube channel refresh worker
if [[ "${NAME}" == "svcchannelrefreshworker" || "${NAME}" == "channel" || "${NAME}" == "cr" || "${NAME}" == "c" ]]; then
    TARGET="service-channel-refresh-worker"
fi

# BYO.Tube index writer, the only Manticore writer
if [[ "${NAME}" == "iw" || "${NAME}" == "indexwriter" || "${NAME}" == "index-writer" ]]; then
    TARGET="byotube-index-writer"
fi

# BYO.Tube email worker
if [[ "${NAME}" == "e" || "${NAME}" == "email" ]]; then
    TARGET="service-email-worker"
fi

# Generic BYODA application server
if [[ "${NAME}" == "a" || "${NAME}" == "byoda-app" || "${NAME}" == "app" || "${NAME}" == "w" ]]; then
    TARGET="app"
fi

# Angie
if [[ "${NAME}" == "angie" ]]; then
    TARGET="angie"
    ANGIE_TAG=latest
    ${DOCKER} build . --file Dockerfile-${TARGET} --tag byoda/${TARGET}:${ANGIE_TAG} --build-arg TAG=${ANGIE_TAG}
    if [ "$?" -eq "0" ]; then
        # The build tagged the image it built. Do not look up the image
        # by creation time: an image built from cache keeps its original
        # creation time, so it need not be the newest image.
        IMAGE_ID=$(${DOCKER} image inspect --format='{{.Id}}' byoda/${TARGET}:${ANGIE_TAG})
        echo "Pushing image: ${IMAGE_ID}"
        ${DOCKER} push byoda/${TARGET}:${ANGIE_TAG}
        echo "Docker build of Angie completed"
        exit 0
    else
        echo "Docker build of Angie failed"
        exit 1
    fi
fi

if [ -z "${TARGET}" ]; then
    echo "Must specify a target: ${NAME}"
    exit 1
fi


if [ -z "${TAG}" ]; then
    RESULT=$(git status | grep 'branch main')
    if [ "$?" -eq "0" ]; then
        export TAG=latest
    else
        if [[ "${TARGET}" == "pod" || "${TARGET}" == "p" ]]; then
            export TAG=dev
        else
            export TAG=latest
        fi
    fi
fi

echo "Using tag: ${TAG}"

TARGETS="pod service service-asset-updates-worker service-asset-refresh-worker service-email-worker directory service-channel-refresh-worker byotube-service byotube-index-writer app"
if echo "${TARGETS}" | grep -qw "${TARGET}"; then
    echo "Building container for byoda-${TARGET} with TAG ${TAG} using Dockerfile-${TARGET}"
else
    echo "Invalid target: ${TARGET}"
    exit 1
fi

PLATFORMS='linux/amd64'

# Multi-arch builds for pod fail because of aiohttp dependency in
# Azure SDK
# if [ "${TARGET}" == "pod" ]; then
#     PLATFORMS='linux/amd64,linux/arm64'
# fi

${DOCKER} buildx build . --platform ${PLATFORMS} --file Dockerfile-${TARGET} --tag byoda/byoda-${TARGET}:${TAG} --build-arg TAG=${TAG}

if [ "$?" -eq "0" ]; then
    # The build tagged the image it built. Do not look up the image by
    # creation time: an image built from cache keeps its original
    # creation time, so it need not be the newest image.
    IMAGE_ID=$(${DOCKER} image inspect --format='{{.Id}}' byoda/byoda-${TARGET}:${TAG})
    # NOPUSH=1 builds the image locally without pushing it
    if [ -n "${NOPUSH}" ]; then
        echo "Built image ${IMAGE_ID}, not pushing (NOPUSH is set)"
    else
        echo "Pushing image: ${IMAGE_ID}"
        ${DOCKER} push byoda/byoda-${TARGET}:${TAG}
    fi
    echo "Docker build completed"
else
    echo "Docker build failed"
fi

