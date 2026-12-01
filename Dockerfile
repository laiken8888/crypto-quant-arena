FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8588

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 自動生成手機 PWA 桌面圖示並確保 SQLite 持久化目錄存在
RUN mkdir -p /app/data/state /app/data/bot && python generate_icons.py

EXPOSE 8588

# 單一主程序 + 多執行緒，確保背景雙帳號排程器與 SQLite WAL 狀態完全同步
CMD ["sh", "-c", "gunicorn server:app --bind 0.0.0.0:${PORT:-8588} --workers 1 --threads 8 --timeout 180"]
