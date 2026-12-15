/** Page 0 (`#/`): public static product overview for guests and signed-in users. */

const PRODUCT_FACTS = [
  {
    value: "4 级",
    label: "精细角色权限",
    note: "所有者、管理员、分析员、查看者按公司租户严格隔离。",
  },
  {
    value: "0 次",
    label: "经营库写入",
    note: "只读业务数据库连接叠加 AST 语法树校验，杜绝误改经营数据。",
  },
  {
    value: "必附",
    label: "结论附带证据",
    note: "确认的事实关联 SQL 证据或文档引用；证据不足时标注部分完成或发起反问。",
  },
  {
    value: "全链路",
    label: "可审核可观测",
    note: "内置人工发布审核关口、公司任务指标追踪与平台只读观测。",
  },
] as const;

const CAPABILITIES = [
  {
    tag: "数据与文档协同",
    title: "双源证据交叉核验",
    body: "结合已启用契约快照的经营数据库与分级文档知识库，复杂经营问题同步给出数据事实、文档出处与分析局限。",
  },
  {
    tag: "契约与口径护栏",
    title: "代码级确定性校验",
    body: "所有查询必须通过表结构契约快照、只读 SQL 语法检查与数字引用核对，关键边界由确定性代码强制把守。",
  },
  {
    tag: "治理与可观测",
    title: "人工审核与全过程留痕",
    body: "支持按公司策略开启管理员发布审核，完整记录执行阶段、模型耗时成本与脱敏后的调用轨迹。",
  },
] as const;

const WORKFLOW_STEPS = [
  {
    num: "01",
    title: "选定范围与提问",
    body: "在已启用契约快照的数据源与授权文档范围内提出经营问题，支持多轮追问与条件延续。",
  },
  {
    num: "02",
    title: "规划与双源取证",
    body: "系统先完成执行规划与语义复核，按路由执行只读指标 SQL 查询或授权文档检索。",
  },
  {
    num: "03",
    title: "确定性校验与复核",
    body: "逐条核对报告中的数字、百分比口径与文档引用，证据不足时明确标注部分完成或发起补充反问。",
  },
  {
    num: "04",
    title: "人工把关与可观测",
    body: "按公司策略进入管理员审核关口，发布后的结果、耗时与成本指标全程可查可审计。",
  },
] as const;

const SECURITY_COMMITMENTS = [
  "游客仅可浏览本公开产品介绍页，不调用任何需要登录的公司或平台接口。",
  "多租户公司数据严格隔离；被驳回的报告草稿仅留给审核员，不向提问者展示。",
  "平台运维观测与公司经营观测分权管理，业务原文、提示词与数据行永不跨公司暴露。",
] as const;

export function PublicHomePage({ loggedIn }: { loggedIn: boolean }) {
  return (
    <main>
      <div className="v3-container">
        <section className="v3-hero-frame" aria-label="产品概览">
          <p className="v3-eyebrow">企业经营分析与治理平台</p>
          <h1 className="v3-hero-title v3-serif">
            让每一份经营洞察，
            <span className="v3-serif-em-light">有据可查</span>
          </h1>
          <p className="v3-hero-lead">
            连接企业只读经营数据库与内部文档知识库，从自动规划、契约校验到人工审核，每一步都留痕、可追溯、可复核。
          </p>
          <div className="v3-cta-row">
            {loggedIn ? (
              <a className="v3-btn-white" href="#/chat">
                <span>进入工作台</span>
                <span className="v3-btn-white-arrow" aria-hidden="true">
                  →
                </span>
              </a>
            ) : (
              <>
                <a className="v3-btn-white" href="#/login">
                  <span>登录工作台</span>
                  <span className="v3-btn-white-arrow" aria-hidden="true">
                    →
                  </span>
                </a>
                <a className="v3-glass-pill" href="#/register">
                  使用邀请码申请加入
                </a>
              </>
            )}
          </div>
        </section>
      </div>

      <section className="v3-section" aria-label="产品核心事实">
        <div className="v3-grid-4">
          {PRODUCT_FACTS.map((item) => (
            <article key={item.label} className="v3-card">
              <span className="v3-stat-value v3-serif v3-tabular">{item.value}</span>
              <span className="v3-stat-label">{item.label}</span>
              <p className="v3-stat-note">{item.note}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="v3-section" aria-label="核心能力">
        <p className="v3-eyebrow-dark">核心能力</p>
        <h2 className="v3-section-title v3-serif">
          面向企业团队的<span className="v3-serif-em">严谨分析工作台</span>
        </h2>
        <div className="v3-grid-3">
          {CAPABILITIES.map((cap) => (
            <article key={cap.title} className="v3-card">
              <span className="v3-tag">{cap.tag}</span>
              <h3 className="v3-serif">{cap.title}</h3>
              <p>{cap.body}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="v3-section" aria-label="工作流程">
        <p className="v3-eyebrow-dark">工作流程</p>
        <h2 className="v3-section-title v3-serif">
          四步完成一次<span className="v3-serif-em">可复核的经营分析</span>
        </h2>
        <div className="v3-grid-4">
          {WORKFLOW_STEPS.map((step) => (
            <article key={step.num} className="v3-card">
              <span className="v3-step-num v3-tabular">{step.num}</span>
              <h3 className="v3-serif">{step.title}</h3>
              <p>{step.body}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="v3-section" aria-label="安全承诺">
        <div className="v3-card">
          <p className="v3-eyebrow-dark">安全与合规边界</p>
          <h2 className="v3-section-title v3-serif">
            默认隔离，<span className="v3-serif-em">边界由代码强制执行</span>
          </h2>
          <div className="v3-grid-3">
            {SECURITY_COMMITMENTS.map((line, index) => (
              <p key={index} style={{ color: "var(--v3-ink)" }}>
                {line}
              </p>
            ))}
          </div>
          {!loggedIn && (
            <div className="v3-cta-row" style={{ marginTop: 28 }}>
              <a className="v3-btn-primary" href="#/login">
                登录工作台
              </a>
              <a className="v3-btn-secondary" href="#/register">
                使用邀请码申请加入
              </a>
            </div>
          )}
        </div>
      </section>
    </main>
  );
}
