#!/bin/sh
set -eu

runner_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
export JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
export HADOOP_CONF_DIR=/etc/hadoop
umask 002

baseline=$(mktemp)
trap 'rm -f "$baseline"' EXIT
/opt/hadoop/bin/hdfs dfs -cat /kingsejong/fonts/sources.csv > "$baseline"

"$runner_dir/.venv/bin/python" -B "$runner_dir/collect.py" \
    --output /srv/kingsejong/ingest download "$runner_dir/sources.example.json" \
    --baseline "$baseline"
