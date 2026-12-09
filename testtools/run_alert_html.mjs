// 現行 HTML（docs/卸在庫_緊急発注チェックツール.html）の JavaScript を、そのまま Node で動かして CSV を出す。
// 画面の代わりに最小の偽 DOM を渡し、「発注候補を算出」と 3 つの CSV ボタンを押したのと同じ動きをさせる。
// Python 版（tools/wholesale_alert.py）との突合せ用。HTML のコードは書き換えない。
//
// node testtools/run_alert_html.mjs <html> <定番在庫> <注文> <出力フォルダ> <在庫取得日> <集計終了日> [日数 目標 横浜%]
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";

const [htmlPath, stockPath, ordersPath, outDir, stockDate, end, days = "7", target = "7", share = "50"] = process.argv.slice(2);
if (!end) {
  console.error("使い方: node run_alert_html.mjs <html> <定番在庫> <注文> <出力フォルダ> <在庫取得日> <集計終了日> [日数 目標 横浜%]");
  process.exit(2);
}

const html = fs.readFileSync(htmlPath, "utf8");
const script = html.slice(html.indexOf("<script>") + "<script>".length, html.lastIndexOf("</script>"));

class FakeElement {
  constructor(id = "") {
    this.id = id;
    this.value = "";
    this.files = [];
    this.textContent = "";
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.children = [];
    this.listeners = {};
  }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute() {}
  click() {}
  remove() {}
}
const elements = new Map();
const document = {
  getElementById(id) { if (!elements.has(id)) elements.set(id, new FakeElement(id)); return elements.get(id); },
  createElement() { return new FakeElement(); },
  body: new FakeElement("body"),
};
const saved = [];
const context = vm.createContext({
  document, console, TextDecoder, DataView, ArrayBuffer, Uint8Array, Intl, Date, Map, Set, Promise, Error, Number, String, Math, JSON, Array, Object, isNaN, setTimeout,
  window: { print() {} },
  Blob: class {}, URL: { createObjectURL() { return ""; }, revokeObjectURL() {} },
});
vm.runInContext(script, context, { filename: htmlPath });
// CSV の保存だけ横取りして、HTML の csv() で作った文字列をファイルに書く
context.saveCsv = (name, rows) => saved.push({ name, text: context.csv(rows) });

const file = (p) => ({ name: path.basename(p), arrayBuffer: async () => { const b = fs.readFileSync(p); return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength); } });
const el = (id) => document.getElementById(id);
el("stock").files = [file(stockPath)];
el("orders").files = [file(ordersPath)];
el("stockDate").value = stockDate;
el("end").value = end;
el("days").value = days;
el("target").value = target;
el("yokoShare").value = share;

for (const fn of el("run").listeners.click) await fn();
console.log(el("msg").textContent);
for (const id of ["zeros", "urgentCount", "regionalCount", "total", "unmatchedCount"]) console.log(id, el(id).textContent);
for (const id of ["downloadSimple", "download", "downloadUnknown"]) for (const fn of el(id).listeners.click) fn();

fs.mkdirSync(outDir, { recursive: true });
for (const { name, text } of saved) {
  fs.writeFileSync(path.join(outDir, name), text, "utf8");
  console.log(path.join(outDir, name));
}
