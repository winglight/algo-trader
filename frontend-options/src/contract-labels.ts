/** Calendar DTE follows the option market's New York date. */
export function dte(expiry:unknown,now=new Date()):number|null {
  const today=new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'}).format(now);
  const value=Math.round((Date.parse(String(expiry)+'T00:00:00Z')-Date.parse(today+'T00:00:00Z'))/86400000);
  return Number.isFinite(value)?value:null;
}
export function optionLabel(contract:{underlying?:unknown;strike?:unknown;right?:unknown;expiry?:unknown},now=new Date()):string {
  return `${contract.underlying ?? '—'} ${contract.strike ?? '—'}${contract.right ?? ''} ${dte(contract.expiry,now) ?? '—'}DTE`;
}
