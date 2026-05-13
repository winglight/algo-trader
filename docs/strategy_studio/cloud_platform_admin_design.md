# 云平台后台管理设计方案

## 1. 文档目标

本文定义云平台后台管理系统的职责边界、对象模型、权限模型和与 `Strategy Studio` 的集成方式。目标不是单独为 `Studio` 做一套孤立后台，而是为未来统一的 `Cloud Platform Admin` 提前固化方案。

核心原则：

1. `Strategy Studio` 的用户授权、订阅等级、权限管理必须并入统一云平台后台。
2. `Studio` 只负责策略工作台域模型，不独立维护账号、订阅和运营管理后台。
3. 当前未实现多用户时，系统固定使用 `guest` 用户与 `guest-default-workspace`；但数据模型必须为 SaaS 改造预留 `tenant / user / role / plan` 维度。

## 2. 平台拆分

云平台分为五个独立前端/产品面：

1. `studio frontend`
2. `agent frontend`
3. `cloud 用户前端`
4. `cloud 后台管理前端`
5. `官方展示站`

后台域分为三类：

1. `cloud gateway backend`
2. `cloud platform backend`
3. 各产品域后端

其中：

- `cloud gateway backend` 统一处理认证、会话、网关转发、审计入口。
- `cloud platform backend` 负责账号、组织、订阅、权限、账单、后台管理。
- `strategy_studio_service / agents_service` 等产品域后端只负责各自业务能力。

## 3. 对象关系

### 3.1 账号域

- `Tenant`
- `User`
- `Membership`
- `Role`
- `Permission`
- `SubscriptionPlan`
- `Subscription`
- `Entitlement`

### 3.2 Studio 域

- `Workspace`
- `Workflow`
- `Preset`
- `Package`
- `PackageVersion`
- `Deployment`

### 3.3 关系约束

1. 一个 `User` 在当前设计中只拥有一个 `Workspace`。
2. 一个 `Workspace` 可以包含多个 `Workflow`。
3. 一个 `Workspace` 可以导入/创建多个 `Preset`。
4. 一个 `Workflow` 可以反复生成多个 `PackageVersion`。
5. `Package` 是面向发布与导出的稳定对象，不等于 `Workspace`。
6. `Preset` 的目标是帮助用户重复生成或复制 `Workflow`，而不是直接替代 `Package`。

## 4. 当前阶段约束

当前阶段未实现真正的云账号体系，因此使用：

- `tenant_id = public-cloud`
- `user_id = guest`
- `workspace_id = guest-default-workspace`

约束：

1. 只能存在一个默认用户上下文。
2. 只能存在一个默认 workspace。
3. 所有 workflow / preset / package 都归属该 workspace。

这不是最终产品形态，只是 SaaS 前的单用户兼容层。

## 5. 后台管理职责

后台管理系统需要覆盖：

### 5.1 身份与租户

- 用户创建、禁用、恢复
- 组织/租户创建与归档
- 用户与组织关系管理
- 角色模板分配

### 5.2 订阅与权益

- 订阅计划管理
- 套餐特性配置
- 用户/租户订阅状态查看
- 限额、并发、可用产品开关

### 5.3 Studio 平台管理

- Studio 用户与 workspace 归属查看
- preset 审核、发布、下架
- package/version 发布记录查看
- deployment 运行审计查看
- 风险内容与 AI 审计记录查看

### 5.4 运营与支持

- 用户搜索
- 会话与登录状态管理
- 审计日志检索
- 产品访问入口控制

## 6. 权限模型

推荐四层：

1. `platform_super_admin`
2. `tenant_admin`
3. `product_editor`
4. `viewer`

其中 `Strategy Studio` 相关能力的最小权限分组：

- `studio.workspace.read`
- `studio.workflow.write`
- `studio.preset.install`
- `studio.package.publish`
- `studio.runtime.run`
- `studio.runtime.debug`

## 7. 与 Studio 的集成方式

`Strategy Studio` 不直接做用户登录与权限判断的最终裁决，而是：

1. 从 `cloud gateway backend` 接收已认证会话。
2. 从请求上下文读取：
   - `tenant_id`
   - `user_id`
   - `roles`
   - `entitlements`
3. 在 `Studio` 域内只做产品级权限检查。

当前单用户模式下，Gateway 可以直接注入默认上下文：

- `tenant_id=public-cloud`
- `user_id=guest`
- `roles=["platform_super_admin"]`

## 8. SaaS 演进计划

### Phase A

- 单用户 `guest` 模式
- 固定默认 workspace
- Studio 域先按 `ownerUserId / tenantId` 存储

### Phase B

- 引入统一云登录
- Gateway 注入真实用户上下文
- `Workspace` 按 `user_id` 归属隔离

### Phase C

- 引入订阅等级与 entitlement
- 控制：
  - 可创建 preset 数量
  - 可发布 package 数量
  - 可运行 simulation / agent / debug 次数

### Phase D

- 后台管理前端合并 `Studio` 的用户/内容/运行管理页面

## 9. 结论

`Strategy Studio` 不应继续按“本地工具页”演化。它在云端必须成为统一平台下的一个产品域，而账号、订阅、权限、运营和后台管理必须统一收拢到 `Cloud Platform Admin`。
