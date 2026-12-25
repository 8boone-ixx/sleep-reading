# 睡前读物 · 云端自动推送

每天 21:30（北京时间）在 GitHub Actions 上自动运行：抓取 RSS → 过滤筛选 → AI 改写成睡前读物 → 推送到微信（Server酱）→ 记录连续天数。

**本地电脑不需要开机。** 定时、抓取、改写、推送全在 GitHub 服务器完成，手机收微信即可。

## 文件说明

| 文件 | 作用 |
|---|---|
| `fetch_reading.py` | 主脚本：抓取 → 过滤 → 轮换选题 → AI 改写 → 推送 → 记连续天数 |
| `sources.json` | **订阅源与口味配置**，日常调整只改这个文件，不用动代码 |
| `state/streak.json` | 连续天数记录（脚本自动维护并提交） |
| `state/seen.json` | 已推送文章去重记录 |
| `.github/workflows/nightly-reading.yml` | 定时任务定义 |

## 首次配置（Secrets）

仓库 → Settings → Secrets and variables → Actions → 新建 4 个：

| 名称 | 内容 |
|---|---|
| `SENDKEY` | Server酱 SendKey（`SCT` 开头） |
| `LLM_API_KEY` | DeepSeek API Key |
| `LLM_BASE_URL` | `https://api.deepseek.com` |
| `LLM_MODEL` | `deepseek-chat` |

配完后去 Actions 标签页 Enable workflow，再手动 Run workflow 验证一次。

## 调整口味

只改 `sources.json`：

```jsonc
"diversity": {
  "rotation": ["商业经营", "行业观察", "思维认知"],  // 主题轮换表，每天往前挪一格
  "articles_per_day": 3,     // 每天几篇
  "max_per_topic": 2,        // 同一主题最多几篇
  "focus_quota": 1           // 今日主主题占几席（1 = 其余席位给别的主题）
}
```

加新源往 `sources` 数组加一条：

```jsonc
{
  "name": "源的名字",
  "url": "https://xxx.com/rss",
  "priority": 3,
  "topic": "商业经营"
}
```

`topic` 填 `rotation` 里已有的名字就会参与轮换。

想切换为纯商业向：把 rotation 里的其他主题删掉即可。
想收紧口味：把 `filter_mode` 从 `boost_only` 改成 `strict`（此时必须命中 boost_keywords 才会被采纳）。

## 手动补跑

Actions → nightly-reading → Run workflow，可填 `days_back` 回看最近几天。

## 连续天数规则

- 推送成功才计入，失败不污染记录
- 断一天归 1，不惩罚
- 历史最佳单独存在 `best` 字段
- `history` 保留最近 120 天
