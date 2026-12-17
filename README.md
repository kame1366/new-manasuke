# Manasuke

稼働中のデータベースに `uv run python -m scripts.migrate /path/to/manasuke.db` を実行してからアプリを再起動します。既定の `data/manasuke.db` にはパスの指定を省略できます。

## ログイン状態の保持

ログイン後のセッションは30日間有効で、ページを再読み込みしても復元されます。ログアウトするとセッションは無効になります。

## マナのAI相談

運用値は `.env` または環境変数で変更し、再起動すると反映されます。

| 設定 | 初期値 | 内容 |
| --- | ---: | --- |
| `CHAT_AI_DAILY_LIMIT` | 40 | 利用者ごとのJST暦日の送信枠 |
| `CHAT_AI_PER_MINUTE_LIMIT` | 5 | 利用者ごとの直近60秒の送信枠 |
| `CHAT_INPUT_MAX_CHARS` | 2000 | チャットの自由入力の文字数 |
| `CHAT_AI_MAX_BODY_BYTES` | 8192 | 指示と相談文、付加情報を合わせたUTF-8のバイト数 |
| `CHAT_AI_MAX_OUTPUT_TOKENS` | 800 | Responses APIの生成上限。推論トークンを含み、16以上で設定 |

AI相談には `OPENAI_API_KEY`、`OPENAI_MODEL`、`OPENAI_TIMEOUT_SECONDS` を使います。チャットの自動再試行は無効です。学習計画生成には従来の設定が適用されます。

### 運用集計

対象DBを `sqlite3 -readonly /path/to/manasuke.db` で開き、次のSQLを実行すると、予約したJSTの日付と終了状況ごとに全利用者分を確認できます。

```sql
SELECT
    date(reserved_at, '+9 hours') AS jst_date,
    status,
    COUNT(*) AS reserved_sends,
    SUM(input_tokens) AS input_tokens,
    SUM(output_tokens) AS output_tokens,
    COUNT(*) - COUNT(input_tokens) AS missing_input_usage,
    COUNT(*) - COUNT(output_tokens) AS missing_output_usage
FROM chat_ai_usage
GROUP BY jst_date, status
ORDER BY jst_date DESC, status;
```

`reserved` は送信処理中、またはプロセス停止などで終了状況が未確定の予約です。`succeeded` は回答あり、`incomplete` は生成の打ち切り、`empty` は空応答、`failed` はAPIなどのエラー、`timeout` はタイムアウトです。予約済みの送信は終了状況にかかわらず枠を消費します。トークン数が未取得の行は `NULL` で、実際の値が0の場合と区別されます。
