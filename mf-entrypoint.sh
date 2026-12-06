#!/bin/sh
# 复刻官方 entrypoint.sh 的 jemalloc 预载，然后把进程交给 shim；
# shim 在同一个 Python 进程里 runpy 启动 MA，保证补丁先于 MA 初始化生效。
set -eu

for path in /usr/lib/*/libjemalloc.so.2; do
    if [ -f "$path" ]; then
        export LD_PRELOAD="$path"
        export MALLOC_CONF="background_thread:true,dirty_decay_ms:5000,muzzy_decay_ms:5000"
        break
    fi
done

exec python /ma_host.py "$@"
