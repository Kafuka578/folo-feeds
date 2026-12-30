# folo-feeds

由 GitHub Actions 定时抓取并通过 GitHub Pages 托管的 RSS 2.0 订阅源，搭配 Folo 内置 RSSHub 路由使用。

## 订阅列表

| 名称 | 订阅地址 | 来源 |
| --- | --- | --- |
| 小黑盒 · 社区首页 | `https://kafuka578.github.io/folo-feeds/xiaoheihe-bbs.xml` | `api.xiaoheihe.cn/bbs/app/feeds` |
| 小黑盒 · 游戏新闻 | `rsshub://xiaoheihe/news` | Folo 内置 RSSHub |
| 阿苇岛 · 时间线 | `https://kafuka578.github.io/folo-feeds/aweidao-timeline.xml` | `https://aweidao1.com/f/%E6%97%B6%E9%97%B4%E7%BA%BF` |
| X岛揭示板 · 综合线 | `https://kafuka578.github.io/folo-feeds/nmbxd-timeline.xml` | `https://api.nmb.best/Api/timeline?id=1&page=1` |

OPML 订阅包：`https://kafuka578.github.io/folo-feeds/folo-feeds.opml`

## 运行与校验

仅使用 Python 3 标准库，无第三方依赖：

```bash
python3 -m unittest discover -s tests -v
python3 scripts/generate_feeds.py --output dist --base-url https://kafuka578.github.io/folo-feeds
python3 scripts/validate_feeds.py dist
```

## 自动更新

`.github/workflows/update-feeds.yml` 每 20 分钟运行一次，也可在 GitHub Actions 页面手动触发 `workflow_dispatch`。任一源抓取或校验失败时任务会显式报错，GitHub Pages 会保留上一次成功发布的版本。
