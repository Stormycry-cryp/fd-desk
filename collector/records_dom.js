(() => {
  const {action, start, end, scope} = options;
  const text = element => (element?.innerText || "").trim();
  const visible = element => Boolean(element?.getClientRects().length);
  const page = document.querySelector(".fd-records-page");
  const require = (value, message) => { if (!value) throw new Error(message); };
  const find = (root, selector, label) => [...root.querySelectorAll(selector)].find(node => visible(node) && text(node) === label);
  const pause = () => new Promise(resolve => { window.__fdCollectorTick = resolve; });
  require(page && location.pathname === "/fd-plus/generation-records", "未打开生成记录页面");
  const range = () => [...page.querySelectorAll(".ant-calendar-range-picker-input")].map(node => node.value);
  const labels = () => [...page.querySelectorAll(".fd-filter button.fd-msel-trigger, .fd-filter button.fd-cascade-trigger")].filter(visible).map(text);
  const expected = ["在约状态（2）", "下载", "生成状态", "生成耗时", "生成类型", "模型", `已选 ${scope.scene_selection_ui.length} 项`, "备注", "企业简称", "对应销售", "对应售后"];
  const assertScope = () => {
    require(JSON.stringify(labels()) === JSON.stringify(expected), "页面筛选项与配置不一致");
    require([...page.querySelectorAll('input[placeholder^="搜索"]')].every(node => !node.value), "搜索框内容发生变化");
  };
  const assertRange = () => require(JSON.stringify(range()) === JSON.stringify([start, end]), "页面日期范围不一致");
  const query = page.querySelector(".fd-filter-acts .fd-btn-pri");
  const modal = () => page.querySelector(".fd-export-modal");
  const errors = () => [...document.querySelectorAll(".ant-message-error,.ant-notification-notice-error")].filter(visible);
  const exportStatus = () => ({open: visible(modal()), busy: Boolean(modal()?.querySelector(".fd-export-modal-foot .fd-btn-pri")?.disabled),
    failed: errors().length > 0, failedAttempt: window.__fdExportFailure ?? null});
  if (action === "state") {
    const tick = window.__fdCollectorTick;
    window.__fdCollectorTick = null;
    tick?.();
    return JSON.stringify(window.__fdCollectorState ?? null);
  }
  if (action === "exportStatus") return JSON.stringify(exportStatus());
  if (action === "closeFailedExport") {
    const dialog = modal();
    if (visible(dialog)) {
      require(window.__fdExportFailure === options.startedMs && !exportStatus().busy, "无法确认当前弹窗属于失败的导出");
      const cancel = find(dialog, ".fd-export-modal-foot button", "取消");
      require(cancel, "未找到导出取消按钮");
      cancel.click();
    }
    return JSON.stringify({closed: !visible(modal())});
  }

  const run = async () => {
    if (action === "filters") {
      const trigger = [...page.querySelectorAll("button.fd-filter-multi-trigger")].find(node => text(node).startsWith("在约状态"));
      require(trigger, "未找到在约状态控件");
      const container = trigger.closest(".fd-filter-multi-select");
      const customerOptions = () => [...container.querySelectorAll("button.fd-filter-multi-opt")].filter(visible);
      if (!customerOptions().length) { trigger.click(); await pause(); }
      require(scope.customer_filter_ui.every(name => find(container, "button.fd-filter-multi-opt", name)), "在约状态选项发生变化");
      for (const option of customerOptions()) {
        const selected = scope.customer_filter_ui.includes(text(option));
        if (option.getAttribute("aria-pressed") !== String(selected)) { option.click(); await pause(); }
      }
      const customers = customerOptions().filter(node => node.getAttribute("aria-pressed") === "true").map(text);
      require(customers.length === scope.customer_filter_ui.length && customers.every(name => scope.customer_filter_ui.includes(name)), "客户筛选未生效");
      document.body.click();
      const scene = page.querySelector(".fd-ssel:not(.fd-enterprise-ssel)");
      require(scene, "未找到生成场景控件");
      if (![...scene.querySelectorAll("button.fd-scene-row")].some(visible)) {
        scene.querySelector("button.fd-ssel-trigger").click(); await pause();
      }
      const matched = [];
      for (const category of [...scene.querySelectorAll("button.fd-scene-row")].filter(visible)) {
        category.click(); await pause();
        require(category.classList.contains("fd-scene-row-active"), "无法切换生成场景分类");
        const choices = () => [...scene.querySelectorAll("label.fd-cascade-opt")].filter(visible);
        for (const node of choices()) {
          require(node.querySelector(".fd-chk"), "生成场景选项发生变化");
          if (Boolean(node.querySelector(".fd-chk-on")) !== scope.scene_selection_ui.includes(text(node))) { node.click(); await pause(); }
        }
        matched.push(...choices().filter(node => node.querySelector(".fd-chk-on")).map(text));
      }
      require(JSON.stringify(matched.sort()) === JSON.stringify([...scope.scene_selection_ui].sort()), "场景筛选未生效");
      const confirm = find(scene, "button", "确定");
      require(confirm, "未找到场景确认按钮");
      confirm.click(); await pause();
      assertScope();
      return {customers, scenes: matched, labels: labels()};
    }
    if (action === "query") {
      assertScope();
      if (JSON.stringify(range()) !== JSON.stringify([start, end])) {
        page.querySelector('.ant-calendar-range-picker-input[placeholder="开始时间"]').click(); await pause();
        const picker = document.querySelector(".ant-calendar-range");
        for (const [name, value] of [["开始时间", start], ["结束时间", end]]) {
          const input = picker?.querySelector(`input.ant-calendar-input[placeholder="${name}"]`);
          require(visible(input) && !input.readOnly, "日期选择器发生变化");
          input.focus();
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
          input.dispatchEvent(new Event("input", {bubbles:true}));
          input.dispatchEvent(new Event("change", {bubbles:true}));
          await pause(); input.blur(); await pause();
        }
        const confirm = picker.querySelector(".ant-calendar-ok-btn");
        require(visible(confirm) && !confirm.className.includes("disabled"), "日期确认按钮不可用");
        confirm.click(); await pause();
      }
      assertRange();
      const busy = () => Boolean(page.querySelector(".ant-spin-spinning") || query.disabled || query.classList.contains("fd-btn-loading"));
      for (let index = 0; index < 150 && busy(); index++) await pause();
      require(query && !busy() && /^查\s*询$/.test(text(query)), "查询按钮不可用");
      let observedBusy = false;
      const observe = () => { observedBusy ||= busy(); };
      const observer = new MutationObserver(observe);
      observer.observe(page, {subtree:true, childList:true, attributes:true});
      const queriedAt = Date.now();
      const priorErrors = new Set(errors());
      try {
        query.click(); observe();
        for (let index = 0; index < 400 && (!observedBusy || busy()); index++) await pause();
        require(observedBusy && !busy() && !errors().some(node => !priorErrors.has(node)), "无法确认本次查询完成");
        const totals = [...page.querySelectorAll("div,span,p")].filter(node => !node.childElementCount && visible(node))
          .map(text).filter(value => /^共\s*[\d,]+\s*条记录$/.test(value));
        const empty = page.querySelector(".ant-table-empty");
        const emptyConfirmed = visible(empty) && !empty.querySelector("tbody tr") && text(empty).includes("暂无数据，请调整筛选条件后重试");
        require(totals.length === 1 || (totals.length === 0 && emptyConfirmed), "无法读取独立页面总数");
        const count = emptyConfirmed && !totals.length ? 0 : Number(totals[0].match(/[\d,]+/)[0].replaceAll(",", ""));
        const rowTimes = [...page.querySelectorAll("tbody td")].filter(visible).map(text).filter(value => /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$/.test(value));
        require(rowTimes.every(value => start <= value && value <= end), "页面结果时间超出查询范围");
        assertRange(); assertScope();
        return {start, end, count, queriedAt, ...(count === 0 ? {emptyConfirmed} : {})};
      } finally { observer.disconnect(); }
    }
    throw new Error("未知采集操作");
  };
  if (action === "prepareExport") {
    assertScope(); assertRange();
    require(window.__fdCollectorState?.result?.queriedAt === options.queriedAt && options.queriedAt > 0, "缺少本次查询证据");
    require(!visible(modal()), "已有导出弹窗等待处理");
    const trigger = page.querySelector(".fd-filter-acts .fd-btn-export");
    require(visible(trigger) && !trigger.disabled, "导出按钮不可用");
    trigger.click();
    return JSON.stringify({opened:true});
  }
  if (action === "submit") {
    assertScope(); assertRange();
    const dialog = modal();
    const submit = dialog?.querySelector(".fd-export-modal-foot .fd-btn-pri");
    require(visible(submit) && !submit.disabled && text(submit) === "导出报表", "导出确认按钮不可用");
    require(text(dialog.querySelector(".fd-export-form-item button.fd-ssel-trigger")) === "全部", "导出数量必须为全部");
    const startedMs = Date.now();
    const priorErrors = new Set(errors());
    window.__fdExportObserver?.disconnect();
    window.__fdExportFailure = null;
    const observer = new MutationObserver(() => {
      if (!visible(dialog)) observer.disconnect();
      else if (errors().some(node => !priorErrors.has(node))) window.__fdExportFailure = startedMs;
    });
    window.__fdExportObserver = observer;
    observer.observe(document.body, {subtree:true, childList:true, attributes:true});
    submit.click();
    return JSON.stringify({startedMs});
  }
  window.__fdCollectorState = {running:true};
  run().then(result => { window.__fdCollectorState = {result}; }, error => { window.__fdCollectorState = {error:error.message}; });
  return JSON.stringify({running:true});
})()
