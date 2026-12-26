# Buggy demo

A small shop API with five mistakes.

```bash
pip install -e .                  # in the root of this repository
cd examples/buggy_app
aidbg up
aidbg run python app.py
```

In a second terminal:

| Mistake | Request |
|---|---|
| A user that does not exist is used | `curl -X POST localhost:8000/api/login -H 'Content-Type: application/json' -d '{"username":"ghost","password":"x"}'` |
| Too many connections at once | `for i in 1 2 3 4; do curl -X POST localhost:8000/api/reports/heavy & done` |
| An order is refunded twice | `curl -X POST localhost:8000/api/orders/ord_102/refund` |
| A slow query | `curl localhost:8000/api/analytics/summary` |
| Two transfers at the same time lose money | `for i in 1 2; do curl -X POST localhost:8000/api/wallet/transfer -H 'Content-Type: application/json' -d '{"from_user":"alice","to_user":"bob","amount":60}' & done` |

Then open <http://127.0.0.1:8765>, or use `aidbg incidents` and `aidbg explain ID`.

The last mistake raises no exception: the balance is simply wrong. aidbg records exceptions, so it cannot see this one.
