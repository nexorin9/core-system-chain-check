#!/bin/sh
# 常驻服务启动包装（launchd 用）。
#
# systemd 用单元文件里的 EnvironmentFile=，不需要这个包装；两套部署读的是
# **同一个**环境变量文件（默认 /etc/csqc/csqc.env），换机器时只换这一个文件。
#
# 关键点：最后用 exec，让 python 进程**取代**本脚本成为 launchd 管的进程——
# 这样 launchctl bootout 发出的 SIGTERM 直接送到服务自己手里，服务才能
# 按「停轮询 → 断推送 → 等在途判定 → 落盘」的顺序收尾。

set -e

CSQC_HOME="${CSQC_HOME:-/opt/csqc}"
CSQC_ENV_FILE="${CSQC_ENV_FILE:-/etc/csqc/csqc.env}"

if [ -f "$CSQC_ENV_FILE" ]; then
    # set -a：下面读到的每个变量都自动 export 给子进程。
    set -a
    . "$CSQC_ENV_FILE"
    set +a
else
    echo "警告：环境变量文件 $CSQC_ENV_FILE 不存在；服务将按未配置凭据启动" >&2
fi

cd "$CSQC_HOME"
exec "$CSQC_HOME/venv/bin/python" -m csqc.service
