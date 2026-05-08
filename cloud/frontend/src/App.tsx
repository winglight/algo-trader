const planCards = [
  {
    code: "starter",
    title: "Starter",
    description: "基础交易工作台，适合单机和基础 entitlement。",
    billing: "支持月付 / 年付，默认试用 7 天。",
  },
  {
    code: "pro",
    title: "Pro",
    description: "包含 audit、agents、simulation、strategy_studio。",
    billing: "支持月付 / 年付，年付有优惠。",
  },
];

const adminCapabilities = [
  "直接授权免支付",
  "延长 / 修改试用期",
  "修改 Plan 对应服务与容器白名单",
  "切换 Stripe test / live 账号",
  "查看支付、授权、账单与 Waiting List",
  "重发等待名单通知邮件",
];

const deploymentSteps = [
  "Cloudflare Workers 部署云端 API / Stripe Webhook / Queue Consumer",
  "Cloudflare Pages 部署用户门户和管理员后台",
  "D1 保存账号、订阅、环境、EULA、Waiting List、通知审计",
  "Queues + Email Service 发送 Waiting List / trial / expiry 邮件",
  "Stripe Checkout / Portal / Webhook 提供订阅计费",
];

export function App() {
  return (
    <main className="page">
      <section className="hero">
        <p className="eyebrow">ATI Cloud Platform</p>
        <h1>独立云端授权与订阅平台</h1>
        <p className="lead">
          该前端项目独立部署到 Cloudflare Pages，用于承载注册、EULA、Waiting List、试用/订阅、支付入口和管理员后台。
        </p>
      </section>

      <section className="grid">
        {planCards.map((plan) => (
          <article key={plan.code} className="card">
            <div className="cardLabel">{plan.code}</div>
            <h2>{plan.title}</h2>
            <p>{plan.description}</p>
            <p className="muted">{plan.billing}</p>
          </article>
        ))}
      </section>

      <section className="panel">
        <h2>管理员能力</h2>
        <ul>
          {adminCapabilities.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </section>

      <section className="panel">
        <h2>部署链路</h2>
        <ul>
          {deploymentSteps.map((item) => (
            <li key={item}>{item}</li>
          ))}
        </ul>
      </section>

      <section className="panel warning">
        <h2>EULA 关键约束</h2>
        <p>ATI 仅允许运行在 IB Paper 账号下，严禁接入 IB Live。系统中的任何策略、信号或交易流程仅用于教育和研究，不构成投资建议。</p>
      </section>
    </main>
  );
}

