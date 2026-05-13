# 云平台部署与集成设计方案

## 1. 目标

本文定义以下服务的云端部署与集成方式：

1. `studio` 前后端
2. `agent` 前后端
3. `cloud 普通用户前端`
4. `cloud 后台管理前后端`
5. `官方展示站`

要求：

1. 产品边界清晰。
2. 统一认证、统一会话、统一入口。
3. 官方展示站与业务服务完全独立。
4. 所有产品域后端可以通过统一 `cloud gateway backend` 转发访问，类似本地主程序网关。

## 2. 服务拆分

### 2.1 官方展示站

- `official-site-frontend`
- 静态站或 SSR
- 与业务域完全隔离

职责：

- 产品展示
- 研究文章
- 产品入口跳转

不承担：

- 登录
- Studio/Agent 实际业务会话

### 2.2 Cloud 用户侧

- `cloud-frontend`
- `cloud-platform-backend`

职责：

- 登录
- 订阅
- 账单
- 产品入口
- 用户个人资料

### 2.3 Cloud 后台管理

- `cloud-admin-frontend`
- 复用 `cloud-platform-backend`

职责：

- 用户管理
- 订阅管理
- entitlement 管理
- Studio/Agent 平台级后台管理

### 2.4 Strategy Studio

- `frontend-studio`
- `strategy_studio_service`

职责：

- workspace / workflow / preset / package 管理
- SPEC 生成、发布、运行调试

### 2.5 Agents

- `frontend-agents`
- `agents_service`

职责：

- agent 编排
- 执行
- 运行记录

## 3. 统一访问方式

推荐采用统一云网关：

- `cloud-gateway-backend`

调用链：

1. 浏览器先访问统一域名
2. Gateway 验证 session / token
3. Gateway 根据路由转发到：
   - `cloud-platform-backend`
   - `strategy_studio_service`
   - `agents_service`

这样做的原因：

1. 统一认证
2. 统一 session 管理
3. 统一审计
4. 统一限流
5. 统一用户上下文注入

## 4. 域名结构

- `www.broyustudio.com`：官方展示站
- `ati-cloud.broyustudio.com`：ATI普通用户云前端
- `ati-cloud-admin.broyustudio.com`：ATI后台管理前端
- `ati-studio.broyustudio.com`：ATIStudio 前端
- `ati-cloud-admin.broyustudio.com/agents`：ATI后台管理前端的Agents页面
- `ati-cloud-gateway.broyustudio.com`：统一 Gateway

后端通过统一 Gateway 分发。

## 5. 路由转发建议

Gateway 路由前缀建议：

- `/cloud/*` -> `cloud-platform-backend`
- `/studio/*`、`/strategy-studio/*` -> `strategy_studio_service`
- `/agents/*` -> `agents_service`

统一注入：

- `X-Cloud-Tenant-Id`
- `X-Cloud-User-Id`
- `X-Cloud-Roles`
- `X-Cloud-Entitlements`
- `X-Request-Id`

## 6. 会话与认证

统一由 `cloud-platform-backend` 负责：

- 登录
- 登出
- token 刷新
- session 查询

`studio` 和 `agents` 后端只接收已认证请求，不自行管理主认证流程。

## 7. 部署单元

推荐最小部署单元：

### 7.1 Web Frontends

- `official-site-frontend`
- `cloud-frontend`
- `cloud-admin-frontend`
- `frontend-studio`
- `frontend-agents`

### 7.2 API Backends

- `cloud-gateway-backend`
- `cloud-platform-backend`
- `strategy_studio_service`
- `agents_service`

### 7.3 Shared Infra

- `mariadb`
- `redis`
- `object storage`
- `llm gateway`
- `async worker / queue`

## 8. Studio 云部署依赖

`strategy_studio_service` 在云端运行需要：

1. MariaDB
2. Redis
3. LLM 服务
4. parquet 数据目录或云对象存储
5. 统一 Gateway 注入用户上下文

但不依赖本地交易系统服务在线。

## 9. 集成原则

1. `official-site` 与业务平台完全解耦。
2. `cloud-platform-backend` 是账号、订阅、后台管理主控面。
3. `cloud-gateway-backend` 是统一入口。
4. `studio` 与 `agents` 只专注产品域。
5. 单用户 `guest` 模式只是过渡，不改变上述服务边界。

## 10. 当前实施建议

当前阶段先按以下顺序实施：

1. 固化 `guest/default-workspace` 单用户模型
2. 保持 `studio` 和 `agents` 为独立服务
3. 预留 Gateway 请求头上下文字段
4. 完成后台管理设计文档
5. 后续再接真实 `cloud-platform-backend`

## 11. 结论

云端 `Studio` 不应作为孤立站点继续生长，而应直接纳入统一云平台架构：官方站独立，普通用户前端与后台管理共享平台后端，`studio/agents` 通过统一 Gateway 访问并继承同一套认证、会话和权限体系。
