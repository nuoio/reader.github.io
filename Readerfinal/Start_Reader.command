#!/bin/zsh
cd -- "${0:A:h}" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  print "请先安装 Python 3，再运行阅读器。"
  read -r "reply?按回车关闭窗口"
  exit 1
fi
python3 reader_server.py
