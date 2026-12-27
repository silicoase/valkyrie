#!/bin/bash
set -eu

mkdir -p /logs/verifier
if [ "$(cat /etc/private-registry-marker 2>/dev/null)" = 'valkyrie-private-registry-example' ] &&
    [ "$(cat /app/hello.txt 2>/dev/null)" = 'Hello, world!' ]; then
    echo 1 > /logs/verifier/reward.txt
else
    echo 0 > /logs/verifier/reward.txt
fi
