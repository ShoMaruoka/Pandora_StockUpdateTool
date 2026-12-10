// カート喪失・利益判定の画面での再計算（最低利益率・最低利益額を変えたときの試算）。
// サーバーの tools/cart_profit.py と同じ式・同じ判定の順番。tests/test_cart_calc_js.py で同じ結果になることを確かめる。
// 不明な値（null）を 0 にしない。必須の値が欠けている行（reasons あり）は、設定を変えても判定不可のまま。
"use strict";
(function (root) {
  const EPS = 1e-9; // 浮動小数の誤差で境界（等号）の判定が変わらないように
  const JUDGE_ORDER = ["変更可", "補充優先", "見送り", "赤字", "判定不可"];

  function exclude(price, tax) { return price / (1 + tax / 100); }

  function passes(price, fixed, feeRate, tax, rate, amount) {
    const sales = exclude(price, tax);
    if (sales <= 0) return false;
    const profit = sales - feeRate * price - fixed;
    return profit >= amount - EPS && profit >= sales * rate / 100 - EPS;
  }

  function minPrice(fixed, feeRate, tax, rate, amount) {
    const unit = 1 / (1 + tax / 100);
    const byRate = unit - feeRate - rate / 100 * unit;
    const byAmount = unit - feeRate;
    if (byRate <= 0 || byAmount <= 0) return null;
    let price = Math.max(1, Math.ceil(Math.max(fixed / byRate, (fixed + amount) / byAmount) - EPS));
    let ok = false;
    for (let i = 0; i < 5; i++) {
      if (passes(price, fixed, feeRate, tax, rate, amount)) { ok = true; break; }
      price += 1;
    }
    if (!ok) return null;
    while (price > 1 && passes(price - 1, fixed, feeRate, tax, rate, amount)) price -= 1;
    return price;
  }

  function roundYen(v) { return v === null ? null : Math.sign(v) * Math.round(Math.abs(v)); }
  function roundRate(v) { return v === null ? null : Math.sign(v) * Math.round(Math.abs(v) * 100 + EPS) / 100; }

  // row はサーバーの配信 JSON の cart.rows の 1 行。rate（%）と amount（円）で計算し直した値を返す。
  function recalc(row, rate, amount) {
    const reasons = row.reasons || [];
    const notes = row.notes || [];
    const restock = row.quantity === 0 || notes.includes("出品状態確認");
    const out = { sales: null, profit: null, rate: null, required: null, diff: null, minPrice: null, judge: "判定不可" };
    const ready = [row.cartPrice, row.taxRate, row.purchase, row.shippingCost, row.fee, row.points].every(v => v !== null && v !== undefined);
    let exact = null;
    if (ready) {
      const tax = row.taxRate;
      const sales = exclude(row.cartPrice, tax);
      if (sales > 0) {
        const points = row.points / (1 + tax / 100);
        const fixed = row.purchase + row.shippingCost + points;
        const profit = sales - fixed - row.fee;
        const required = Math.max(sales * rate / 100, amount);
        exact = { profit, rate: profit / sales * 100 };
        out.sales = roundYen(sales);
        out.profit = roundYen(profit);
        out.rate = roundRate(exact.rate);
        out.required = roundYen(required);
        out.diff = roundYen(profit - required);
        out.minPrice = minPrice(fixed, row.fee / row.cartPrice, tax, rate, amount);
      }
    }
    if (reasons.length || !exact) out.judge = "判定不可";
    else if (restock) out.judge = "補充優先";
    else if (exact.profit < -EPS) out.judge = "赤字";
    else if (exact.profit >= amount - EPS && exact.rate >= rate - EPS) out.judge = "変更可";
    else out.judge = "見送り";
    return out;
  }

  // 0 ≦ 利益率 < 100（小数可）、利益額は 0 以上の整数。だめなら理由を返す。
  function checkSettings(rate, amount) {
    if (!Number.isFinite(rate) || rate < 0 || rate >= 100) return "最低利益率は 0 以上 100 未満で入力してください。";
    if (!Number.isFinite(amount) || amount < 0 || !Number.isInteger(amount)) return "最低利益額は 0 以上の整数（円）で入力してください。";
    return "";
  }

  root.CartCalc = { recalc, minPrice, passes, checkSettings, JUDGE_ORDER };
})(typeof window !== "undefined" ? window : globalThis);
