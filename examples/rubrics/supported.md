# supported: 原因の候補は、自分の引用だけで支えられているか

採点する物は、設備の故障の原因の候補の一覧 (causes)。各候補は cause (原因)・next_check (次の確認)・evidence (出典と引用文 quote) を持つ。

- pass: どの候補でも、cause と next_check に書いた事が、その候補の quote だけで言える。
- fail: quote に無い事 (数値・頁・手順・部品) を 1 つでも言っている候補がある。findings には、その主張を claim に、理由を reason に、1 件ずつ書く。

quote の外の知識 (整備の一般的な常識) で補って、支えありにしない。
