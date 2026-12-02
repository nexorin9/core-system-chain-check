# 院内部署：离线安装、自启与回滚

> 面向信息科。质控科日常只需要「把 xlsx 丢进投递目录、打开浏览器」；这一篇
> 是给装机器、换机器、机器坏了要回滚的人看的。

本产品是**常驻服务 + 浏览器打开即用**：一条 `python -m csqc.service` 起了，
127.0.0.1:8765 上就有一个实时页面，批次清单丢进投递目录即入链判定。院内网
不通外网，所以安装全程**离线**：依赖提前打好 wheel，拷过去 `pip install
--no-index` 即可。

## 一、装在哪

| 路径 | 放什么 | 谁写 |
|---|---|---|
| `/opt/csqc/` | 代码、条款表、设计令牌 | 部署时拷入 |
| `/opt/csqc/venv/` | 虚拟环境与依赖 | 部署时建 |
| `/etc/csqc/csqc.env` | 凭据与运行参数（**唯一**的凭据位） | 信息科填，权限 600 |
| `/opt/csqc/data/` | 本地库、取数快照、运行状态文件 | 服务 |
| `/opt/csqc/inbox/batch/` | 质控科的批次清单投递目录 | 质控科放文件 |
| `/opt/csqc/out/` | 断点清单、周核查表等导出产物 | 服务 |
| `/opt/csqc/logs/` | 服务日志 | 服务 |
| `/var/log/csqc/` | systemd 单元的 stdout / stderr | 服务 |

## 二、离线安装步骤

### 2.1 拷代码、建账号

```bash
# 1) 建服务账号（不用 root 跑服务）
sudo useradd --system --home /opt/csqc --shell /usr/sbin/nologin csqc

# 2) 拷代码（从内网共享盘或 U 盘拷过来都行）
sudo mkdir -p /opt/csqc
sudo cp -r core-system-chain-check/* /opt/csqc/
sudo chown -R csqc:csqc /opt/csqc
```

### 2.2 建虚拟环境、装依赖（离线）

依赖要在**有网的机器上**先打好 wheel：

```bash
# 有网的机器上
python3 -m venv /tmp/csqc-venv
/tmp/csqc-venv/bin/pip download -r core-system-chain-check/requirements.txt -d /tmp/csqc-wheels
```

拷到院内机后：

```bash
sudo python3 -m venv /opt/csqc/venv
sudo /opt/csqc/venv/bin/pip install --no-index \
    --find-links=/tmp/csqc-wheels -r /opt/csqc/requirements.txt
sudo chown -R csqc:csqc /opt/csqc/venv
```

> 只跑对照测试才需要 `requirements-dev.txt`（torch / torch-geometric / scipy），
> 现场部署**不需要**，别装。

### 2.3 填环境变量文件

```bash
sudo install -o csqc -g csqc -m 600 \
    /opt/csqc/deploy/csqc.env.example /etc/csqc/csqc.env
sudo vi /etc/csqc/csqc.env     # 填 HIS / MDM / 整改单三组凭据
```

七项必填凭据一个都不能少（少一项启动自检就不通过）：

| 环境变量 | 是什么 | 从哪来 |
|---|---|---|
| `HIS_DB_DSN` | HIS / EMR 只读视图的 Oracle 连接串 | 信息科 |
| `HIS_DB_USER` | 只读账号 | 信息科 |
| `HIS_DB_PASSWORD` | 只读账号口令 | 信息科 |
| `MDM_BASE_URL` | 院内主数据服务基址 | 信息科 |
| `MDM_TOKEN` | 主数据 Bearer 令牌 | 信息科 |
| `QC_ISSUE_BASE_URL` | 医务科整改单系统基址 | 医务科 |
| `QC_ISSUE_TOKEN` | 整改单系统 Bearer 令牌 | 医务科 |

凭据**只从环境变量读**，不写进代码、不写进仓库、不写进 systemd 单元文件。

### 2.4 跑一次启动自检

```bash
sudo -u csqc /opt/csqc/venv/bin/python -m csqc.service --check \
    --env-file /etc/csqc/csqc.env
```

自检过六项：配置、本地库、条款表、取数适配器、运行目录、监听端口。**任何一项
不通过都以退出码 1 结束**，并把「缺什么、去哪补」写在屏幕上：

```
启动自检：共 6 项，通过 4 项，告警 1 项，不通过 1 项
  [不通过] 配置｜缺少 1 项必填环境变量：MDM_TOKEN
         请在环境变量文件（systemd：/etc/csqc/csqc.env；launchd：deploy/run-csqc.sh 引用同一个文件）里补齐后重试；凭据只从环境变量读，不写进代码。
  ...
结论：启动自检不通过（配置）。请按上面「不通过」项处理后重试；处理完可再跑一次 python -m csqc.service --check 复查。
```

> **只想先跑批次文件投递这一条路**（HIS 与 MDM 还没通）时加
> `--allow-partial`：凭据缺失降为告警，退出码仍是 0，服务照常起来，
> 页面上会点名「哪个数据源没配」。这条路不依赖任何凭据。

### 2.5 装 systemd 单元（Linux）

```bash
sudo cp /opt/csqc/deploy/csqc.service /etc/systemd/system/csqc.service
sudo systemctl daemon-reload
sudo systemctl enable csqc      # 开机自启
sudo systemctl start csqc
sudo systemctl status csqc
```

单元文件里已经配好三件事：

| 配置 | 作用 |
|---|---|
| `ExecStartPre=… --check` | 起服务之前先自检，配置不全**服务根本起不来**（而不是起来了没数据） |
| `KillSignal=SIGTERM` + `TimeoutStopSec=60` | 停机走优雅收尾：停轮询 → 断推送 → 等在途判定 → 落盘 |
| `Restart=on-failure` | 异常退出自动拉起；`systemctl stop` 之后不会自己复活 |

日志：`journalctl -u csqc -f`；单元里也把 stdout / stderr 落到
`/var/log/csqc/service.log` 与 `service.err.log`（`append:` 写法需要
systemd ≥ 240；更早的版本把 `StandardOutput` 改成 `journal`）。

### 2.6 装 launchd 作业（macOS / 院内 Mac mini）

```bash
sudo mkdir -p /opt/csqc/logs
cp /opt/csqc/deploy/com.csqc.plist ~/Library/LaunchAgents/com.csqc.plist

# 加载（开机自启）
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.csqc.plist

# 看状态 / 停止
launchctl print gui/$(id -u)/com.csqc.service
launchctl bootout gui/$(id -u)/com.csqc.service
```

launchd 没有「环境变量文件」这个概念，凭据由 `deploy/run-csqc.sh` 读**同一个**
`/etc/csqc/csqc.env` 后注入。包装脚本最后用 `exec`，让 python 进程取代脚本
成为 launchd 管的进程——这样 `bootout` 发出的 SIGTERM 直接送到服务自己手里，
停机收尾才跑得起来。

## 三、日常运维

| 想做什么 | 怎么做 |
|---|---|
| 看服务活着没 | `curl -s http://127.0.0.1:8765/api/health` |
| 看日志 | `journalctl -u csqc -f`（systemd）／ `tail -f /opt/csqc/logs/service.log`（launchd） |
| 重启 | `sudo systemctl restart csqc` |
| 看库里还剩多少活 | `cat /opt/csqc/data/runtime-state.json` |
| 手动跑一次自检 | `python -m csqc.service --check` |
| 导一批断点清单 | `python -m csqc.cli judge --batch <xlsx> --out out/breakpoints.csv` |

`runtime-state.json` 是停机时落的那一份，记着**停机时间、条款表版本、库里还剩
多少住院 / 文书 / 断点**。机器重启之后先看它，就知道上次是什么时候停的、
停了以后还剩多少活没干。

## 四、停机语义

收到 SIGTERM（`systemctl stop`、`launchctl bootout`、容器停止）后，服务按这个
顺序收尾：

| 步骤 | 做什么 | 为什么是这个顺序 |
|---|---|---|
| 1 | 停轮询与批次监听 | 不再取新数据，避免停机时还在往库里写 |
| 2 | 断页面推送（SSE） | 长连接挂着会让 systemd 等到超时才动手，看起来像卡住了 |
| 3 | 等在途判定跑完并落库 | 半批判定丢掉等于这批病历白查一遍 |
| 4 | WAL checkpoint + 写运行状态文件 | 状态并回主库文件，运维第二天一眼看到停机时间与剩余量 |

再按一次 SIGTERM 会**强制退出**（跳过第 3 步等待）。

## 五、回滚

| 场景 | 怎么回滚 |
|---|---|
| 新版本起不来 | `sudo systemctl stop csqc`；把 `/opt/csqc/` 换回上一版目录内容；`systemctl start csqc` |
| 条款表改错了 | 把 `/opt/csqc/src/csqc/rules/core_systems.yaml` 换回上一版（版本索引 `core_systems.v1/v2.yaml` 一并换回），重启服务 |
| 库被写坏了 | 停服务 → 把 `data/csqc.db` 与 `data/csqc.db-wal` 一起换回备份 → 重启。**两个文件要一起换**，只换主库会丢 WAL 里还没并进去的判定 |
| 环境变量填错了 | 改 `/etc/csqc/csqc.env` → `sudo systemctl restart csqc`（`ExecStartPre` 会重新自检，填错就起不来） |
| 要退回「只跑批次投递」 | 环境变量里把暂时没通的通道留空，单元文件里把 `ExecStartPre` 的 `--check` 改成 `--check --allow-partial` |

**升级前先备份三样东西**：

```bash
sudo systemctl stop csqc
sudo tar czf /备份/csqc-$(date +%F).tar.gz \
    /opt/csqc/src/csqc/rules /etc/csqc/csqc.env /opt/csqc/data/csqc.db*
sudo systemctl start csqc
```

## 六、常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `systemctl start csqc` 失败，日志里是「启动自检不通过」 | 凭据没填全 / 端口被占 / 库目录不可写 | 按自检输出的那一行处理；`journalctl -u csqc -n 50` 看完整输出 |
| 服务起来了，页面顶部写「数据源 his_db_view 自 09:12 起不可用」 | HIS 库连不上（网络 / 账号 / 视图改名） | 该源按上次快照显示，不影响其它源；查信息科给的只读账号权限 |
| 页面上一条断点都没有 | 投递目录放的不是 xlsx / 目录配错 | 看 `runtime-state.json` 与页面摘要条上的投递目录路径 |
| 改了条款表但结论没变 | 改的不是生效版本；或事件发生时间不在该版本区间 | `python -m csqc.cli rules` 看版本区间与索引 |
| 端口 8765 被占 | 上一次的服务没停干净 | `sudo ss -lntp | grep 8765` 看是谁；换 `CSQC_LISTEN_PORT` |

## 七、相关文件

| 文件 | 作用 |
|---|---|
| `deploy/csqc.service` | systemd 常驻单元（含启动自检与停机信号） |
| `deploy/com.csqc.plist` | launchd 常驻作业 |
| `deploy/run-csqc.sh` | launchd 启动包装（读环境变量文件 + exec 服务） |
| `deploy/csqc.env.example` | 环境变量文件模板（凭据位留空） |
| `src/csqc/service/startup.py` | 启动自检的实现 |
| `src/csqc/service/shutdown.py` | 优雅停机与落盘 |
| `src/csqc/service/runtime.py` | 常驻运行时（线程与停机顺序） |
