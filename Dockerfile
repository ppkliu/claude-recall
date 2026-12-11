FROM python:3.12-alpine
ARG UID=1000
ARG GID=1000
RUN apk add --no-cache tzdata su-exec \
 && addgroup -g "$GID" app && adduser -D -H -u "$UID" -G app app
WORKDIR /app
COPY export_chats.py server.py entrypoint.sh ./
COPY crontab /etc/crontabs/app
ENV TZ=Asia/Taipei CHAT_SRC=/src CHAT_OUT=/archive HOST=0.0.0.0 PORT=8787 PYTHONUNBUFFERED=1
EXPOSE 8787
HEALTHCHECK --interval=5m CMD wget -qO- http://127.0.0.1:8787/healthz || exit 1
ENTRYPOINT ["/app/entrypoint.sh"]
