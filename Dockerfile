FROM python:3.11-slim

# 1. Install system tools, ffmpeg, and Node.js 20+
RUN apt-get update && apt-get install -y curl git ffmpeg \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 2. Install Python dependencies, latest yt-dlp, and PO token plugin
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U yt-dlp bgutil-ytdlp-pot-provider==2.0.2

# 3. Install and compile the PO Token HTTP server
RUN git clone --single-branch --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/pot-server \
    && cd /opt/pot-server/server \
    && npm ci \
    && npx tsc

# 4. Copy your app code and startup script
COPY . .
RUN chmod +x /app/start.sh

# Adjust port if your app listens on a different port (e.g., 5000 or 8000)
EXPOSE 3000
CMD ["/app/start.sh"]
