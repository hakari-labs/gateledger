# gateledger

[English](README.md) | 日本語

多段の LLM パイプラインに、合否と料金の受領記録を残す。サーバー不要で、記録は JSONL のファイルだけ。

検索・回答・点検・やり直しのように段が 2 つ以上ある LLM のパイプラインを動かしていて、「この出力はどの点検を通ったのか」「やり直しにいくら払ったのか」「止めた採点役に、止める資格はあったのか」を後から答える必要がある人のための道具。

| 困り事 | gateledger がする事 |
|---|---|
| 引数で飛ばせる点検は、いつか飛ばされたままになる。どの出力がその点検を通っていないのかも、後からは分からない | 点検は、落ちた時の扱い (`block`・`repair`・`record`) を必ず決めるゲートにする。飛ばす引数は無い。通さずに進める時は `waive(ステージ, ゲート, 理由)` を書き、実行のたびに記録に残る |
| やり直しと採点し直しにも料金を払っているのに、合計に埋もれて見えない | LLM の呼び出しを 1 件ずつ、理由 (`initial`・`repair`・`rejudge`) と料金表の単価つきで記録する。やり直しに払った金額は足し算で出る。料金表に無いモデルはエラーにし、0 円とは書かない |
| LLM の採点役が、人とどれだけ一致するかを測らないまま出力を止めている。上限や障害の後は、頼んだのと別のモデルが判定している事もある | 頼んだモデルと応えたモデルを両方記録する。採点役の判定で止めるのは、人のラベルで校正してあり (Cohen の κ が 0.6 以上・100 件以上)、頼んだモデルが応えた時だけ。それ以外の判定は参考として残す |

![1 回の実行のレポート。上に合否・合計金額・やり直しの割合、その下に費用の内訳の棒、ステージごとの金額とゲートの合否の表](https://raw.githubusercontent.com/hakari-labs/gateledger/main/docs/report.svg)

1 回の実行を `gateledger report` で描いた物。画像は `examples/diagnose.py` を偽物の LLM で回した物で、数字は実測ではない。

```bash
pip install gateledger
```

## 最小の例

このまま動く。応答は偽物の LLM が返すので、API の鍵は要らない。本物を呼ぶ時は `llm` に `AnthropicProvider()` を渡す。

```python
import json

from gateledger import FakeProvider, FakeReply, Gate, Ledger, Pipeline, PriceTable, Usage
from gateledger.report import render_text, summarize

SOURCE = "Probable cause: fuel filter clogged. Drain water and replace the element."
replies = [  # 1 回目は出典に無い引用、2 回目で直る
    FakeReply('{"cause": "clogged fuel filter", "quote": "filter full of water"}', Usage(input=900, output=60)),
    FakeReply('{"cause": "clogged fuel filter", "quote": "fuel filter clogged"}', Usage(input=1_000, output=60)),
]
llm = FakeProvider(replies)
pipe = Pipeline("diagnose", ledger=Ledger("runs"), prices=PriceTable.bundled("2026-11"), llm=llm)


@pipe.stage("answer", model="claude-opus-5-5")  # 料金表に無いモデルは、実行の時でなくここでエラー
def answer(ctx, question):
    fix = f"\nFix: {ctx.findings}" if ctx.findings else ""  # やり直しの時は、落ちたゲートの指摘が入る
    return json.loads(ctx.llm.complete([{"role": "user", "content": question + fix}]).text)


def quote_in_source(out, _input):  # 機械的な点検。空の list なら合格
    return [] if out["quote"] in SOURCE else [f"quote not in source: {out['quote']}"]


pipe.gate("answer", Gate("quote_exists", check=quote_in_source, on_fail="repair"))
result = pipe.run("Engine cranks but will not start. Why?")
print(result.output, f"${result.cost:.4f}")
print(render_text(summarize(pipe.ledger.read(result.run_id))))  # ステージ・ゲート・金額の表
```

実行は `runs/<run_id>.jsonl` に残る。呼び出し 2 件 (`initial`・`repair`)、落ちたゲートと通ったゲート、それぞれの金額が入る。
`gateledger report --dir runs --svg report.svg --html report.html` で、最新の実行を上の画像の形に描く。
採点役・免除したゲート・頼んだモデルと応えたモデルの食い違いまで入れた長い例は [`examples/diagnose.py`](examples/diagnose.py)。

## 本物のパイプラインで分かった事

例にしたアプリ [maint-agent](https://github.com/hakari-labs/maint-agent) は、公開の整備マニュアル 18 冊から、設備の故障の原因を頁と引用文つきで答える。テスト用の問いで 1 回だけ測った (192 問・95% ブートストラップ区間)。答えの質に置いた目標 2 つには、どちらも届かなかった。下の数字は全部、台帳の記録から出した。

| 測った物 | 結果 | 目標 |
|---|---|---|
| 引用のでっち上げ (文字列の照合のゲートの前) | 1.9% [0.9, 3.0]。落ちた 18 回答は 1 回の直しで全部戻った | 置かずに測った |
| 答えの無い問いへの誤答 | 16.3% [6.1, 26.5] | 10% 以下・**届かず** |
| 支えの無い主張 (採点役による推定) | 69.0% [64.3, 73.4] | 5% 以下・**届かず** |
| 1 問の費用 | $0.174 [0.160, 0.188] (Bedrock の定価) | 測って出した |
| やり直しに使った費用の割合 | 5.7% [3.2, 8.4] | 測って出した |

テスト用の問いの確認は人でなく 2 つの LLM の合議で、元の 202 問のうち合議が引っかかりを付けた 10 問は流していない。

| 採点役の一致 (ラベル 150 件・開発用) | Cohen の κ [95% 区間・問いの単位で引き直し] |
|---|---|
| 採点役の判定を見ずにラベルを付けた別のモデル 1 つ (Fable 5.2・人ではない) | 0.37 [0.22, 0.53] |
| 前の 2 つのモデルの合議 (係の片方は採点役と同じモデル) | 0.85 [0.75, 0.93] |
| 人 | 測っていない |

採点役に止める権限は無い。ラベルが人の物でなく、別のモデルのラベルとの κ も線 0.6 に届かない。最初の合議は数字の線を 2 つとも超えていて、採点役を参考に留めたのは「モデルが付けたラベルでは止める権限を与えない」という決まりだった。このため 69.0% は、採点役の基準の読みでの率になる。開発用の 150 件の主張では、採点役の不合格は 68%・別のモデルは 34% で、人のラベルが無いのでどちらの読みが正しいかは分からない。どちらでも目標 5% には届かなかった。

- [評価レポート](https://github.com/hakari-labs/maint-agent/blob/main/eval/test_report.md)
- [デモ: 録った 30 回の実行を再生・LLM は呼ばない](https://hakari-labs.github.io/maint-agent/)
- 記事 (Zenn): [設備保全マニュアルを引く AI (RAG) の間違いを 4 つに分けて測った](https://zenn.dev/hakari_labs/articles/maintenance-rag-hallucination-4types) · [LLM の答えを別の LLM に採点させ、不合格なら止めてよいか](https://zenn.dev/hakari_labs/articles/llm-judge-authority-receipts) · [LLM の請求のうち、やり直しに払ったのはいくらか](https://zenn.dev/hakari_labs/articles/llm-cost-receipts-drift-watch)

## 決まり

| 決まり | 中身 |
|---|---|
| ゲートを飛ばす引数は無い | 通さずに進める時は `pipe.waive(ステージ, ゲート, 理由)` を書く。実行のたびに `waived` と理由が記録に残る |
| 落ちた時の扱いは省略できない | `block` (止める)・`repair` (指摘を渡して 1 回だけ直させ、残れば記録して進む)・`record` (記録だけ) |
| 料金表に無いモデルはエラー | ステージを足す時点で確かめる。応えたモデルが表に無い時は、金額を空にした記録を残してからエラーにする (0 円とは書かない) |
| 呼び出しごとに理由 | `initial` / `repair` / `rejudge`。理由別の金額が集計だけで出る (`fallback` は名前だけあり、まだ書かない) |
| 頼んだモデルと応えたモデルの両方 | 金額は応えたモデルの単価で出す。食い違いはレポートに出る。振り替えの前後のモデルは LiteLLM や Inspect AI も記録する。gateledger が足すのは、応えたモデルで採点役の判定に止める権限があるかを決める事 (次の節) |
| 指紋 | ステージの入力と出力は、正規化した JSON の SHA-256 で記録する |
| 機械的な点検が先 | 同じステージのゲートは、足した順にかかわらず機械的な点検を先に、採点役を後に掛ける。安い点検で止まった物に採点の料金を払わない |
| 判定の再利用 | 鍵は「採点役に見せた物 (`view`) の指紋 + 基準の版」。`view` が None を返したら見せる物が無いとして採点しない (払わず合格)。モデルは鍵に入れず記録だけにするので、採点役を替えても前の判定を払わずに使う。再利用した判定は元の実行の id と、払わずに済んだ金額を持つ |
| 基準の版 | 基準のファイルの中身の SHA-256 から作る (`supported@bf57b3922ae8`)。中身を直せば版が変わり、前の判定も校正も使われない。版の付け忘れが起きない |
| 止める権限は校正済みの採点役だけ | 下の「採点役に止める権限を与える線」 |

## 採点役に止める権限を与える線

`on_fail="block"` のゲートでも、採点役の判定で止めるのは、次の 3 つを全部満たす時だけ。満たさない判定は「参考」として記録し (`advisory_reason` に理由)、止めずに進む。レポートでは `fail (uncalibrated)` のように、止めなかった理由つきで出る (ほかに `below the bar`・`panel labels only`・`other model`)。

| 条件 | 線 | 理由 |
|---|---|---|
| 人のラベルとの一致 | Cohen の κ が 0.6 以上 | Landis & Koch の区分で「かなりの一致 (0.61〜0.80)」の下の端。偶然の一致を除いて、人と 6 割以上そろう採点役でなければ、止めた理由を人に説明できない |
| ラベルの件数 | 100 件以上 | 一致率 0.85・偶然の一致 0.5 の時、κ の 95% 区間は 100 件で約 ±0.14、50 件では約 ±0.2 で、0.6 と 0.4 (中程度) の区別が付かない |
| 応えたモデル | 頼んだモデルと同じ | 校正して止める役を任せたのは頼んだ採点役。上限や障害で別のモデルが応えた判定に、その権限は移さない (応えたモデルに校正があっても同じ) |

- κ と件数は「基準の版 × 応えたモデル」の組ごとに測り、判定の記録に、その時点の κ と件数を残す。
- 線は引数で下げられない (ゲートを飛ばす引数を作らないのと同じ理由)。値は `gateledger.MIN_KAPPA` と `MIN_LABELS`。
- block のゲートで、前の判定が参考扱いしか無く、頼む採点役が校正済みなら、払って採点し直す (理由 `rejudge`)。頼む採点役も未校正なら、採点し直しても参考のままなので、前の判定を使う。
- ラベルの出どころ: 校正には、ラベルが人の物 (`human`) か、別のモデルが付けた物 (`model_panel`・silver。モデルが 1 つでも合議でも同じ扱い) かを残す。合議のラベルだけの校正では、人との一致を測っていないので止める権限を与えない。使う人が `Pipeline(..., allow_panel_calibration=True)` を明示した時だけ止められ、レポートには合議のラベルによる権限だと出る。
- 限界: ラベルを付けるのが 1 人なら、測れるのは「その人との一致」。κ の区間 (ラベルの単位で引き直すブートストラップ) も出すので、件数と一緒に見る。この区間はラベルを 1 件ずつ独立に引き直す。同じ問いから複数のラベルを取った時は狭く出るので、問いの単位の引き直しは使う側で行う。

校正は、ラベルの JSONL を台帳の判定と突き合わせて測る。人のラベルは 1 行に `{"judged_fp": "sha256:…", "human": "pass"}` (`human` は人の判定で `pass` か `fail`)、合議のラベルは `{"judged_fp": "sha256:…", "label": "pass", "source": "model_panel"}`。台帳に判定の無いラベルが 1 件でもあるか、1 つのファイルに出どころが混ざっていれば止める。

```bash
gateledger calibrate rubrics/supported.md labels.jsonl --model claude-sonnet-5-5 --dir runs
# 件数・一致率・κ と 95% 区間・混同行列・止める権限の有無を出し、runs/calibration/calibrations.jsonl に追記する
```

## 劣化の見張り

`gateledger watch` は、直近の期間の実行を、その前の期間 (基準) の実行と比べ、劣化の疑いがあれば 1 で終わる。cron や CI から回す。

```bash
gateledger watch --dir runs --window 1d --baseline 14d --pipeline diagnose
```

| 種類 | 合図 | 決め方 |
|---|---|---|
| 事実の変化 | 基準に無かった「応えたモデル」(ステージごと・採点役の基準ごと)。片方にしか無いステージ・ゲート・基準の版 | 検定せずにそのまま出す |
| 量の変化 | 1 実行あたりの金額 (ステージごと・採点役の基準ごと)・採点役の不合格率と 1 実行あたりの判定の数 (基準ごと)・機械的なゲートの不合格率・`ok` で終わらなかった実行の割合 | 実行を単位にした両側の並べ替え検定。Holm の補正で、1 回の比べの中でどれか 1 つでも誤って鳴る確率を α (既定 0.05) に抑える。差の 95% 区間 (ブートストラップ) と件数を添えて出す |

- 単位を実行にするのは、1 実行の中の判定どうしが似るため。判定を 1 件ずつ数えると誤報が増える。
- ゲートは最後の試行の判定を数える。免除と、採点しなかった枠 (`view` が `None`) は数えない。どの実行でも同じ値の合図は、入れ替えても変わらないので検定しない。
- 実行が少ないと、大きな変化しか揺れと分けられない。3 本対 3 本では、ゲートが全部合格から全部不合格に変わっても言えない (分け方が 20 通りしかない)。
- Python からは `watch(baseline, current)` に実行の列 (`Ledger.read` の記録の列) を 2 つ渡し、`WatchReport` を受け取る。
- 例のアプリで 1 度だけ試した (片側 10 実行)。わざと壊した 4 通りのうち 3 通りに気付き (正確な 95% 区間 19〜99%)、索引から 1 冊抜いた回は見逃した。何も変えない回は 1 回で、鳴らなかったが、誤報の率は言えない。[実験の記録](https://github.com/hakari-labs/maint-agent/blob/main/eval/watch_experiment.md)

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
| モデルや提供元をまたぐ振り分けと振り替え | LiteLLM | gateledger は応えたモデルを記録するだけ |

オーケストレーター (並列・途中からの再開・スケジュール) も作らない。`Pipeline` はステージを順に呼ぶだけで、既にあるオーケストレーターの中で呼ばれる側に留まる。

## 記録の形

正本は実行ごとに 1 つの JSONL (`runs/<run_id>.jsonl`)。1 行 1 件で、種類は `run_start` / `call` / `stage` / `gate` / `run_end`。採点役の呼び出しは `call` に `gate` が付き、採点役のゲートの `gate` は `judge` に判定を持つ。

```json
{"type":"call","run_id":"20261127T091403512Z-7f3a","stage":"answer","attempt":2,"reason":"repair",
 "model_requested":"claude-opus-5-5","model_served":"claude-opus-5-5",
 "usage":{"input":2200,"output":1000,"cache_read":5000,"cache_write":0},"cost_usd":0.0298,"latency_ms":8120}
{"type":"gate","run_id":"20261127T091403512Z-7f3a","stage":"answer","gate":"quotes_exist","on_fail":"repair",
 "attempt":1,"artifact_fp":"sha256:9c1e…","verdict":"fail",
 "findings":[{"cause":"燃料フィルターの詰まり","quote":"Fuel filter clogged with water","reason":"出典に無い引用"}]}
{"type":"gate","run_id":"20261127T091403512Z-7f3a","stage":"answer","gate":"supported","on_fail":"block",
 "attempt":2,"artifact_fp":"sha256:41d0…","verdict":"fail",
 "findings":[{"claim":"水抜きとエレメントの交換","reason":"次の確認が引用に無い"}],
 "judge":{"rubric":"supported@bf57b3922ae8","judged_fp":"sha256:7a2b…",
  "model_requested":"claude-sonnet-5-5","model_served":"claude-sonnet-5-5","score":0.5,"cost_usd":0.0039,
  "reused_from":null,"saved_usd":null,"calibration":null,"advisory_reason":"not calibrated (agreement with human labels not measured)"}}
```

## なぜこの形なのか (実運用で起きた事)

作者は、LLM を多段につないで長い制作物を毎日自動で作る仕組みを、約半年動かしている。決まりはそこで実際に起きた事から来ている。

| 実運用で起きた事 | そこから決めた事 |
|---|---|
| 点検を各パイプラインの起動スクリプトへ手で書き足していたら、写した先にしか付いて行かず、同じ日に 3 本のうち 1 本で抜けた | 点検は 1 つの入口に集める。呼び忘れられない形にする |
| 「任意で飛ばせる点検」は、いつか必ず飛ばされたままになった | 飛ばす引数は作らない。通さずに進める時は、点検 1 つずつ明示し、記録に必ず出す |
| 後戻りできない高い段 (数時間かかる処理) の後で、入力だけで分かる欠陥に気付いた | 「その点検に何が要るか」で置き場を決める。入力だけで分かる点検は、高い段の前に全部置く |
| 料金表に無いモデルが 0 円で記録され、費用が見えなくなった | 料金表に無いモデルはエラーにする |
| 採点役の提供元が上限に達し、採点がどのパイプラインでも落ちた | 読めない応答 (JSON の崩れなど) は例外で止め、別のモデルで聞き直さない。使えない時に別のモデルへ替えるのは提供元や振り分けの道具に任せ、替わって応えたモデルの判定は、応えたモデルの名前で記録し、止める権限を与えない |
| 既定のモデル名が別の提供元の口に渡って落ちた | 提供元はモデル名から決める。頼んだモデルが実際に受け付けられたかを、応答の側で確かめて記録する |
| 採点役が替わるたびに全件を採点し直すと、料金が跳ねた | 判定の鮮度は「中身と基準の版」で決め、モデルは記録だけにする |
| 流し直しのたびに同じ依頼文が送られていたが、なぜ送ったかが残っておらず、無駄が見つけられなかった | すべての呼び出しに理由 (初回・直し・採点し直し) を付ける |
| 段ごとに使うモデルを決める表と、費用を抑える設定への切り替えを運用している。替えた時に質が保たれたかは、別の記録を突き合わせて見ていた | ステージごとのモデルは設定で替えられるようにし、質と金額を同じ記録から同じ表に出す |

gateledger と例のアプリ (maint-agent) は、2026-11-27〜28 の 2 日間に、コーディングエージェント (Claude Code) に実装・評価の実行・文書の下書きを任せて作った (各コミットの `Co-Authored-By`)。作者がしたのは、狙いと制約 (題材・品質の線・費用 0 円)、どのモデルに何を任せるかの分け方、結果の検収で、設計の細部も設計役のモデルに決めさせた。テスト用の問いも、採点役の校正に使ったラベルも、人は確かめていない (上の表のとおり)。上の表の決まりは、作者自身の運用から来ている。

## いまの範囲 (v0.2.0)

入っている物: Stage・Ledger (JSONL)・料金表・機械的なゲート (`block` / `repair` / `record` / `waive`)・採点役 (`Judge`) と判定の再利用・校正 (`gateledger calibrate`)・`gateledger report` (端末の表・SVG・HTML)・`gateledger watch` (劣化の見張り)・LLM の受け口 (偽物と Anthropic の SDK)。

0.2.0 で足した物: `ClaudeCLIProvider` (`claude -p` を 1 回の呼び出しとして使う・道具と設定は切る) と `CallBudget` (どの受け口でも包み、呼び出しの数が上限を超える前に止める)。

まだ入っていない物: 既にあるオーケストレーターの中で記録とゲートだけを使う `with ledger.stage(...)`・振り替えの前後を分けた記録 (理由 `fallback`。いまは応えたモデルの単価で合計を計算する近似)・SQLite の索引 (判定の再利用は、いまは台帳の JSONL を読んで引く)・`cost` のコマンド・OpenTelemetry への出口。

レポートと CLI の出力は英語。ライブラリが投げる例外の文 (ラベルの不備・料金表に無いモデルなど) は、まだ日本語。変更の一覧は [CHANGELOG.md](CHANGELOG.md)。

## 開発

```bash
uv sync --extra dev
uv run pytest && uv run ruff check && uv run mypy   # CI は同じ物を uv.lock の版で回す
python examples/diagnose.py                        # docs/report.svg と docs/report.html を作り直す
```

## ライセンス

MIT
