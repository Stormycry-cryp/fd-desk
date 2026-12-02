(() => {
  if (options.action === "reload") {
    window.__fdAccountsReloading = true;
    location.reload();
    return JSON.stringify({reloading:true});
  }
  if (window.__fdAccountsReloading) return JSON.stringify(null);
  const text = node => (node?.innerText || "").trim();
  const visible = node => Boolean(node?.getClientRects().length);
  const table = document.querySelector("table.fd-customer-points-table");
  const card = table?.closest(".fd-card");
  if (!card || document.readyState !== "complete" || card.querySelector('.ant-spin-spinning,[aria-busy="true"]')) return JSON.stringify(null);
  const group = card.querySelector(".fd-pagi-btns");
  const active = [...group.querySelectorAll("button.active")].filter(visible);
  const navigation = [...group.querySelectorAll("button.fd-pagi-nav")].filter(visible);
  const number = Number(text(active[0]));
  if (active.length !== 1 || navigation.length !== 2 || !Number.isSafeInteger(number) || number < 1) throw new Error("账户分页结构发生变化");
  const [previous, next] = navigation;
  if (options.action === "navigate") {
    const control = options.direction === "next" ? next : previous;
    if (number !== options.number || control.disabled) throw new Error("账户页码或分页按钮不一致");
    control.click();
    return JSON.stringify({clicked:true});
  }
  const labels = [...card.querySelectorAll("div,span,p")].filter(node => !node.childElementCount && !table.contains(node) && visible(node))
    .map(text).filter(value => /^共\s*[\d,]+\s*条(?:记录)?$/.test(value));
  if (labels.length !== 1) throw new Error("无法确认账户独立总数");
  const total = Number(labels[0].match(/[\d,]+/)[0].replaceAll(",", ""));
  const columns = {name:"企业名称", phone:"超管手机号", sales:"销售名称", afterSales:"售后名称", total:"总点数",
    used7d:"过去7日消耗点数", usedYesterday:"昨日消耗点数", remaining:"剩余点数"};
  const headers = [...table.querySelectorAll("thead th")].map(text);
  const indexes = Object.entries(columns).map(([key, title]) => [key, headers.indexOf(title)]);
  if (indexes.some(([, index]) => index < 0) || new Set(headers).size !== headers.length) throw new Error("账户表头发生变化");
  const rows = [...table.querySelectorAll("tbody > tr")].filter(visible).map(row => {
    if (row.cells.length !== headers.length) throw new Error("账户表格列结构发生变化");
    return Object.fromEntries(indexes.map(([key, index]) => [key, text(row.cells[index])]));
  });
  return JSON.stringify({number, total, rows, previousDisabled:previous.disabled, nextDisabled:next.disabled});
})()
