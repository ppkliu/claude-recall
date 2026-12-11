#!/bin/sh
set -e
# 開機先補一次精簡版（背景執行，網頁不用等）；完整 --raw 交給每日排程
su-exec app /usr/local/bin/python3 /app/export_chats.py >> /archive/export.log 2>&1 &
crond -b -l 8
exec su-exec app /usr/local/bin/python3 /app/server.py
