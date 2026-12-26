#!/bin/zsh
cd -- "${0:A:h}" || exit 1
unset DEEPSEEK_API_KEY
for py in python3.11 python3 python3.12 python3.13 python3.14; do
    if command -v "$py" >/dev/null && "$py" -EsB -c 'import sys; sys.exit(sys.version_info < (3,11))'; then
        exec "$py" -EsB -m agent.studio
    fi
done
echo "自定义分析需要 Python 3.11 或以上版本，已为你打开离线回放。"
open EulerScope.html
