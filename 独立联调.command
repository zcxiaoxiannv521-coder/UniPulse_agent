#!/bin/zsh
cd -- "${0:A:h}" || exit 1
if [[ -x .venv/bin/python ]]; then
    runtime_python="$PWD/.venv/bin/python"
elif [[ -x ../unipulse-venv/bin/python ]]; then
    runtime_python="${PWD:h}/unipulse-venv/bin/python"
else
    print '请先按 docs/STANDALONE_20261202.md 安装本机依赖。'
    read 'reply?按回车关闭。'
    exit 1
fi
print 'UniPulse 独立联调'
print '1 启动网页和后端（保持此窗口打开）'
print '2 打开企微与模型配置（只在本机填写）'
print '3 启动真实企微 Agent'
print '4 绑定刚刚从真实私聊捕获的身份'
print '5 更新并复制网页访问凭据（4小时有效）'
print '6 检查配置状态'
read 'choice?请输入 1—6：'
case "$choice" in
    1) "$runtime_python" -m scripts.standalone start ;;
    2) "$runtime_python" -m scripts.standalone prepare && open -a TextEdit .runtime/standalone/agent.env ;;
    3) "$runtime_python" -m scripts.standalone agent ;;
    4) "$runtime_python" -m scripts.standalone bind ;;
    5) "$runtime_python" -m scripts.standalone token && pbcopy < .runtime/standalone/web-token.txt && print '已复制，请粘贴到网页访问凭据框。' ;;
    6) "$runtime_python" -m scripts.standalone doctor ;;
    *) print '未执行任何操作。' ;;
esac
read 'reply?按回车关闭。'
