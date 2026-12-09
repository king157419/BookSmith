#!/bin/sh
# 把树莓派上的书稿主克隆（~/BookSmith/book）和 GitHub 私有仓库双向同步（只做快进，绝不强推）。
#   本地领先（网页里审核通过后合并的）→ 推送到 GitHub
#   GitHub 领先（有人在别处推了新提交）→ 本地快进
#   双方分叉 → 什么都不动，返回非 0，等人工处理
# 由 booksmith-book-sync.timer 每 5 分钟运行一次。
#
# 安全：这个仓库容器可写，而本脚本以宿主机登录用户的身份运行。容器里的进程若能改 .git/config、hooks、
# 或把锁文件换成符号链接，就能借本脚本在宿主机上执行命令或改文件。所以：
#   1. 运行前校验 .git：必须是真目录（不是符号链接、不是 gitdir 指针），不能有 commondir，
#      config 里只许出现下面白名单里的键（filter/diff/merge 驱动、include、url.insteadOf、
#      core.sshCommand、core.fsmonitor、credential.helper、alias 等任何会执行外部程序或改写地址的项都拒绝）；
#   2. 每条 git 都不读系统/全局配置，并用 -c 强制关掉 hooks、fsmonitor、凭据助手、分页器，
#      只允许 ssh 传输（file://、ext::、http 等一律拒绝），ssh 命令由本脚本指定（覆盖仓库里的 core.sshCommand）；
#   3. fetch / push 直接用校验过的远程地址和写死的 refspec，不经过仓库里的 remote 配置；
#   4. 锁文件放在仓库外面。
# 部署密钥照旧：ssh 读 ~/.ssh/config 里的主机别名（github-book / github-genai）。
set -u
BOOK="${BOOK_DIR:-$HOME/BookSmith/book}"
BRANCH=master
G="$BOOK/.git"
cd "$BOOK" || exit 2

LOCK="${XDG_RUNTIME_DIR:-$HOME}/.booksmith-book-sync.lock"
exec 9>"$LOCK"
flock -n 9 || { echo "另一个同步正在进行"; exit 0; }

refuse() { echo "拒绝同步：$1（书稿仓库可能被改动过，请人工检查 $G）"; exit 3; }

# ---------- 1. 校验 .git ----------
[ -d "$G" ] && [ ! -L "$G" ] || refuse ".git 不是普通目录"
[ ! -e "$G/commondir" ] && [ ! -L "$G/commondir" ] || refuse "出现了 .git/commondir"
[ -f "$G/config" ] && [ ! -L "$G/config" ] || refuse ".git/config 不是普通文件"
[ ! -e "$G/config.worktree" ] || refuse "出现了 .git/config.worktree"
# 在仓库外面读 config（--file 默认不展开 include），只列键名
KEYS=$(cd / && GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git config --file "$G/config" --list --name-only) \
    || refuse ".git/config 读不了"
ALLOWED='^(core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks|sharedrepository)|remote\.origin\.(url|fetch)|branch\.[A-Za-z0-9._/-]+\.(remote|merge)|user\.(name|email)|gc\.auto)$'
BAD=$(printf '%s\n' "$KEYS" | grep -v -E -i "$ALLOWED" | grep -v '^$' | head -5)
[ -z "$BAD" ] || refuse ".git/config 里有不允许的设置：$(echo $BAD)"
URL="${BOOK_REMOTE_URL:-$(cd / && GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git config --file "$G/config" --get remote.origin.url)}"
# 只接受 ssh 的 scp 写法，主机只能是 GitHub 或 ~/.ssh/config 里 github- 开头的别名（不许以 - 开头、不许空格、不许 ::）。
# 想钉死地址：在 booksmith-book-sync.service 里加 Environment=BOOK_REMOTE_URL=git@github-book:用户/仓库.git
printf '%s' "$URL" | grep -q -E '^(git@)?(github\.com|ssh\.github\.com|github-[A-Za-z0-9_-]+):[A-Za-z0-9][A-Za-z0-9._/-]*$' \
    || refuse "远程地址不是 GitHub 的 ssh 写法"
case "$URL" in *::*|*..*) refuse "远程地址可疑" ;; esac

# ---------- 2. 安全地调用 git ----------
export GIT_DIR="$G" GIT_WORK_TREE="$BOOK"
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_SSH_COMMAND="ssh -o BatchMode=yes" GIT_SSH_VARIANT=ssh
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false SSH_ASKPASS=/bin/false
export GIT_PAGER=cat PAGER=cat GIT_EDITOR=true GIT_SEQUENCE_EDITOR=true
unset GIT_EXTERNAL_DIFF GIT_PROXY_COMMAND GIT_EXEC_PATH GIT_TEMPLATE_DIR GIT_ALTERNATE_OBJECT_DIRECTORIES 2>/dev/null
sgit() {
    git -c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.untrackedCache=false \
        -c credential.helper= -c core.askPass=/bin/false -c core.pager=cat -c core.editor=true \
        -c protocol.allow=never -c protocol.ssh.allow=always \
        -c gc.auto=0 -c maintenance.auto=false "$@"
}

# ---------- 3. 同步 ----------
sgit fetch -q --no-tags "$URL" "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" || { echo "fetch 失败（网络？）"; exit 1; }
L=$(sgit rev-parse --verify -q "refs/heads/$BRANCH") || refuse "本地没有 $BRANCH"
R=$(sgit rev-parse --verify -q "refs/remotes/origin/$BRANCH") || { echo "取不到 origin/$BRANCH"; exit 1; }
[ "$L" = "$R" ] && exit 0
B=$(sgit merge-base "$L" "$R")

if [ "$B" = "$R" ]; then
    sgit push -q --no-verify "$URL" "$L:refs/heads/$BRANCH" && echo "已推送：$(sgit rev-list --count "$R..$L") 个提交（$R → $L）"
elif [ "$B" = "$L" ]; then
    if [ "$(sgit symbolic-ref -q --short HEAD)" = "$BRANCH" ]; then
        if [ -n "$(sgit status --porcelain --untracked-files=no)" ]; then
            echo "主克隆有未提交改动，暂不快进"; exit 1
        fi
        sgit merge -q --ff-only --no-verify "$R" && echo "已从 GitHub 快进到 $R"
    else
        sgit update-ref "refs/heads/$BRANCH" "$R" "$L" && echo "已从 GitHub 快进到 $R（未检出）"
    fi
else
    echo "本地与 GitHub 已分叉（本地 $L，GitHub $R），需要人工合并"; exit 1
fi
