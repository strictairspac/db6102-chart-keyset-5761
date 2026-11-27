import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { resultTable } from "../components/common/table.js";
import { submit } from "../hooks/submit.js";
import { el } from "../utils/dom.js";
import { cell, download, time } from "../utils/format.js";

function reviewForm(id, saved) {
  const form = el("form", {id: "review-form"},
    field("复核意见", el("textarea", {name: "note", required: true, minlength: 3, maxlength: 500, rows: 3})),
    errorText(), el("button", {type: "submit"}, "签署复核"));
  submit(form, async values => saved(await api.submitReview(id, {note: values.get("note")})));
  return form;
}

function signature(review) {
  return el("div", {"data-testid": "reviewed", class: "signature"},
    el("strong", {}, `已签署 · ${review.actor}`), el("p", {}, review.note), el("time", {}, time(review.created_at)));
}

function migrationPanel() {
  const status = el("p", {"data-testid": "migration-status", role: "status"}, "可重复执行；已搬迁的证据页不会重复入库。");
  const button = el("button", {type: "button", "data-testid": "migrate-evidence", onclick: async () => {
    button.disabled = true;
    try {
      const report = await api.migrateEvidence(false);
      status.textContent = `搬迁完成：${report.migrated ?? 0} 单，待处理/不一致 ${report.mismatched ?? 0} 单。`;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }}, "搬迁旧单到证据页");
  return section("旧单搬迁", el("div", {class: "actions"}, button), status);
}

export async function evidencePage(config, user, route) {
  const runs = (await api.runs()).filter(item => item.status === "done");
  const run = route.id ? await api.run(route.id) : runs[0];
  if (!run?.result) return el("div", {class: "page"},
    pageHeading(config.modules[3], null), empty("成功执行一个批次后可以查看、签核和下载证据。"),
    el("a", {href: "#runs"}, config.modules[2]));

  const review = await api.review(run.id);
  const issue = errorText();
  async function downloadWhole() {
    const buttons = document.querySelectorAll("[data-download-evidence]");
    buttons.forEach(button => { button.disabled = true; });
    issue.textContent = "";
    try {
      await download(await api.export(run.id), `evidence-${run.id}.json`);
    } catch (error) {
      issue.textContent = error.message;
    } finally {
      buttons.forEach(button => { button.disabled = false; });
    }
  }
  const button = el("button", {type: "button", "data-download-evidence": "", onclick: downloadWhole}, "导出证据");
  const wholeButton = el("button", {type: "button", "data-download-evidence": "", onclick: downloadWhole}, "下载整单");
  const actions = el("div", {class: "actions", style: "display:flex;gap:.6rem;flex-wrap:wrap"}, button, wholeButton);
  const signing = el("div", {});
  signing.append(review ? signature(review) : user.role === "reviewer" ?
    reviewForm(run.id, data => signing.replaceChildren(signature(data))) : empty("待复核员签署。"));
  const options = el("select", {"aria-label": "选择已完成的批次", onchange: event => {
    location.hash = `evidence/${event.target.value}`;
  }}, runs.map(item => el("option", {value: item.id, selected: item.id === run.id}, `#${item.id} ${item.case_title}`)));
  return el("div", {class: "page evidence"},
    pageHeading(config.modules[3], run.case_title, actions),
    issue, options,
    el("p", {"data-testid": "evidence-page-storage", class: "muted"}, "复演证据按页保存；下载整单时按原勘误顺序合并，原校验码和签字保持不变。"),
    el("section", {class: "feature evidence-summary"}, el("div", {}, el("h2", {}, "批次判定"), el("p", {}, run.result.summary)),
      el("details", {}, el("summary", {}, "证据摘要"), el("code", {}, run.digest))),
    el("dl", {class: "metrics"}, Object.entries(run.result.metrics || {}).map(([label, value]) =>
      el("div", {}, el("dt", {}, label), el("dd", {}, cell(value))))),
    section("业务结果明细", run.result.rows?.length ? resultTable(run.result.rows) : empty("此批次无明细。")),
    section("复核签署", signing),
    user.role === "operator" ? migrationPanel() : null);
}
