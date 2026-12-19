<h1 align="center">edmoodle-bot</h1>

<p align="center"><b>Ed · Moodle · OnTrack · 考试 → 推送到你的 Telegram</b><br>
给 Monash 学生用的自托管、只读学习助手机器人</p>

<p align="center">
  <a href="https://github.com/byProCode/edmoodle-bot/actions/workflows/test.yml"><img alt="test" src="https://github.com/byProCode/edmoodle-bot/actions/workflows/test.yml/badge.svg"></a>
  <a href="https://github.com/byProCode/edmoodle-bot/releases/latest"><img alt="release" src="https://img.shields.io/github/v/release/byProCode/edmoodle-bot?sort=semver"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white">
  <img alt="Telegram bot" src="https://img.shields.io/badge/telegram-bot-26A5E4?logo=telegram&logoColor=white">
  <img alt="Ed / Moodle read-only" src="https://img.shields.io/badge/Ed%20%2F%20Moodle-read--only-2F4F8F">
  <img alt="dependencies: none" src="https://img.shields.io/badge/dependencies-stdlib%20only-success">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center"><a href="README.md">English</a> · <b>简体中文</b></p>

<p align="center"><img src="docs/preview.zh-CN.svg" width="860" alt="示例消息：更新推送、/due 和 /grades"></p>

一个给 Monash 学生用的自托管 Telegram 机器人。它会盯着 **Ed**、**Moodle**、**OnTrack** 和**学生门户的考试表**，
有新内容就推送到你和机器人的私聊里，还能回答几条指令（`/due`、`/grades`、`/exams` 等）。

它以几个 systemd 服务的形式跑在任意一台小型 Linux 服务器上。全程只读：不会在 Ed、Moodle、OnTrack 或学生门户上
发帖、提交或修改任何东西。

> **语言：** 所有 Telegram 消息都可以用简体中文或英文，在配置里设置 `"language"` 即可。
>
> 这是个人独立项目，与 Monash University 无关。连接账号前，请确认这种访问方式符合 Monash、Moodle 和 Ed 的规定，
> 并保持较低的轮询频率（自带的定时器每 10 分钟检查一次）。

## 功能

- **Ed** —— 每门在读课程的新帖子和公告（附正文预览，帖子里的图片合成一组相册发送），新 Lesson 及其截止时间。
  教职人员发的考试、截止时间变更、停课相关的帖子会标 🚨，并打上标签（`#考试`、`#变更` 等）。
- **Moodle** —— 新任务和截止提醒（默认截止前 72 / 24 / 3 小时；读取真实提交状态，已提交的不再提醒，只存了草稿的
  会警告）、公告、新出的成绩、新课程资料和录播。新文件会按 `files/<课程>/<Week N>/` 存到服务器上，并作为文件发到 Telegram。
- **成绩与 WAM 估算** —— 按带占比的 Moodle 项目算每门课当前分数（占比从 `Assignment 1 (Weight: 12%)` 这类名称里读，
  也可以用 `grade_weights` 自己补充），算出剩下的部分要拿多少才能及格，并估算一年级 WAM（MPU 课不计入）。
- **签到码提醒** —— 识别教职人员在 Ed 和 Moodle 上发的签到码（文字，或用 OCR 识别表格图片），每个新码推送一次，
  `/code` 和早报里也能看到。只提醒：不会打开签到网站，也不会替你提交。图片里识别出签到码不会用到的字符（I、O、0、1）时，
  会自动改成最可能的写法，并在消息里注明原读数和其他可能。
- **OnTrack** —— 任务状态变化、导师新评论、目标日提醒、进度汇总。可以用保存的 Okta 浏览器会话自动续 OnTrack 登录。
- **考试** —— 从学生门户读考试表：新增或变动的考试、被移除的考试、考前 7 天和 1 天提醒，早报里有倒计时。
- **早报与周报** —— 每天早上的早报（48 小时内的截止、考试、Ed 上没做完的 Lesson），以及每周一次的下周概览（含成绩）。
- **可选的 iCalendar 日历订阅**，包含截止日期和考试，任何日历 App 都能订阅。
- **服务器健康** —— 硬盘、内存、交换区和 TLS 证书过期预警。
- **可选的自动续期登录** —— 一个 Chrome 扩展加一个 Mac 后台程序，在服务器自己的登录过期时，把你浏览器里的
  Moodle / Okta / 学生门户登录交给服务器。
- **可选：服务器自己登录** —— 或者让服务器用你的 Okta 密码和 TOTP 密钥自己登录（存在服务器上；默认不开）。
- **只为主人服务** —— 机器人只向一个私聊发消息，也只回复这个私聊。

### 指令

| 指令 | 作用 |
|---|---|
| `/today` | 今天的早报：48 小时内的截止、考试、没做完的 Ed Lesson |
| `/week` | 未来 7 天概览，含成绩 |
| `/due` | 未来两周的截止日期，已完成的折叠起来 |
| `/code` | 前 3 天到后 7 天找到的签到码（只提醒，不提交） |
| `/grades` | 每门课的分数、WAM 估算、离及格还差多少 |
| `/exams` | 考试时间、地点和倒计时 |
| `/ontrack` | OnTrack 任务进度 |
| `/remind 7 3 1` | 截止前几天提醒（`12h` 表示小时；`/remind reset` 恢复默认） |
| `/okta <cookie>` | 保存 Okta 会话，让 OnTrack 自动续期（这条消息会被立刻删除） |
| `/status` | 登录状态和服务器健康 |
| `/help` | 指令列表 |

## 目录结构

```
src/        Python 代码（monitor.py 负责检查，bot.py 负责指令，每个数据源一个模块）
scripts/    脚本入口：run-once.sh、setup-telegram.sh、*-login.sh、renew-recv.sh、okta-auth*.sh、env.sh
bin/        secret-tool：给没有密钥环的服务器用的文件版密钥环，供 moodle-cli 使用
deploy/     systemd 服务文件，以及日历订阅可选的 nginx 配置
examples/   config.example.json、telegram.env.example
renew/      可选的自动续期 Mac 端：Chrome 扩展 + launchd 后台程序
tests/      单元测试（不联网、不需要账号）
docs/       README 用的图片、extensions.md（扩展说明）
```

## 运行要求

- 带 systemd 的 Linux（在 Ubuntu LTS 上测试过），Python 3.11+（只用标准库）。
- Node.js 22.13+，给下面两个命令行工具用。
- [**edstem-cli**](https://github.com/bunizao/edstem-cli) —— `npm install -g edstem-cli`，然后 `edstem auth login`。
- [**moodle-cli**](https://github.com/bunizao/moodle-cli) —— `npm install -g moodle-cli`，然后 `moodle auth login`
  （没有浏览器的服务器上用 `moodle-login.sh`，见下文）。
- 一个从 [@BotFather](https://t.me/BotFather) 创建的 Telegram 机器人。

OnTrack 和学生门户是可选的，直接调用它们的网页接口，不需要额外工具。
签到码是图片的话，需要装 [tesseract](https://github.com/tesseract-ocr/tesseract)（`sudo apt install tesseract-ocr`）；
Pillow（`pip install pillow`）可选，能提高小截图的识别率。

## 安装

所有文件都放在一个目录下：`$MONASH_MONITOR_HOME`（默认 `~/monash-monitor`）：

```
~/monash-monitor/
  app/       本仓库（见“目录结构”）
  config/    config.json
  data/      state.sqlite3（第一次运行时创建）
  secrets/   telegram.env、ontrack.env、okta.cookie、portal.json、calendar.token、keyring/（权限 0600）
  files/     存档的 Moodle 文件
  extensions/  你自己的扩展（可选，见 docs/extensions.md）
```

```bash
mkdir -p ~/monash-monitor/{config,data,secrets} && chmod 700 ~/monash-monitor/secrets
git clone https://github.com/byProCode/edmoodle-bot ~/monash-monitor/app
cp ~/monash-monitor/app/examples/config.example.json ~/monash-monitor/config/config.json
```

1. **Ed** —— `edstem auth login`。
2. **Moodle** —— `moodle auth login`。没有图形界面的服务器上，运行 `~/monash-monitor/app/scripts/moodle-login.sh`，
   粘贴浏览器里的 `MoodleSession` cookie。`bin/secret-tool` 是一个用文件代替系统密钥环（libsecret）的小工具，
   让 moodle-cli 在没有密钥环的服务器上也能缓存登录（`env.sh` 会把它加进 PATH）。
3. **Telegram** —— 运行 `~/monash-monitor/app/scripts/setup-telegram.sh`：粘贴机器人 token，在私聊里给机器人随便发一条消息，
   确认是你本人后，它会写好 `secrets/telegram.env`（chat id 和用户名锁）并发一条测试消息。（也可以手动把 `examples/telegram.env.example` 复制过去填写。）
4. **OnTrack**（可选）—— 运行 `scripts/ontrack-login.sh`（粘贴 `refresh_token` cookie）；也可以用 `scripts/okta-login.sh` 或
   `/okta` 提交 `monashuni.okta.com` 的 cookie，让 OnTrack 登录自动续期。
5. **考试**（可选）—— 运行 `scripts/portal-login.sh`，步骤写在脚本开头的注释里。
6. **第一次运行** —— `~/monash-monitor/app/scripts/run-once.sh`。第一次只记录当前状态作为基线（并发一条“已上线”消息），
   不会把旧帖子一股脑推给你。`scripts/run-once.sh --dry-run` 只打印、不发送。

### 凭据

| 变量 | 放在哪 | 含义 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | `secrets/telegram.env` | @BotFather 给的机器人 token |
| `TELEGRAM_CHAT_ID` | `secrets/telegram.env` | 你和机器人私聊的 chat id，不会发到别处 |
| `TELEGRAM_ALLOWED_USERNAME` | `secrets/telegram.env` | 可选：你的 Telegram 用户名（不带 `@`），多加一道锁 |
| `MONASH_MONITOR_HOME` | 环境变量 | 可选：用别的目录代替 `~/monash-monitor` |

Ed 和 Moodle 的登录信息留在两个命令行工具自己的缓存里。以上文件都不要提交到 git。

## 配置

`config/config.json` 会覆盖在 `src/monitor.py` 里的默认值之上，只写你要改的项就行。

| 配置项 | 默认值 | 含义 |
|---|---|---|
| `language` | `zh-CN` | 所有 Telegram 消息的语言：`zh-CN`（简体中文）或 `en`（英文） |
| `timezone` | `Asia/Kuala_Lumpur` | 所有时间按这个时区显示 |
| `error_alert_hours` | `6` | 同一个错误最多每隔这么多小时提醒一次 |
| `outage_minutes` | `30` | 网站变慢或连不上，持续这么多分钟才提醒（`0` 表示立即提醒）；登录失效总是立即提醒 |
| `preview_chars` | `700` | 帖子正文预览长度（公告是它的两倍） |
| **`ed`** | | |
| `ed.enabled` | `true` | 是否监控 Ed |
| `ed.region` | `au` | 链接里用的 Ed 区域 |
| `ed.units` | `"auto"` | `"auto"` 表示所有在读课程，也可以填课程 id 或课程代码前缀的列表 |
| `ed.threads_limit` | `30` | 每次每门课读取最新的多少个帖子 |
| `ed.lessons` | `true` | 监控 Lesson 及其截止时间 |
| `ed.images` | `true` | 帖子里的图片合成相册发送 |
| **`moodle`** | | |
| `moodle.enabled` | `true` | 是否监控 Moodle |
| `moodle.base_url` | `https://learning.monash.edu` | 你的 Moodle 网址（登录 cookie 只会发给这个网址） |
| `moodle.due_days` | `30` | 读取多少天内的截止 |
| `moodle.reminder_hours` | `[72, 24, 3]` | 截止前多少小时提醒（`/remind` 会覆盖这项） |
| `moodle.news` | `true` | 公告 |
| `moodle.grades` | `true` | 新出的成绩 |
| `moodle.grade_weights` | `{}` | 按名称片段补充占比，例如 `{"ABC1001": {"pre-reading quiz": 10}}` 表示这一组项目共占 10% |
| `moodle.materials` | `true` | 课程页上新的活动、资料、录播 |
| `moodle.materials_minutes` | `30` | 最多每隔这么多分钟检查一次课程页 |
| `moodle.files` | `true` | 下载新文件并作为 Telegram 文件发送（≤ 45 MB） |
| `moodle.submission_hours` | `72` | 对这个时间窗口内截止的任务读取真实提交状态 |
| `moodle.images` | `true` | 公告里的图片合成相册发送 |
| `moodle.keepalive` | `true` | 每次运行时保持 Moodle 登录不过期 |
| **`ontrack`** | | |
| `ontrack.enabled` | `true` | 是否监控 OnTrack（没登录时不出声） |
| `ontrack.reminder_hours` | `[72, 24]` | 任务目标日前多少小时提醒 |
| `ontrack.relogin_warn_hours` | `24` | 没法自动续期时，OnTrack 登录过期前多少小时提醒 |
| **`codes`** | | |
| `codes.enabled` | `true` | 从 Ed / Moodle 帖子里提醒签到码 |
| `codes.ocr` | `true` | 识别帖子图片里的签到码（需要 `tesseract`） |
| `codes.classes` | `[]` | 只提醒你的课，例如 `["ABC1001 applied 5", "ABC1002 workshop 2"]`；留空表示所有课 |
| **`exams`** | | |
| `exams.enabled` | `true` | 是否监控考试表（没连学生门户时不出声） |
| `exams.minutes` | `60` | 最多每隔这么多分钟检查一次 |
| `exams.exam_reminder_hours` | `[168, 24]` | 每场考试前多少小时提醒 |
| **`calendar`** | | |
| `calendar.enabled` | `false` | 生成截止和考试的 `.ics` 日历文件 |
| `calendar.dir` | `/var/www/monash-cal` | 日历文件写到哪；文件名是一串随机密钥（`secrets/calendar.token`），参考 `deploy/nginx/monash-cal.conf` |
| **`health`** | | |
| `health.enabled` | `true` | 服务器健康预警 |
| `health.domains` | `[]` | 要监控 TLS 证书的域名 |
| `health.cert_days` | `14` | 证书剩余天数少于这个就预警 |
| `health.disk_pct` | `85` | 硬盘使用率超过这个就预警 |
| `health.mem_mb` | `200` | 可用内存低于这个（MB）就预警 |
| `health.swap_pct` | `70` | 交换区使用率超过这个就预警 |
| `health.repeat_hours` | `12` | 同一个健康预警最多每隔这么多小时重复一次 |

## 用 systemd 部署

`deploy/systemd/` 里的服务文件默认用户是 `ubuntu`、目录是 `/home/ubuntu/monash-monitor`。不一样的话改掉 `User`、
`Group`、`HOME` 和路径；两个早报/周报定时器里的时区也改成你的。

| 服务 | 作用 |
|---|---|
| `monash-monitor.service` + `.timer` | 每 10 分钟检查一次 |
| `monash-bot.service` | 指令机器人（长轮询，常驻运行） |
| `monash-briefing@.service` + `monash-briefing-daily.timer` | 每天 07:30 早报 |
| `monash-briefing-weekly.timer` | 每周日 20:00 下周概览 |
| `monash-okta-autologin.service` + `.timer` | 可选，默认不开：[服务器自己登录](#服务器自己登录可选会保存你的密码) |

```bash
sudo cp ~/monash-monitor/app/deploy/systemd/* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now monash-monitor.timer monash-bot.service monash-briefing-daily.timer monash-briefing-weekly.timer
journalctl -u monash-monitor.service -n 50
```

其他常用运行方式：`scripts/run-once.sh --only moodle`、`scripts/run-once.sh --briefing daily --dry-run`、
`scripts/run-once.sh --sample`（把最新一条 Ed 帖子和 Moodle 公告作为格式示例发出来）、`scripts/run-once.sh --calendar`。

## 自动续期登录（可选，需要 macOS + Chrome）

服务器上的登录会过期：Moodle 会话、用来续 OnTrack 的 Okta 会话、学生门户登录。与其手动粘贴 cookie，
不如让你平时就在用的 Chrome 把登录交过去：

```
Chrome 扩展（renew/extension）──HTTP，只连 127.0.0.1──▶ Mac 后台程序（renew/renew_agent.py）
        ──SSH，密钥只能运行一个命令──▶ 服务器：renew-recv.sh → renew_recv.py
```

- **扩展**盯着 Okta（`monashuni.okta.com`）和 Moodle（`learning.monash.edu`）的登录 cookie，打开
  `home.student.monash` 时读取学生门户登录。它只把这些发给本机 `127.0.0.1:47321` 上的后台程序，带一个本地令牌；
  每 30 分钟还会自动检查一次。点开扩展图标能看到上次结果，还有“立即检查”按钮。扩展界面跟随 Chrome 的语言：中文显示中文，其他显示英文。
- **后台程序**（由 launchd 运行，纯标准库 Python）每个请求都要带本地令牌，并拒绝一切来自网页的请求
  （`Origin` 不是 `chrome-extension://` 的），会控制频率，再通过 SSH 转发。它只保存每个值的哈希，从不保存值本身。
- **服务器**上的 `src/renew_recv.py` 只在服务器自己的登录已经失效（Okta 则是推送来的会话明显更长）、
  且推送来的登录能用时才替换，然后续上 OnTrack，并发一条 Telegram 通知。日志写在 `data/renew.log`，不含登录值。

安装步骤：

1. 在 Mac 上，进入本仓库的本地副本运行：
   ```bash
   renew/install-mac.sh <服务器地址> [服务器用户名] [SSH 端口]
   ```
   它会创建 SSH 密钥 `~/.ssh/monash_renew`，记录服务器的主机密钥（把它打印的指纹和服务器上的核对一下），
   安装 launchd 后台程序，最后打印一行要加到服务器上的内容。
2. 在服务器上，把打印出来的那一行加到 `~/.ssh/authorized_keys`。它长这样：
   `restrict,command="/home/ubuntu/monash-monitor/app/scripts/renew-recv.sh" ssh-ed25519 AAAA… monash-renew`，
   这把密钥只能运行接收脚本，干不了别的。
3. 在 Chrome 里：打开 `chrome://extensions` → 开启“开发者模式” → **加载已解压的扩展程序** →
   选 `~/Library/Application Support/MonashRenew/extension`。

在 Mac 上查看状态：`python3 ~/Library/Application\ Support/MonashRenew/renew_agent.py status`
（可加 `--lang zh-CN` 或 `--lang en`，默认跟随 `$LANG`）。
要关掉：删除服务器 `authorized_keys` 里那一行，在 Mac 上运行
`launchctl bootout gui/$(id -u)/io.github.edmoodle-bot.renew`，再移除扩展。

Ed 的 token 不在这套续期里；如果失效了，在服务器上运行 `edstem auth login`。如果你的 Moodle 不是
`learning.monash.edu`，把 `renew/extension/manifest.json` 和 `background.js` 里的网址改掉。

## 服务器自己登录（可选，会保存你的密码）

除了用 Chrome 续期，还可以让服务器用 [okta-auth](https://github.com/bunizao/okta-auth)（MIT）自己登录 Monash：
需要你的 Okta 用户名、密码和一个 TOTP 验证器密钥。`src/okta_autologin.py` 每 20 分钟检查一次，只在需要时动手：

- **Okta 快到期**（剩不到 90 分钟，或者没有会话）：用密码 + TOTP 验证码完整登录一次，拿到新的 12 小时 Okta 会话
  和 Moodle 会话，再用 Okta 会话续上 OnTrack。
- **Okta 还有效、Moodle 掉线**：用 Okta 会话重新登录 Moodle，不需要密码和验证码。
- **Okta 还有效、学生门户掉线**：走门户自己的 Okta 登录，再换成它的 Firebase 登录。
- **密码或验证码被拒就停下**，直到凭据文件改过才再试，所以不会把 Okta 账号锁掉；其他失败等一小时再试。
  每种问题只在 Telegram 通知一次。

> [!WARNING]
> 这会把你的 Monash **密码和 TOTP 密钥**存在服务器上（`secrets/okta-auth.env`，权限 600）。
> 能读到这个文件、或者拿到服务器 root 权限的人，都能以你的身份登录，包括 Okta 后面的所有 Monash 服务。
> 只在完全由你一个人控制的服务器上开启，并确认学校的规定允许这样做。不开这个功能，项目的其他部分照常工作。

你的 Okta 账号需要绑定一个 **TOTP 验证器**（比如 Google Authenticator）：在 Okta 设置里添加 Google Authenticator，
点 **Can't scan?** 就能看到密钥。不支持 Okta Verify 推送。okta-auth 需要 Python 3.11 或更高版本。

```bash
~/monash-monitor/app/scripts/okta-auth-setup.sh   # 把 okta-auth 装到 ~/monash-monitor/venv-okta，录入登录信息，试登录一次
sudo cp ~/monash-monitor/app/deploy/systemd/monash-okta-autologin.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now monash-okta-autologin.timer
~/monash-monitor/app/scripts/okta-autologin.sh --status   # 看下一步会做什么，不改动任何东西
```

它和 Chrome 续期共用 `data/renew.lock`，两者不会同时动手；日志写在 `data/renew.log`（类型 `auto`），不含登录值。
要关掉：`sudo systemctl disable --now monash-okta-autologin.timer`，再删除 `secrets/okta-auth.env` 和
`secrets/okta-device-token`；如果服务器曾经和别人共用过，顺便改一下 Okta 密码。Ed 的 token 不在这里面（它不会过期）。

## 安全设计

- 只会运行 `moodle` 和 `edstem` 命令，每条都必须带 `--json`；已知的修改类操作（`submit`、`post`、`reply`、
  `delete`、`--yes` 等）在运行前就会被拒绝。
- OnTrack 只通过白名单里的 GET 接口读取；学生门户只读考试事件。
- 签到码只从 Ed 和 Moodle 上教职人员的帖子里读取，然后发给你。整个项目不会访问签到网站，也不会提交签到码。
- 发消息前，机器人会向 Telegram 确认 `TELEGRAM_CHAT_ID` 是私聊（设置了 `TELEGRAM_ALLOWED_USERNAME` 的话，还会确认是这个
  用户的私聊）。其他人发来的指令一律静默忽略。
- 凭据文件权限都是 0600，从不写进日志；Telegram 出错时也不会打印带 token 的网址。
- 可选的续期功能只会把你自己 Chrome 里的登录发到你自己的服务器：扩展只连 `127.0.0.1`，服务器上的密钥只能运行
  `scripts/renew-recv.sh`。
- 可选的“服务器自己登录”是唯一会保存密码的功能。它自己解析凭据文件（不经过 shell），文件权限不是 600 就拒绝使用，
  从不在日志或输出里显示这些值，密码或验证码被拒后就停下。

## 测试

```bash
python3 -m unittest discover -s tests
```

测试使用模拟的命令行输出，不需要联网，也不需要任何账号。

## 参与贡献

版本更新记录见 [CHANGELOG](CHANGELOG.md)。欢迎提 Issue 和 Pull Request，见 [CONTRIBUTING](.github/CONTRIBUTING.md)。安全问题请私下报告（见 [SECURITY](.github/SECURITY.md)）。

## 许可证

MIT —— 见 [LICENSE](LICENSE)。
