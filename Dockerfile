# ============================================================
# 文档翻译工具 — 生产镜像
# 基础镜像与服务器现状对齐（Python 3.12）；
# PyMuPDF/pdf2docx 等均有 manylinux wheel，无需额外系统依赖
# ============================================================
FROM python:3.12-slim

# 不生成 .pyc、不缓冲输出，便于容器日志收集
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# 系统依赖：Tesseract OCR 引擎 + 多语言包（扫描件本地离线识别）
# 换用清华 Debian 镜像加速（与下方 pip 清华源一致）；装完即校验版本
RUN set -eux; \
    if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's|deb.debian.org|mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu \
        tesseract-ocr-chi-sim tesseract-ocr-jpn; \
    rm -rf /var/lib/apt/lists/*; \
    tesseract --version

# 非 root 运行用户（uid 1000）
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid appuser --create-home appuser

WORKDIR /app

# 先复制依赖清单并安装，充分利用层缓存（代码变更不触发重装）
COPY requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

# 再复制应用代码（词汇库随镜像分发，翻译功能必需）
COPY backend/ backend/
COPY frontend/ frontend/
COPY data/ data/
COPY config.yaml .
COPY run.py .
# Streamlit 服务级配置：maxMessageSize=1024 无法通过 run.py 命令行参数传入，
# 容器内必须保留该文件使 1GB 消息上限与上传上限对齐
COPY .streamlit/ .streamlit/

# 私有翻译历史目录：预先创建并归属 appuser，
# named volume 首次挂载时会沿用此属主，保证非 root 进程可写
RUN mkdir -p /app/var/private && chown -R appuser:appuser /app/var/private

EXPOSE 8502 8503

USER appuser

# 双进程监督启动器：先起 8503 认证/下载服务，再起 8502 界面（内置单实例检查）
CMD ["python", "run.py"]
