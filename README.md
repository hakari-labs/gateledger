# gateledger

多段の LLM パイプラインに、合否と料金の受領記録を残す。サーバー不要。

![1 回の実行のレポート。上に合否・合計金額・やり直しの割合、その下に費用の内訳の棒、ステージごとの金額とゲートの合否の表](docs/report.svg)

実例 (設備保全エージェント・テスト 210 問) での実測は、評価が済んだら (週 4) ここに載せる。
いまの画像は `examples/diagnose.py` を偽物の LLM で回した物で、数字は実測ではない。

```bash
pip install -e .                 # PyPI への公開は v0.1.0 (週 4)
python examples/diagnose.py      # 最小のパイプラインを回し、docs/report.svg を出す
gateledger report --dir examples/runs --svg docs/report.svg --html docs/report.html
uv sync --extra dev && uv run pytest   # 開発の検査 (CI は ruff・mypy --strict・pytest を uv.lock の版で回す)
```

## 最小の例

鍵なしで動く完全な例は `examples/diagnose.py` (偽物の LLM で回す)。下は形だけを示す断片。

```python
from gateledger import Gate, Ledger, Pipeline, PriceTable, AnthropicProvider

pipe = Pipeline("diagnose", ledger=Ledger("runs/"), prices=PriceTable.bundled("2026-11"), llm=AnthropicProvider())


@pipe.stage("answer", model="claude-opus-5-5")  # 料金表に無いモデルはここでエラー
def answer(ctx, evidence):
    prompt = build_prompt(evidence, ctx.findings)  # repair の時は落ちたゲートの指摘が入る
    return parse(ctx.llm.complete([{"role": "user", "content": prompt}]).text)


pipe.gate("answer", Gate("quotes_exist", check=quotes_in_sources, on_fail="repair"))

result = pipe.run(evidence)  # result.output / result.verdicts / result.cost
```

## 決まり

| 決まり | 中身 |
|---|---|
| ゲートを飛ばす引数は無い | 通さずに進める時は `pipe.waive(ステージ, ゲート, 理由)` を書く。実行のたびに `waived` と理由が記録に残る |
| 落ちた時の扱いは省略できない | `block` (止める)・`repair` (指摘を渡して 1 回だけ直させ、残れば記録して進む)・`record` (記録だけ) |
| 料金表に無いモデルはエラー | ステージを足す時点で確かめる。応えたモデルが表に無い時は、金額を空にした記録を残してからエラーにする (0 円とは書かない) |
| 呼び出しごとに理由 | `initial` / `repair` / `rejudge` / `fallback`。理由別の金額が集計だけで出る |
| 頼んだモデルと応えたモデルの両方 | 金額は応えたモデルの単価で出す。食い違いはレポートに出る |
| 指紋 | ステージの入力と出力は、正規化した JSON の SHA-256 で記録する |

## 作らない物

既にある道具で足りる所は作らず、そちらに乗る。

| やりたい事 | 乗る先 | 理由 |
|---|---|---|
| トレースを画面で見る・ダッシュボード | Langfuse・Phoenix など (OpenTelemetry で渡す) | 画面は既に良い物がある |
| プロンプトの版の管理 | git | ファイルで足りる |
| プロンプトやモデルの総当たりの比べ・レッドチーム | promptfoo | 設定ファイルで回す型は既に完成している |
| RAG の指標の定義 | Ragas の定義を借りる | 指標の名前と定義は業界で通じる物を使う |
| pytest 形式の出力のテスト | DeepEval | CI の中のテストは既にある |
| 1 回の呼び出しの出力の型の検証と聞き直し | 構造化出力・Pydantic | SDK が持っている |

オーケストレーター (並列・途中からの再開・スケジュール) も作らない。`Pipeline` はステージを順に呼ぶだけで、既にあるオーケストレーターの中で呼ばれる側に留まる。

## 記録の形

正本は実行ごとに 1 つの JSONL (`runs/<run_id>.jsonl`)。1 行 1 件で、種類は `run_start` / `call` / `stage` / `gate` / `run_end`。

```json
{"type":"call","run_id":"20261127T091403512Z-7f3a","stage":"answer","attempt":2,"reason":"repair",
 "model_requested":"claude-opus-5-5","model_served":"claude-opus-5-5",
 "usage":{"input":2200,"output":1000,"cache_read":5000,"cache_write":0},"cost_usd":0.0298,"latency_ms":8120}
{"type":"gate","run_id":"20261127T091403512Z-7f3a","stage":"answer","gate":"quotes_exist","on_fail":"repair",
 "attempt":1,"artifact_fp":"sha256:9c1e…","verdict":"fail",
 "findings":[{"cause":"燃料フィルターの詰まり","quote":"Fuel filter clogged with water","reason":"出典に無い引用"}]}
```

## なぜこの形なのか (実運用で起きた事)

作者は、LLM を多段につないで長い制作物を毎日自動で作る仕組みを、約半年動かしている。決まりはそこで実際に起きた事から来ている。

| 実運用で起きた事 | そこから決めた事 |
|---|---|
| 点検を各パイプラインの起動スクリプトへ手で書き足していたら、写した先にしか付いて行かず、同じ日に 3 本のうち 1 本で抜けた | 点検は 1 つの入口に集める。呼び忘れられない形にする |
| 「任意で飛ばせる点検」は、いつか必ず飛ばされたままになった | 飛ばす引数は作らない。通さずに進める時は、点検 1 つずつ明示し、記録に必ず出す |
| 後戻りできない高い段 (数時間かかる処理) の後で、入力だけで分かる欠陥に気付いた | 「その点検に何が要るか」で置き場を決める。入力だけで分かる点検は、高い段の前に全部置く |
| 料金表に無いモデルが 0 円で記録され、費用が見えなくなった | 料金表に無いモデルはエラーにする |
| 採点役の提供元が上限に達し、採点がどのパイプラインでも落ちた | 採点役は順番を決めておき、「使えない」時だけ次へ落とす。中身の失敗 (JSON の崩れなど) では替えない |
| 既定のモデル名が別の提供元の口に渡って落ちた | 提供元はモデル名から決める。頼んだモデルが実際に受け付けられたかを、応答の側で確かめて記録する |
| 採点役が替わるたびに全件を採点し直すと、料金が跳ねた | 判定の鮮度は「中身と基準の版」で決め、モデルは記録だけにする |
| 流し直しのたびに同じ依頼文が送られていたが、なぜ送ったかが残っておらず、無駄が見つけられなかった | すべての呼び出しに理由 (初回・差し戻し・キャッシュの外れとその原因) を付ける |
| 段ごとに使うモデルを決める表と、費用を抑える設定への切り替えを運用している。替えた時に質が保たれたかは、別の記録を突き合わせて見ていた | ステージごとのモデルは設定で替えられるようにし、質と金額を同じ記録から同じ表に出す |

## いまの範囲 (v0.0.1・週 1)

入っている物: Stage・Ledger (JSONL)・料金表・機械的なゲート (`block` / `repair` / `record` / `waive`)・`gateledger report` (端末の表・SVG・HTML)・LLM の受け口 (偽物と Anthropic の SDK)。

まだ入っていない物: 採点役 (`Judge`) と判定の再利用・校正 (`calibrate`)・既にあるオーケストレーターの中で記録とゲートだけを使う `with ledger.stage(...)`・振り替えの前後を分けた記録 (理由 `fallback`。いまは応えたモデルの単価で合計を計算する近似)・SQLite の索引・`cost` と `watch` のコマンド・OpenTelemetry への出口。

## ライセンス

MIT
