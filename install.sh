#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Feishu Bot Gateway (mybot + Web Clipper) 一键部署脚本 (Ubuntu / Debian)
# 适用于全新 Linux 机器，自动安装系统依赖、中文字体（含微软雅黑）、Python 依赖与 systemd 服务
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
echo ">>> [1/5] 安装系统依赖 (LibreOffice Writer, Ghostscript, Noto CJK 字体, Poppler)..."
sudo apt-get update -qq
sudo apt-get install -y --no-install-recommends \
  python3 python3-pip curl fontconfig \
  libreoffice-writer ghostscript poppler-utils \
  fonts-noto-cjk fonts-wqy-zenhei

echo ">>> [2/5] 安装微软雅黑字体 (Microsoft YaHei Regular + Bold)..."
if ! fc-list | grep -qiE "yahei|msyh"; then
  sudo mkdir -p /usr/local/share/fonts/msyh
  sudo curl -fsSL -o /usr/local/share/fonts/msyh/msyh.ttf \
    "https://raw.githubusercontent.com/dolbydu/font/master/unicode/Microsoft%20Yahei.ttf"
  sudo curl -fsSL -o /usr/local/share/fonts/msyh/msyhbd.ttf \
    "https://raw.githubusercontent.com/dolbydu/font/master/unicode/Microsoft%20Yahei%20Bold.ttf" || true
  sudo chmod 644 /usr/local/share/fonts/msyh/*.ttf
  sudo fc-cache -fv /usr/local/share/fonts/msyh
else
  echo "    已检测到微软雅黑字体，跳过下载。"
fi

echo ">>> [3/5] 安装 Python 依赖..."
pip3 install --user --break-system-packages -r "${SCRIPT_DIR}/requirements.txt" || \
  pip3 install --user -r "${SCRIPT_DIR}/requirements.txt"

echo ">>> [4/5] 准备配置文件..."
if [[ ! -f "${SCRIPT_DIR}/config.json" ]]; then
  cp "${SCRIPT_DIR}/config.example.json" "${SCRIPT_DIR}/config.json"
  echo "    已生成 ${SCRIPT_DIR}/config.json，请填入你的飞书 app_id 与 app_secret。"
fi

echo ">>> [5/5] 部署完成！"
echo ""
echo "后续启动步骤："
echo "  1. 编辑 ${SCRIPT_DIR}/config.json，填写飞书 app_id / app_secret"
echo "  2. 启动 Web Clipper:  python3 ${SCRIPT_DIR}/web-clipper/server.py"
echo "  3. 启动 mybot 网关:    python3 -u ${SCRIPT_DIR}/bot_gateway.py --config ${SCRIPT_DIR}/config.json"
echo "  4. 如需 systemd 守护进程，请参考 README.md 中的 systemd 配置章节。"
