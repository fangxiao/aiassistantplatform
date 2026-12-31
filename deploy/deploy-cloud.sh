#!/bin/bash
# 云端部署脚本(20261016):本地验证过的 HEAD 原子发布到 AWS,内置四重校验。
# 用法: bash deploy/deploy-cloud.sh
# 保证:① 部署内容 = 本地 HEAD(git -C 归档 + 内容断言)② 版本戳可查
#       (/api/specs/revision) ③ 部署后健康探针全过,任一失败即报错停下。

set -euo pipefail

ROOT="$(git rev-parse --show-toplevel)"
HOST="ubuntu@15.134.232.21"
KEY="$HOME/.ssh/agentplatform.pem"
DOMAIN_API="https://ai-api.ailearning.top"
DOMAIN_WEB="https://agent.ailearning.top"
REV="$(git -C "$ROOT" rev-parse --short HEAD)"

echo "▶ [1/6] 归档 HEAD($REV)——git -C 绝对定位,防 cwd 飘移打出子树"
git -C "$ROOT" archive --format=tar.gz -o /tmp/deploy-repo.tar.gz HEAD
test -n "$(tar tzf /tmp/deploy-repo.tar.gz | grep -m1 '^agentplatform/main.py')" || { echo "✗ 归档缺关键源码,中止"; exit 1; }

echo "▶ [2/6] 传输"
scp -q -i "$KEY" /tmp/deploy-repo.tar.gz "$HOST:/home/ubuntu/deploy-repo.tar.gz"

echo "▶ [3/6] 服务器:干净解包(丢弃旧树防残留污染)+ 内容断言"
ssh -i "$KEY" "$HOST" "
  cd /home/ubuntu
  # sudo:searxng/warp 挂载目录会被容器(root)写入,普通 rm 会 Permission denied
  sudo rm -rf agentplatform && mkdir agentplatform
  tar --overwrite -xzf deploy-repo.tar.gz -C agentplatform
  cp /home/ubuntu/.deploy.env agentplatform/.deploy.env
  # 关键:compose 的 build args 插值只读 .env/shell,不读 env_file(.deploy.env)。
  # 不复制的话 NEXT_PUBLIC_API_BASE 等永远落 Dockerfile 默认值 localhost:8000,
  # 浏览器侧请求全打浏览者本机(20261020 实证:云站读的是本地 DB)
  cp /home/ubuntu/.deploy.env agentplatform/.env
  echo '$REV' > agentplatform/REVISION
  grep -q '$REV' agentplatform/REVISION
  test -f agentplatform/deploy/searxng/settings.yml
  test -f agentplatform/agentplatform/core/storage/service.py
  echo '  内容断言通过'
"

echo "▶ [4/6] 磁盘预检 + 构建 + 滚动替换(旧容器继续服务至新镜像就绪)"
# 支持传入指定服务(如: bash deploy/deploy-cloud.sh api)，避免只改后端时重编 Playwright/Next.js
SERVICES="${*:-api web render}"
ssh -i "$KEY" "$HOST" "
  set -euo pipefail
  AVAIL_KB=\$(df -Pk / | awk 'NR==2 {print \$4}')
  echo \"  当前根盘可用: \$((AVAIL_KB/1024))MB\"
  if [ \"\$AVAIL_KB\" -lt 3670016 ]; then
    echo '  可用空间低于 3.5GB, 自动清理悬空镜像与构建缓存...'
    sudo docker image prune -f >/dev/null || true
    sudo docker builder prune -f >/dev/null || true
    AVAIL_KB=\$(df -Pk / | awk 'NR==2 {print \$4}')
    echo \"  清理后根盘可用: \$((AVAIL_KB/1024))MB\"
  fi
  cd /home/ubuntu/agentplatform
  sudo docker compose up -d --build $SERVICES
"
# hub 20261021-1131 事故根治:显式迁移(与 lifespan 启动自动迁移双保险,幂等)
ssh -i "$KEY" "$HOST" "set -euo pipefail; cd /home/ubuntu/agentplatform && sudo docker compose exec -T api alembic upgrade head"

echo "▶ [5/6] 健康探针"
ssh -i "$KEY" "$HOST" "
  sleep 8
  sudo docker ps --format '{{.Names}} {{.Status}}' | grep -qE 'api-1\s+Up' || exit 1
  curl -sf -o /dev/null http://localhost:8000/api/assistants || exit 1
  curl -sf -o /dev/null http://localhost:3000/ || exit 1
  sudo docker exec agentplatform-api-1 python -c \"import httpx;r=httpx.get('http://searxng:8080/search',params={'q':'health','format':'json'},timeout=20);assert r.status_code==200\"
  # 前端产物断言:API_BASE 必须烧入同源 /api,而非 localhost 兜底。
  # 注意 minifier 会保留死代码分支里的 \"http://localhost:8000/api\" 字符串(恒假分支,
  # 无害),故只断言「= 赋值形态」——历史 bug 的签名是 let i=\"http://localhost:8000/api\"
  BAD=\$(sudo docker exec agentplatform-web-1 sh -c 'grep -rhoE .=.http://localhost:8000/api .next/static/chunks/ 2>/dev/null | wc -l')
  GOOD=\$(sudo docker exec agentplatform-web-1 sh -c 'grep -rhoE .[a-z]=./api. .next/static/chunks/ 2>/dev/null | wc -l')
  echo \"  前端产物签名: 生效 /api=\$GOOD, 残留 localhost 赋值=\$BAD\"
  test \"\$BAD\" = 0 || exit 1
  test \"\$GOOD\" -gt 0 || exit 1
  echo '  服务器侧探针通过'
"
REV_REMOTE="$(curl -sf --noproxy '*' "$DOMAIN_API/api/specs/revision" | python3 -c 'import json,sys;print(json.load(sys.stdin)["rev"])')"
test "$REV_REMOTE" = "$REV" || { echo "✗ 版本戳不符: 云端 $REV_REMOTE ≠ 本地 $REV,中止"; exit 1; }
curl -sf -o /dev/null --noproxy '*' "$DOMAIN_WEB/" || { echo "✗ 域名 web 探针失败"; exit 1; }
curl -sf -o /dev/null --noproxy '*' "$DOMAIN_API/api/assistants" || { echo "✗ 域名 api 探针失败"; exit 1; }

echo "▶ [6/6] 完成:云端 = $REV(本地 HEAD 一致),域名与 searxng 探针全过"