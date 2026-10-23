/** User-facing explanations for retained import review and acceptance facts. */
const descriptions:Record<string,string>={
  REVIEW_QUOTES_INCOMPLETE:'本地复核时未取得完整的期权报价，无法完整计算本地净参考价及与云端的差异。',
  CONTRACT_QUALIFICATION_REQUIRED:'期权合约尚未完成本地精确匹配，需等待合约复核完成。',
  CONTRACT_BINDING_CHANGED:'期权合约的本地映射已变化，需重新完成精确复核后才能创建草案。',
  EXECUTION_TARGET_CHANGED:'当前账户或连接已变化，需核对绑定账户并更新本地复核。',
  IMPORT_REVIEW_EXPIRED:'本地复核已过期，需等待自动复核更新后再创建草案。',
  IMPORT_REVIEW_CHANGED:'本地复核结果已更新，需检查最新结果后再确认创建草案。',
  BUNDLE_EXPIRED:'组合包已超过有效期，无法再接受为新草案。',
  ORIGIN_HASH_CONFLICT:'该方案与本地已留存的组合定义不一致，需核对来源和版本。',
  ORIGIN_ALREADY_BOUND:'该方案已绑定到其他本地用户，无法在当前用户下创建草案。',
  DATA_ENTITLEMENT_DENIED:'当前账户未提供所需行情源的访问权限，无法取得复核报价。',
  OPTION_FEED_REQUIRED:'当前行情源尚未确定，无法读取期权复核报价。',
  OPTION_MARKET_TRANSPORT_UNAVAILABLE:'期权行情服务暂时无法连接，未能取得本地复核数据。',
  MARKET_DATA_UNAVAILABLE:'本地复核所需的市场数据暂不可用。',
  QUOTE_MISSING:'本地复核缺少所需的期权报价，无法完整计算参考价格。',
  QUOTE_STALE:'本地复核取得的报价已超过有效期，需要更新行情。',
  QUOTE_LEG_SKEW:'组合各腿报价的时刻差超过允许范围，需等待时间一致的报价。',
};
export function importReasonText(code:unknown):string {
  return Object.prototype.hasOwnProperty.call(descriptions,String(code))?descriptions[String(code)]:'本地复核遇到暂未识别的问题，具体原因需要进一步核查。';
}
