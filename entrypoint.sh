#!/bin/sh
set -e
# 使用者沒有先建立資料目錄時，Docker 會用 root 建立一個空目錄；只在這種情況改擁有者，已有內容的目錄一律不動
if [ "$(stat -c %u /archive)" = 0 ] && [ -z "$(ls -A /archive)" ]; then
  chown app:app /archive
  chmod 700 /archive
fi
# 排程以 app 身分寫這個記錄檔；若由 root 建立，排程的重新導向會被拒絕，整個指令不會執行
touch /archive/export.log
chown app:app /archive/export.log
# 開機先補一次精簡版（背景執行，網頁不用等）；完整 --raw 交給每日排程
su-exec app sh -c '/usr/local/bin/python3 /app/export_chats.py >> /archive/export.log 2>&1' &
crond -b -l 8
exec su-exec app /usr/local/bin/python3 /app/server.py
