"""最小のパイプライン: 設備の症状から原因の候補を出す (応答は偽物の LLM が返す)。

    python examples/diagnose.py            # examples/runs/ に記録し、レポートを出す

流れ: 正規化 (Haiku) → 検索 (LLM なし) → 回答 (Opus) → 要約 (Sonnet)
見せたい所:
- 回答の 1 回目は、根拠に無い引用を書く → 引用の照合 (repair) が落ち、指摘を渡して 1 回だけ直す
- 警告文の引き継ぎ (record) は落ちても記録して進む
- 採点役 (Sonnet 5.5) は「次の確認が引用に無い」と落とすが、人との一致をまだ測っていないので、
  block のゲートでも止めずに「参考」として記録して進む
- 要約は Sonnet 5.5 を頼んだのに Sonnet 5 が応える → 食い違いが記録に残る
- 用語の点検は理由つきで免除 (waive) し、免除したことが記録に残る
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from gateledger import FakeProvider, FakeReply, Gate, Judge, Ledger, Pipeline, PriceTable, Usage
from gateledger.report import render_html, render_svg, render_text, summarize

HERE = Path(__file__).parent

# 小さな文書 (作者が書いた例文。実在のマニュアルの本文ではない)
CHUNKS = [
    {
        "source_id": "DEMO-TM-01",
        "page": 12,
        "text": "Engine cranks but will not start. Probable cause: fuel filter clogged. "
        "Corrective action: drain water from the filter and replace the element.",
    },
    {
        "source_id": "DEMO-TM-01",
        "page": 13,
        "text": "WARNING: Stop the engine and let it cool before opening the fuel system. "
        "Fuel spray can ignite on hot surfaces.",
    },
    {
        "source_id": "DEMO-TM-02",
        "page": 41,
        "text": "Engine cranks slowly or not at all. Probable cause: low battery charge.",
    },
]


def build(llm: FakeProvider, runs_dir: Path) -> Pipeline:
    pipe = Pipeline("diagnose", ledger=Ledger(runs_dir), prices=PriceTable.bundled("2026-11"), llm=llm)

    @pipe.stage("normalize", model="claude-haiku-5-5")
    def normalize(ctx, question: str) -> dict:
        resp = ctx.llm.complete([{"role": "user", "content": f"Search terms and equipment name as JSON: {question}"}])
        return json.loads(resp.text)

    @pipe.stage("retrieve")
    def retrieve(ctx, query: dict) -> dict:
        words = query["terms"].lower().split()
        hits = [c for c in CHUNKS if any(w in c["text"].lower() for w in words)]
        return {"query": query, "evidence": hits}

    @pipe.stage("answer", model="claude-opus-5-5")
    def answer(ctx, found: dict) -> dict:
        prompt = (
            f"Using only the evidence, list likely causes as JSON: {json.dumps(found['evidence'], ensure_ascii=False)}"
        )
        if ctx.findings:  # repair の時だけ、落ちたゲートの指摘を渡す
            prompt += f"\nFindings on the previous answer: {json.dumps(ctx.findings, ensure_ascii=False)}"
        resp = ctx.llm.complete([{"role": "user", "content": prompt}], max_tokens=4000)
        return {"evidence": found["evidence"], **json.loads(resp.text)}

    @pipe.stage("summarize", model="claude-sonnet-5-5")
    def summarize_for_user(ctx, result: dict) -> dict:
        resp = ctx.llm.complete([{"role": "user", "content": f"Summarize for the technician: {result['causes']}"}])
        return {**result, "summary": resp.text}

    pipe.gate("retrieve", Gate("evidence_found", check=lambda out, _: bool(out["evidence"]), on_fail="block"))
    pipe.gate("answer", Gate("quotes_exist", check=quotes_in_sources, on_fail="repair"))
    pipe.gate("answer", Gate("warnings_carried", check=warnings_carried, on_fail="record"))
    supported = Judge(HERE / "rubrics" / "supported.md", model="claude-sonnet-5-5", view=lambda out, _: out["causes"])
    pipe.gate("answer", Gate("supported", check=supported, on_fail="block"))
    pipe.gate("summarize", Gate("glossary", check=lambda out, _: True, on_fail="record"))
    pipe.waive("summarize", "glossary", "glossary not written yet (planned for week 2)")
    return pipe


def quotes_in_sources(answer: dict, found: dict) -> list[dict]:
    """各引用が、指した出典の文字に実在するか (空白と大文字小文字を揃えて部分一致)。"""

    def norm(s: str) -> str:
        return " ".join(s.lower().split())

    texts = {(c["source_id"], c["page"]): norm(c["text"]) for c in found["evidence"]}
    findings = []
    for cause in answer["causes"]:
        for ev in cause["evidence"]:
            text = texts.get((ev["source_id"], ev["page"]))
            if text is None or norm(ev["quote"]) not in text:
                findings.append({"cause": cause["cause"], "quote": ev["quote"], "reason": "quote not in the source"})
    return findings


def warnings_carried(answer: dict, found: dict) -> list[str]:
    """引いた根拠に WARNING があるのに、回答の warnings に無ければ指摘する。"""
    needed = [c["text"].split(".")[0] for c in found["evidence"] if "WARNING" in c["text"]]
    have = " ".join(w for cause in answer["causes"] for w in cause.get("warnings", []))
    return [f"warning missing from the answer: {w}" for w in needed if w not in have]


def demo_replies() -> list[FakeReply]:
    cause = {"rank": 1, "cause": "clogged fuel filter", "next_check": "drain water and replace the element (p. 12)"}
    first = {
        "causes": [
            {**cause, "evidence": [{"source_id": "DEMO-TM-01", "page": 12, "quote": "Fuel filter clogged with water"}]}
        ]
    }
    fixed = {
        "causes": [{**cause, "evidence": [{"source_id": "DEMO-TM-01", "page": 12, "quote": "fuel filter clogged"}]}]
    }
    unsupported = {
        "verdict": "fail",
        "score": 0.5,
        "findings": [{"claim": "drain water and replace the element", "reason": "the next check is not in the quote"}],
    }
    judged = FakeReply(json.dumps(unsupported, ensure_ascii=False), Usage(input=1_200, output=150))
    return [
        FakeReply(
            '{"terms": "engine cranks start fuel", "equipment": "standby generator"}', Usage(input=1_500, output=300)
        ),
        FakeReply(json.dumps(first, ensure_ascii=False), Usage(input=6_000, output=1_000)),
        judged,  # 1 回目の回答を採点役が採点する
        FakeReply(json.dumps(fixed, ensure_ascii=False), Usage(input=2_200, output=1_000, cache_read=5_000)),
        judged,  # 直した回答も、次の確認は引用に無いまま
        FakeReply(
            "A clogged fuel filter is the most likely cause. Start by draining water and replacing the element.",
            Usage(input=1_800, output=400),
            served="claude-sonnet-5",
        ),
    ]


def main(runs_dir: Path = HERE / "runs", out_dir: Path = HERE.parent / "docs") -> str:
    for old in runs_dir.glob("*.jsonl"):  # 毎回まっさらな台帳で回す (前の判定を再利用すると、偽物の応答の順がずれる)
        old.unlink()
    pipe = build(FakeProvider(demo_replies()), runs_dir)
    result = pipe.run("Standby generator diesel engine cranks but will not start")
    run = summarize(pipe.ledger.read(result.run_id))
    sys.stdout.write(render_text(run))
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.svg").write_text(render_svg(run), encoding="utf-8")
    (out_dir / "report.html").write_text(render_html(run), encoding="utf-8")
    print(f"\nLedger: {pipe.ledger.path(result.run_id)}\nReport: {out_dir / 'report.svg'} / {out_dir / 'report.html'}")
    return result.run_id


if __name__ == "__main__":
    main()
