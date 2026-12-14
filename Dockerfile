# 第一階段：編譯 Rust 核心（深度搜尋），靜態連結 musl，只取出約 2MB 的執行檔
FROM rust:1-alpine AS core
WORKDIR /core
COPY core/Cargo.toml core/Cargo.lock ./
COPY core/src ./src
RUN cargo build --release --locked

# 第二階段：執行環境（Python 只當介面：網頁、索引、排程）
FROM python:3.12-alpine
ARG UID=1000
ARG GID=1000
RUN apk add --no-cache tzdata su-exec \
 && addgroup -g "$GID" app && adduser -D -H -u "$UID" -G app app
WORKDIR /app
COPY export_chats.py server.py raw_store.py notes_index.py redact.py codex.py mirror.py bundle.py mdhtml.py entrypoint.sh ./
COPY --from=core /core/target/release/recall-core ./bin/recall-core
COPY crontab /etc/crontabs/app
ENV TZ=Asia/Taipei CHAT_SRC=/src CHAT_OUT=/archive HOST=0.0.0.0 PORT=8787 PYTHONUNBUFFERED=1
EXPOSE 8787
HEALTHCHECK --interval=5m CMD wget -qO- http://127.0.0.1:8787/healthz || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
