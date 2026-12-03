# 大冰小屋 AI 擂台榜

给集训营用的实时积分大屏。学员每天的笔记、作业、考勤、课堂加分来自飞书电子表格，AI 工具的 token 用量由学员电脑自动上报，大屏按总分排成武侠风的擂台榜：盟主、左右护法、第 4 名往后的榜单、分舵争霸和滚动快报，有人超车、杀入三甲、盟主易位都会播动画和音效。

## 目录

| 文件夹 | 装在哪 | 是什么 |
| --- | --- | --- |
| `board/` | 放大屏的那台 Mac | 同步程序 `sync_server.py`（Python 3，零依赖）、大屏网页、启动应用、配置 |
| `student/` | 每位学员的电脑 | token 上报程序（Node）和 Grok Bot 用量的 Chrome 插件 |
| `docs/` | — | 发给学员的注意事项 |

## 计分规则

- 总分 = 笔记评分 + 作业评分 + 考勤 + 课堂额外加分 + token 每 5000 万 1 分。规则数值在 `board/config.json` 的 `rules` 里。
- 昨日加分 / 今日加分：读飞书表格第 1 行的“第2天（11月18日）”这类日期，把那一天下面的笔记评分、作业评分、考勤、课堂额外加分加起来。token 的分只进总分。
- token 从开营日（`start_date`）0 点算起：WorkBuddy、Claude 桌面版、Codex 客户端由上报程序读本机记录；Grok Bot 由 Chrome 插件读 grok.com 用量明细。

## 快速开始

1. 在 `board/config.json` 里填：`start_date`（开营日）、`report_key`（上报口令），用飞书表格时再填 `feishu.app_id`、`feishu.app_secret`、`feishu.sheet_url`。
2. 把学员名单写进 `board/学员名单模板.csv`，照片按“姓名.jpg”放进 `board/assets/头像/`。
3. 双击 `board/且曼大冰小屋AI擂台榜.app` 启动（或在 `board/` 里运行 `python3 sync_server.py`），浏览器打开 http://localhost:8765 。
4. 学员按 `student/先看这里.txt` 安装上报程序和 Chrome 插件。

更详细的说明见 `board/使用说明.md`、`board/操作流程（榜单电脑）.txt`、`student/操作流程（学员电脑）.txt`。

## 注意

- **不要把填好的 `config.json` 提交上来**，里面有飞书 App Secret。可以在本地执行 `git update-index --skip-worktree board/config.json`，之后改动就不会被提交。
- 大屏标题字体“字魂武林江湖体”只授权试用，仓库里没有附带。取得授权后命名为 `wulin.ttf` 放进 `board/assets/`；不放就用宋体显示。
- 学员照片、成绩、token 上报记录都已在 `.gitignore` 里排除。
