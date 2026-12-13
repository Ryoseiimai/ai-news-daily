# 今日のAIニュース

毎朝7時（日本時間）に、AI関連ニュースを7つの取得元から集めて1枚のページにします。

- 台本: `build.py`（標準ライブラリだけ）
- 自動実行: `.github/workflows/daily.yml`
- リポジトリの Secret に `ANTHROPIC_API_KEY` を置くと、日本語の「3行まとめ」が付きます
