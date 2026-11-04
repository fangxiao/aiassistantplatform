# 设计 039 · CLI 浏览器授权通道

- 版本:v1.0 · 2026-10-30
- 需求:[019-cli-authorization](../requirements/019-cli-authorization.md)(D1-D3 已裁决)
- 状态:已确认直接进入实现(功能单一,免任务拆解阶段)

## 1. 总览

CLI 需登录命令(deploy 首期)在本地无有效令牌时,跳转平台 Web 授权页完成
「登录 + developer 角色校验 + 人工确认」三合一,换发 30 天 JWT。
授权码一次性、短时效、绑定 state,全程审计留痕。

## 2. 端点契约(API,挂在 auth_ext 路由 /api/auth/cli)

### POST /api/auth/cli/codes —— 授权确认签发码

- 鉴权:登录 + `require_developer`(层级含 admin)
- 入参:`{state: str(16-64), cli_label?: str}`;限频 10 次/分/用户
- 行为:生成 `ca_` + 48 位随机授权码,sha256 落库(cli_auth_codes),
  10 分钟有效;响应 `{code}` 仅展示一次
- 错误:未登录 401;非 developer 403 `{code:"not_developer"}`;
  账号禁用 403 `{code:"forbidden"}`(沿用 0010 分类)

### POST /api/auth/cli/token —— 换令牌

- 鉴权:无(凭码);限频 10 次/分/IP
- 入参:`{code, state}`;行为:码存在 + 未用 + 未过期 + state 匹配 +
  用户未禁用 → 标记已用,签发 30 天 JWT(与 /auth/login 同构)返回
  `{token, token_type:"bearer", expires_in:2592000}`
- 错误:码无效/已用/过期 → 400 `{code:"invalid_code"}`;state 不匹配 →
  400 `{code:"state_mismatch"}`;用户禁用 → 403

### GET /api/auth/me —— 既有端点,CLI 探测令牌有效性复用

## 3. 数据模型(alembic 迁移)

`cli_auth_codes`:
| 列 | 类型 | 说明 |
|---|---|---|
| id | uuid | PK |
| code_hash | text | sha256(code),唯一索引 |
| state | text | CLI 侧随机串,换码时校验 |
| user_id | uuid→users | 授权开发者 |
| cli_label | text 可空 | CLI 自报标识(hostname/版本) |
| expires_at | timestamptz | 签发+10min |
| used_at | timestamptz 可空 | 非空即作废 |
| created_ip | text | 审计 |

清理:过期行由既有 janitor 风格处理——本期读路径全量校验
expires_at/used_at,不依赖物理删除。

## 4. Web 授权页(`/auth/cli`,Next.js)

- query:`state`(必填)、`port`(回环端口,可空=手动模式)
- 未登录 → 跳 `/auth?next=<本页 URL>`(复用 013 登录通道)
- 已登录:`GET /auth/me` 判角色——developer/admin → 确认卡片
  (显示 CLI 标识、来源 IP、时间);user → 「需要开发者权限」终态页
- 确认 → `POST /cli/codes` → 成功:
  - 有 port → `window.location = http://127.0.0.1:{port}/callback?code&state`
  - 无 port → 大字展示授权码 + 提示贴回 CLI
- 失败(401/403/not_developer)→ 对应文案终态页(019-B4)

## 5. CLI 流程(agentplatform/cli/auth.py 新模块,deploy 首期接入)

```
ensure_authorized(target, web_url) -> token | None
 1. 现有 token 过 GET /auth/me → 直接复用
 2. state=token_urlsafe(24);127.0.0.1:0 起临时 HTTPServer(5min 超时)
 3. 打印并尝试 webbrowser.open(authorize_url)
    authorize_url = {web_url}/auth/cli?state=..&port=..
 4. 回环 /callback?code&state → 校验 state → POST /cli/token →
    写 ~/.agentplatform/config.json → 200 HTML「授权成功,可回 CLI」
 5. 超时/回环失败 → 降级:重打 URL(不带 port)+ stdin 收授权码 → 同 4
 6. 非 TTY → 报错提示用 PAT(019-C2 前不支持 CI)
```

web_url 推导:`--web-url` 显式 > 环境变量 > 启发式
(localhost:8000→3000;ai-api.X→ai-web.X;否则=target 并提示)。

## 6. 开放问题裁决(019 §6)

- Q1:`/auth/cli` 独立页(与 /auth 同层,不用弹层)
- Q2:回环端口 `127.0.0.1:0` 内核随机分配,URL 里带实际端口
- Q3:一期令牌仍为浏览器同形 JWT;PAT 统一命名留 C2
- Q4:确认页不重输密码(KISS)

## 7. 测试要点

- API:codes 签发(developer✓/user 403/禁用 403);token 换发 happy
  path;码复用 400;state 错配 400;过期 400
- CLI:state 生成与 URL 构建;配置写回;非 TTY 报错分支
- E2E(容器内可选):`deploy` 无令牌 → 模拟回环回调注入码 → 令牌落盘
