FROM python:3.12-alpine
WORKDIR /app
COPY app.py telegram_out.py events.py ne_bridge.py admin.html /app/
RUN mkdir -p /data
ENV PORT=8787 DATA_DIR=/data TZ=Asia/Shanghai
EXPOSE 8787
VOLUME ["/data"]
CMD ["python3", "/app/app.py"]
