"""画面の再計算（web/cart_calc.js）がサーバーの計算（tools/cart_profit.py）と同じ結果になることを確かめる（Task C7）。

Node.js が無い PC では飛ばす。乱数は固定（毎回同じ入力）。
"""
from __future__ import annotations

import json
import random
import shutil
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from cart_profit import Settings, simulate  # noqa: E402

D = Decimal
NODE = shutil.which("node")
RUNNER = r"""
const fs = require("fs"), vm = require("vm");
const [, , script, input] = process.argv;
const context = {};
vm.createContext(context);
vm.runInContext(fs.readFileSync(script, "utf8"), context);
const cases = JSON.parse(fs.readFileSync(input, "utf8"));
const out = cases.map(c => context.CartCalc.recalc(c.row, c.rate, c.amount));
process.stdout.write(JSON.stringify(out));
"""


def num(value):
    if value is None:
        return None
    return int(value) if value == value.to_integral_value() else float(value)


def vectors():
    rng = random.Random(20261210)
    cases = []
    fixed = [
        # v2.0 の計算例（R = P、税 0）と C15・C17・C19 の境界
        (19500, 0, 18250, 0, 0, 0, 5, 300), (6000, 0, 5700, 0, 0, 0, 5, 300), (19500, 0, 18250, 0, 0, 0, 7, 300),
        (3980, 0, 3750, 0, 0, 0, 5, 300), (15500, 0, 15680, 0, 0, 0, 5, 300), (19883, 0, 16900, 0, "1988.3", 0, 5, 300),
        (19882, 0, 16900, 0, "1988.2", 0, 5, 300), (1000, 10, 600, 0, 0, 0, 5, 300),
    ]
    for price, tax, purchase, ship, fee, points, rate, amount in fixed:
        cases.append(dict(price=D(price), tax=D(tax), purchase=D(purchase), ship=D(ship), fee=D(str(fee)), points=D(points),
                          rate=D(rate), amount=D(amount), qty=5))
    for _ in range(400):
        price = D(rng.randint(300, 60000))
        purchase = (D(rng.randint(50, 50000)) * rng.randint(1, 6) / D(rng.choice(["0.95", "0.958"])))
        cases.append(dict(
            price=price,
            tax=D(rng.choice([0, 8, 10])),
            purchase=purchase,
            ship=D(rng.choice([0, 200, 500])),
            fee=(price * D(rng.choice(["0.08", "0.10", "0.104", "0.15"]))).quantize(D(1)),
            points=D(rng.choice([0, 0, 16, 143, rng.randint(0, 500)])),
            rate=D(rng.choice(["5", "7", "7.5", "0", "12.25"])),
            amount=D(rng.choice([300, 0, 500, 1000])),
            qty=rng.choice([5, 5, 5, 0]),
        ))
    return cases


@unittest.skipUnless(NODE, "Node.js が無い")
class CartCalcJs(unittest.TestCase):
    def test_same_as_python(self):
        cases = vectors()
        payload, expected = [], []
        for c in cases:
            settings = Settings(rate=c["rate"], amount=c["amount"])
            values = {"cart_price": c["price"], "tax_rate": c["tax"], "purchase": c["purchase"], "shipping": c["ship"],
                      "fee": c["fee"], "points": c["points"], "amazon_quantity": c["qty"], "buyable": True,
                      "own_price": c["price"] + 1}
            result = simulate(values, settings)
            row = {"cartPrice": num(c["price"]), "taxRate": num(c["tax"]), "purchase": float(c["purchase"]),
                   "shippingCost": num(c["ship"]), "fee": num(c["fee"]), "points": num(c["points"]),
                   "quantity": c["qty"], "reasons": [], "notes": result["notes"]}
            payload.append({"row": row, "rate": float(c["rate"]), "amount": int(c["amount"])})
            expected.append({k: (num(result[k]) if k != "judge" and k != "min_price" else result[k])
                             for k in ("sales", "profit", "rate", "required", "diff", "min_price", "judge")})
        tmp = ROOT / "output" / "test_cart_calc_js"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "input.json").write_text(json.dumps(payload), encoding="utf-8")
        (tmp / "runner.js").write_text(RUNNER, encoding="utf-8")
        done = subprocess.run([NODE, str(tmp / "runner.js"), str(ROOT / "web" / "cart_calc.js"), str(tmp / "input.json")],
                              capture_output=True, text=True, encoding="utf-8", check=True)
        got = json.loads(done.stdout)
        self.assertEqual(len(got), len(expected))
        for n, (g, e) in enumerate(zip(got, expected)):
            with self.subTest(n=n, case=payload[n]):
                self.assertEqual(g["judge"], e["judge"])
                self.assertEqual(g["profit"], e["profit"])
                self.assertEqual(g["rate"], e["rate"])
                self.assertEqual(g["required"], e["required"])
                self.assertEqual(g["diff"], e["diff"])
                self.assertEqual(g["minPrice"], e["min_price"])
                self.assertEqual(g["sales"], e["sales"])

    def test_missing_values_stay_unknown(self):
        row = {"cartPrice": 5000, "taxRate": 10, "purchase": None, "shippingCost": 500, "fee": 500, "points": 0,
               "quantity": 3, "reasons": ["原価"], "notes": []}
        tmp = ROOT / "output" / "test_cart_calc_js"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "input2.json").write_text(json.dumps([{"row": row, "rate": 1, "amount": 0}]), encoding="utf-8")
        (tmp / "runner.js").write_text(RUNNER, encoding="utf-8")
        done = subprocess.run([NODE, str(tmp / "runner.js"), str(ROOT / "web" / "cart_calc.js"), str(tmp / "input2.json")],
                              capture_output=True, text=True, encoding="utf-8", check=True)
        result = json.loads(done.stdout)[0]
        self.assertEqual(result["judge"], "判定不可")
        self.assertIsNone(result["profit"])


if __name__ == "__main__":
    unittest.main()
